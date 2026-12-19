"""Retention policy and cleanup job: purge old runs by age and count, then VACUUM.

Policy (the union of both):
- age: finished_at earlier than now - retention_days
- count: keep the most recent retention_max_runs terminal runs
- audit log: keep 5000 entries by default (by count) or retention_days (by age, whichever is
  stricter)
"""
from __future__ import annotations

import threading
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from ..core.config import Settings, get_settings
from ..core.logging import get_logger
from ..core.metrics import incr, observe
from ..logstore import purge as purge_logs
from ..repositories import Repositories, get_repositories

_log = get_logger("clearflight.cleanup")


def _now() -> datetime:
    return datetime.now(timezone.utc)


class CleanupService:
    def __init__(self, repos: Optional[Repositories] = None, settings: Optional[Settings] = None):
        self.settings = settings or get_settings()
        self.repos = repos or get_repositories()

    # ------------------------------------------------------------ computation

    def _application_ids(self) -> List[str]:
        """The set of applications that cleanup must cover.

        The applications table is authoritative, with the application_ids that actually occur
        in the database as a fallback -- when an application was deleted but its run history
        remains, walking only the applications table would miss that batch (again "looks
        scanned, actually not scanned").
        """
        ids = [a["id"] for a in self.repos.applications.list()]
        for aid in self.repos.runs.application_ids():
            if aid not in ids:
                ids.append(aid)
        return ids or ["default"]

    def plan(self, now: Optional[datetime] = None) -> Dict[str, Any]:
        """Compute the cleanup plan: evaluate every application and merge the results.

        Both queries used to omit application_id, so the repository layer defaulted to
        "default" (Phase-1 review issue 4) -- not a single historical run of the other
        applications was scanned, yet the ops page showed `scanned=0` and everything looked
        fine.

        The count policy keeps `retention_max_runs` entries **per application**: a global
        quota would let one high-frequency application push out the entire history of the
        others, which is unacceptable in a multi-tenant setup.
        """
        now = now or _now()
        cutoff = (now - timedelta(days=max(self.settings.retention_days, 0))).isoformat()
        keep = max(self.settings.retention_max_runs, 0)
        by_age: List[str] = []
        by_count: List[str] = []
        for app_id in self._application_ids():
            by_age += self.repos.runs.expired(cutoff, keep_latest=0, application_id=app_id)
            by_count += self.repos.runs.oldest_overflow(keep, application_id=app_id)
        return {
            "cutoff": cutoff,
            "by_age": by_age,
            "by_count": by_count,
            "targets": sorted(set(by_age) | set(by_count)),
        }

    # ------------------------------------------------------------ execution

    def run(self, dry_run: bool = False) -> Dict[str, Any]:
        started = datetime.now(timezone.utc)
        plan = self.plan(started)
        targets: List[str] = plan["targets"]
        deleted: List[str] = []
        failed: List[Dict[str, str]] = []

        if not dry_run:
            for run_id in targets:
                try:
                    self._delete(run_id)
                    deleted.append(run_id)
                except Exception as exc:  # one failure does not abort the rest
                    _log.warning("Failed to clean up %s: %s", run_id, exc)
                    failed.append({"id": run_id, "error": str(exc)})

            # Audit log cleanup: a floor by count plus by age
            try:
                self.repos.audit.keep_latest(5000)
                cutoff = (started - timedelta(days=max(self.settings.retention_days, 0))).isoformat()
                self.repos.audit.delete_before(cutoff)
            except Exception as exc:
                _log.warning("Failed to clean up audit logs: %s", exc)

            # Reclaim what the deletions above released. Best effort: VACUUM needs a moment of
            # exclusive access and a failure here must not turn a successful cleanup into a 500.
            try:
                self.repos.pool.maintain()
            except Exception:
                pass

        result = {
            "dry_run": dry_run,
            "scanned": len(targets),
            "by_age": len(plan["by_age"]),
            "by_count": len(plan["by_count"]),
            "deleted": deleted,
            "failed": failed,
            "duration_ms": int((datetime.now(timezone.utc) - started).total_seconds() * 1000),
        }
        observe("cleanup_duration_ms", result["duration_ms"])
        incr("cleanup_runs", value=len(deleted))
        if deleted:
            self.repos.audit.record(action="system.cleanup", actor="system",
                                    outcome="success",
                                    details={"deleted": len(deleted), "failed": len(failed)})
        _log.info("Cleanup finished: %s", result)
        return result

    def _delete(self, run_id: str) -> None:
        # Retention deletes runs, but the release ledger treats them as the source of truth:
        # freeze the terminal snapshot first, then delete
        try:
            self.repos.releases.sync_status(run_id)
        except Exception as exc:
            _log.warning("Failed to write back the release snapshot: %s", exc)
        self.repos.runs.delete(run_id)
        self.repos.artifacts.purge_files(run_id)
        purge_logs(run_id, repos=self.repos, settings=self.settings)
        for path in (self.settings.run_dir(run_id), self.settings.workspace_dir(run_id)):
            import shutil

            shutil.rmtree(path, ignore_errors=True)


# ---------------------------------------------------------------- background job


class CleanupWorker:
    """Periodic cleanup (daemon thread, dies with the process)."""

    def __init__(self, interval_hours: Optional[int] = None,
                 repos: Optional[Repositories] = None, settings: Optional[Settings] = None):
        self.settings = settings or get_settings()
        self.service = CleanupService(repos, self.settings)
        self.interval = max(interval_hours or self.settings.cleanup_interval_hours, 1) * 3600
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.last_result: Optional[Dict[str, Any]] = None
        # Real execution time of the last cleanup (UI-P1-4: the frontend used to fake it with
        # new Date() and showed the current time)
        self.last_run_at: Optional[str] = None

    def start(self) -> None:
        if not self.settings.cleanup_enabled:
            _log.info("Cleanup worker disabled (CLEARFLIGHT_CLEANUP_ENABLED=0)")
            return
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="clearflight-cleanup", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _loop(self) -> None:
        while not self._stop.wait(self.interval):
            try:
                self.last_result = self.service.run()
                self.last_run_at = datetime.now(timezone.utc).isoformat()
            except Exception as exc:  # pragma: no cover
                _log.warning("Cleanup worker error: %s", exc)

    def status(self) -> Dict[str, Any]:
        return {
            "enabled": self.settings.cleanup_enabled,
            "interval_hours": self.interval / 3600,
            "running": bool(self._thread and self._thread.is_alive()),
            "last_result": self.last_result,
            "last_run_at": self.last_run_at,
            "plan": self.service.plan() if self.settings.cleanup_enabled else None,
        }


_WORKER: Optional[CleanupWorker] = None


def start_cleanup_worker(repos: Optional[Repositories] = None,
                         settings: Optional[Settings] = None) -> CleanupWorker:
    global _WORKER
    if _WORKER is None:
        _WORKER = CleanupWorker(repos=repos, settings=settings)
        _WORKER.start()
    return _WORKER


def get_cleanup_worker() -> Optional[CleanupWorker]:
    return _WORKER
