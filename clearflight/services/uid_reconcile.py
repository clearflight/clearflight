"""Background application UID reconciliation (startup pass + periodic sweep).

Each instance materializes the local `cf-<app_id>` accounts from `applications.runner_uid`
as soon as it starts, instead of waiting for each application's first run to hit the lazy
create path. The periodic sweep also removes accounts left behind on this host by an
application that was deleted through another instance, and repairs an account whose UID no
longer matches a deleted-then-recreated application. See `runuser.reconcile_app_users`.
"""
from __future__ import annotations

import threading
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from ..core.config import Settings, get_settings
from ..core.logging import get_logger
from ..core import runuser
from ..repositories import Repositories, get_repositories

_log = get_logger("clearflight.uid_reconcile")


class UidReconcileWorker:
    """Daemon thread that converges application accounts to the database mapping."""

    def __init__(self, repos: Optional[Repositories] = None,
                 settings: Optional[Settings] = None,
                 interval: Optional[int] = None):
        self.settings = settings or get_settings()
        self.repos = repos or get_repositories()
        configured = getattr(self.settings, "app_uid_reconcile_interval", 60)
        self.interval = max(int(interval if interval is not None else configured), 0)
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.last_result: Optional[Dict[str, Any]] = None
        self.last_run_at: Optional[str] = None

    def run_once(self) -> Dict[str, Any]:
        try:
            result = runuser.reconcile_app_users(self.repos, self.settings)
        except Exception as exc:      # noqa: BLE001 - reconcile must never kill the process
            _log.warning("Application UID reconcile failed: %s", exc)
            result = {"ensured": 0, "created": 0, "fixed": 0, "removed": 0,
                      "failed": {"reconcile": str(exc)}, "skipped": ""}
        self.last_result = result
        self.last_run_at = datetime.now(timezone.utc).isoformat()
        return result

    def start(self) -> None:
        if self.interval <= 0:
            return
        if not (self.settings.demote_enabled and self.settings.app_uid_isolation):
            return
        if self._thread is not None and self._thread.is_alive():
            return
        # One synchronous pass before returning so the instance's accounts are ready before
        # the scheduler starts taking runs (non-root / disabled environments return fast).
        self.run_once()
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="clearflight-uid-reconcile",
                                        daemon=True)
        self._thread.start()

    def _loop(self) -> None:
        while not self._stop.wait(max(1, self.interval)):
            self.run_once()

    def stop(self) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=2.0)
        self._thread = None


_WORKER: Optional[UidReconcileWorker] = None


def start_uid_reconcile_worker(repos: Optional[Repositories] = None,
                               settings: Optional[Settings] = None
                               ) -> Optional[UidReconcileWorker]:
    global _WORKER
    if _WORKER is None:
        worker = UidReconcileWorker(repos=repos, settings=settings)
        _WORKER = worker
        worker.start()
    return _WORKER


def stop_uid_reconcile_worker() -> None:
    global _WORKER
    if _WORKER is not None:
        _WORKER.stop()
        _WORKER = None


def get_uid_reconcile_worker() -> Optional[UidReconcileWorker]:
    return _WORKER
