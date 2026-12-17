"""Schedules: automatically start releases / runs on a cron.

Five design decisions:

1. **Trigger only, never orchestrate** -- when the time comes, call
   `ReleaseService.create` / `RunService.create`; execution, retries and logs all reuse the run
   system. The schedule itself keeps no state machine.
2. **Next time is stored** (`next_run_at`) rather than recomputed every time: after a restart
   the service must know immediately "should this run", and the UI can show "next 10-25 02:00".
3. **No catch-up**: times missed while stopped are skipped, and the next one is computed from
   "now". Catching up would unleash a pile of releases at the restart instant, which is more
   dangerous for a release tool than missing one.
4. **Skip when the previous one is still running** (record a `last_error`), never queue.
   The value of a schedule is "running reliably on time"; piling up would only put 10 releases
   on the environment at once.
5. **Parameters are a snapshot, not a live reference** -- they are copied into `params_json`
   when the schedule is saved. Re-reading the component binding on every tick would mean a 2am
   release changes behaviour because someone edited the yml during the afternoon.
"""
from __future__ import annotations

import json
import threading
import uuid
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from ..core.config import Settings, get_settings
from ..core.logging import get_logger
from ..repositories import Repositories, get_repositories
from . import cron as cron_mod
from .errors import BadRequest, Conflict, NotFound, PolicyViolation

_log = get_logger("clearflight.services.schedules")

MAX_NAME = 64
MAX_SCHEDULES_PER_APP = 50
ACTIVE_STATUSES = ("pending", "queued", "running", "waiting")


def _now() -> datetime:
    return datetime.now().astimezone()


def _iso(dt: datetime) -> str:
    return dt.replace(microsecond=0).isoformat()


def _parse_iso(text: str) -> Optional[datetime]:
    raw = (text or "").strip()
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw)
    except ValueError:
        return None


def _pipe_label(pipe: Optional[Dict[str, Any]]) -> str:
    """How a bound pipeline is shown on the list: its display name, else name + environment."""
    if not pipe:
        return ""
    if pipe.get("display"):
        return str(pipe["display"])
    name = pipe.get("name") or pipe.get("path") or ""
    env = str(pipe.get("env") or "").strip()
    return f"{name} · {env}" if env and env != "default" else name


class ScheduleService:
    def __init__(self, repos: Optional[Repositories] = None,
                 settings: Optional[Settings] = None,
                 application_id: str = "default"):
        self.repos = repos or get_repositories()
        self.settings = settings or get_settings()
        self.application_id = application_id or "default"

    # ---------------------------------------------------------------- queries

    def list(self) -> List[Dict[str, Any]]:
        return [self._decorate(r)
                for r in self.repos.schedules.list_by_app(self.application_id)]

    def get(self, schedule_id: str) -> Dict[str, Any]:
        return self._decorate(self._require(schedule_id))

    # ---------------------------------------------------------------- writes

    def create(self, *, name: str, cron: str, kind: str = "release",
               component: str = "", pipeline: str = "", pipeline_id: str = "",
               version_mode: str = "patch", version: str = "",
               workflow: str = "", workflow_path: str = "",
               params: Optional[Dict[str, Any]] = None,
               enabled: bool = True, actor: str = "", request_id: str = "",
               owner_user_id: str = "") -> Dict[str, Any]:
        name = (name or "").strip()
        if not name:
            raise BadRequest("Schedule name cannot be empty")
        if len(name) > MAX_NAME:
            raise BadRequest(f"Schedule name is at most {MAX_NAME} characters")
        if len(self.repos.schedules.list_by_app(self.application_id)) >= MAX_SCHEDULES_PER_APP:
            raise BadRequest(
                f"An application can have at most {MAX_SCHEDULES_PER_APP} schedules")

        spec = self._spec(cron)
        fields = self._normalize(kind, component, pipeline, pipeline_id,
                                 version_mode, version, workflow, workflow_path, params)
        next_at = cron_mod.next_after(spec, _now())
        if next_at is None:
            raise BadRequest("This cron expression does not yield a next trigger time")

        schedule_id = "sch_" + uuid.uuid4().hex[:12]
        self.repos.schedules.create(
            schedule_id, self.application_id, created_by=actor,
            name=name, enabled=1 if enabled else 0, cron=spec.expr,
            next_run_at=_iso(next_at) if enabled else "",
            # Who this cron job runs as. Stored at creation, because a personal credential is
            # resolved from the run's identity and a 2am job has nobody at the keyboard.
            owner_user_id=owner_user_id or "",
            **fields)
        self._audit("schedule.create", schedule_id, actor, request_id,
                    {"name": name, "cron": spec.expr, "kind": kind,
                     "component": component, "workflow": workflow})
        _log.info("Application %s created schedule %s (%s)", self.application_id, name,
                  spec.expr)
        return self.get(schedule_id)

    def update(self, schedule_id: str, *, name: Optional[str] = None,
               cron: Optional[str] = None, kind: Optional[str] = None,
               component: Optional[str] = None, pipeline: Optional[str] = None,
               pipeline_id: Optional[str] = None, version_mode: Optional[str] = None,
               version: Optional[str] = None, workflow: Optional[str] = None,
               workflow_path: Optional[str] = None,
               params: Optional[Dict[str, Any]] = None,
               actor: str = "", request_id: str = "") -> Dict[str, Any]:
        row = self._require(schedule_id)
        fields: Dict[str, Any] = {}

        if name is not None:
            clean = name.strip()
            if not clean:
                raise BadRequest("Schedule name cannot be empty")
            fields["name"] = clean[:MAX_NAME]

        spec = self._spec(cron) if cron is not None else None
        merged = {
            "kind": kind if kind is not None else row["kind"],
            "component": component if component is not None else row["component"],
            "pipeline": pipeline if pipeline is not None else row["pipeline"],
            "pipeline_id": pipeline_id if pipeline_id is not None else row["pipeline_id"],
            "version_mode": version_mode if version_mode is not None else row["version_mode"],
            "version": version if version is not None else row["version"],
            "workflow": workflow if workflow is not None else row["workflow"],
            "workflow_path": workflow_path if workflow_path is not None else row["workflow_path"],
            "params": params if params is not None else self._params_of(row),
        }
        # Revalidate only when "what gets triggered" changed; a rename does not need to touch
        # component existence
        if any(v is not None for v in (kind, component, pipeline, pipeline_id,
                                       version_mode, version, workflow,
                                       workflow_path, params)):
            fields.update(self._normalize(**merged))
        if spec is not None:
            fields["cron"] = spec.expr

        # The cron changed, or the task is currently enabled -> recompute the next time.
        # Enabling itself goes through set_enabled(), not update(), so there is no
        # "disabled -> enabled" transition to handle here.
        if spec is not None or row["enabled"]:
            base = _now()
            nxt = cron_mod.next_after(spec or self._spec(row["cron"]), base)
            fields["next_run_at"] = _iso(nxt) if (nxt and row["enabled"]) else ""

        if spec is not None:
            # cron changed: we must be sure "the cron used to compute next_run_at is still the
            # one in the database", otherwise concurrent edits make the expression and the next
            # trigger time disagree (Phase-5 review issue 8)
            if not self.repos.schedules.update_cas(schedule_id, row["cron"], **fields):
                raise Conflict("The schedule was just changed by someone else (cron changed), "
                               "refresh and retry")
        else:
            self.repos.schedules.update(schedule_id, **fields)
        self._audit("schedule.update", schedule_id, actor, request_id,
                    {"changed": sorted(fields)})
        return self.get(schedule_id)

    def set_enabled(self, schedule_id: str, enabled: bool, actor: str = "",
                    request_id: str = "") -> Dict[str, Any]:
        row = self._require(schedule_id)
        fields: Dict[str, Any] = {"enabled": 1 if enabled else 0}
        if enabled:
            nxt = cron_mod.next_after(self._spec(row["cron"]), _now())
            fields["next_run_at"] = _iso(nxt) if nxt else ""
        else:
            # Clear it on pause: leaving "next 03:00" around makes people think it still runs
            fields["next_run_at"] = ""
        self.repos.schedules.update(schedule_id, **fields)
        self._audit("schedule.enable" if enabled else "schedule.disable",
                    schedule_id, actor, request_id, {"name": row["name"]})
        return self.get(schedule_id)

    def delete(self, schedule_id: str, actor: str = "", request_id: str = "") -> None:
        row = self._require(schedule_id)
        self.repos.schedules.delete(schedule_id)
        self._audit("schedule.delete", schedule_id, actor, request_id,
                    {"name": row["name"], "cron": row["cron"]})

    # ---------------------------------------------------------------- execution

    def run_now(self, schedule_id: str, actor: str = "",
                request_id: str = "") -> Dict[str, Any]:
        """Trigger once manually (does not affect next_run_at: the schedule keeps its cadence).

        A manual trigger means "try it now instead of waiting until tomorrow morning".
        """
        row = self._require(schedule_id)
        run_id, error, status = self._fire(row, actor or "manual")
        # Do not overwrite last_run_id when run_id is empty (skipped / failed), otherwise the
        # next call cannot detect "the previous one is still running" and overlap protection
        # only works once
        self.repos.schedules.record_result(schedule_id, run_id=(run_id or None),
                                           status=status, error=error)
        self._audit("schedule.run", schedule_id, actor, request_id,
                    {"run_id": run_id, "error": error})
        if error and not run_id:
            raise BadRequest(error)
        return {"schedule_id": schedule_id, "run_id": run_id,
                "status": status, "error": error}

    def tick(self, now: Optional[datetime] = None) -> List[Dict[str, Any]]:
        """Run every due schedule and return the trigger details (for logs / test assertions)."""
        now = now or _now()
        fired: List[Dict[str, Any]] = []
        for row in self.repos.schedules.due(_iso(now)):
            spec = None
            try:
                spec = self._spec(row["cron"])
            except BadRequest:
                # cron was validated before being stored; failing to parse means someone edited
                # the database by hand, so disable it to avoid spamming
                self.repos.schedules.update(
                    row["id"], enabled=0, next_run_at="",
                    last_error="cron expression cannot be parsed, disabled automatically")
                continue

            nxt = cron_mod.next_after(spec, now)
            claimed = self.repos.schedules.claim(
                row["id"], row["next_run_at"],
                _iso(nxt) if nxt else "", _iso(now))
            if not claimed:
                continue        # another tick / process already advanced it

            run_id, error, status = self._fire(row, "schedule")
            self.repos.schedules.record_result(row["id"], run_id=(run_id or None),
                                               status=status, error=error)
            fired.append({"schedule_id": row["id"], "name": row["name"],
                          "run_id": run_id, "status": status, "error": error})
        return fired

    def resync(self, now: Optional[datetime] = None) -> int:
        """Push every overdue but unrun schedule straight to its next time, **without catch-up**.

        After a service restart `next_run_at` is often hours in the past; ticking directly would
        produce a string of releases at the startup instant. A schedule wants "run on time from
        now on", not "make up for what was missed".
        """
        now = now or _now()
        moved = 0
        for row in self.repos.schedules.due(_iso(now), limit=1000):
            try:
                spec = self._spec(row["cron"])
            except BadRequest:
                self.repos.schedules.update(
                    row["id"], enabled=0, next_run_at="",
                    last_error="cron expression cannot be parsed, disabled automatically")
                continue
            nxt = cron_mod.next_after(spec, now)
            # Omitting the 4th argument = only move the time forward, leave last_run_at alone
            if self.repos.schedules.claim(row["id"], row["next_run_at"],
                                          _iso(nxt) if nxt else ""):
                moved += 1
        if moved:
            _log.info("Deferred %s missed schedules (no catch-up)", moved)
        return moved

    # ---------------------------------------------------------------- internals

    def _fire(self, row: Dict[str, Any], actor_kind: str):
        """Actually start one. Returns (run_id, error, status)."""
        app_id = row["application_id"]
        label = f"{actor_kind}:{row['name']}"

        # A scheduled run has no person behind it, so "whose personal credential" is answered
        # by the stored owner. If that person is gone (deleted, disabled, removed from the
        # application) the job is stopped with a reason on the row -- the alternative is a 2am
        # failure every night that nobody reads, or a silent fallback to the service account.
        owner_problem = self._owner_problem(row)
        if owner_problem:
            message = f"Disabled: {owner_problem}"
            self.repos.schedules.update(row["id"], enabled=0, next_run_at="",
                                        last_error=message)
            _log.warning("Schedule %s disabled: %s", row["id"], owner_problem)
            return "", message, "error"

        # Skip when the previous one is still running: a schedule wants a steady cadence, not a
        # full queue
        previous = self.repos.runs.get(row.get("last_run_id") or "")
        if previous and previous.get("status") in ACTIVE_STATUSES:
            return "", (f"The previous run ({previous['id']}) is still in progress, "
                        f"this tick was skipped"), "skipped"

        params = self._params_of(row)
        try:
            if row["kind"] == "release":
                from .releases import ReleaseService

                svc = ReleaseService(self.repos, self.settings, application_id=app_id)
                version = (row["version"] or "").strip() if row["version_mode"] == "fixed" else ""
                if row["version_mode"] == "fixed" and not version:
                    return "", "Fixed version mode requires a version", "error"
                out = svc.create(
                    component=row["component"],
                    version=version,
                    pipeline=row["pipeline"],
                    pipeline_id=row["pipeline_id"],
                    params=params,
                    actor=label,
                    # Runs started by a schedule: {{ user_source }} lets the workflow tell
                    # "clicked by a person" from "run by a schedule" (e.g. only notify on
                    # manual releases). The owner id is what lets `user_credentials:` resolve.
                    # Approval is not decided here: a pipeline that declares `trigger: manual`
                    # parks until someone releases it, like any other entry point.
                    actor_id=row.get("owner_user_id") or "",
                    actor_source="schedule",
                )
                return out.get("run_id", ""), "", "fired"

            from .runs import RunService

            svc = RunService(self.repos, self.settings, application_id=app_id)
            out = svc.create(workflow=row["workflow"],
                             workflow_path=row["workflow_path"],
                             params=params, actor=label,
                             actor_id=row.get("owner_user_id") or "",
                             actor_source="schedule")
            return out.get("id", ""), "", "fired"
        except PolicyViolation as exc:
            # The policy forbids it: a configuration problem, not a system fault; record it
            # clearly instead of retrying until the logs are full
            return "", f"Blocked by the release policy: {exc}", "blocked"
        except NotFound as exc:
            # Component / workflow deleted: a configuration problem, not a system fault, and the
            # message must show that at a glance
            return "", f"[Configuration is no longer valid] {exc}", "error"
        except (BadRequest, Conflict) as exc:
            return "", str(exc), "error"
        except Exception as exc:      # quota, executor unavailable, etc.
            _log.warning("Schedule %s failed to trigger: %s", row["id"], exc)
            return "", f"{type(exc).__name__}: {exc}", "error"

    def _decorate(self, row: Dict[str, Any]) -> Dict[str, Any]:
        item = self._out(row)
        item["invalid_reason"], item["pipeline_label"] = self._references(row)
        owner_id = row.get("owner_user_id") or ""
        owner = self.repos.users.get(owner_id) if owner_id else None
        item["owner_user_id"] = owner_id
        item["owner"] = (owner or {}).get("username", "")
        item["owner_problem"] = self._owner_problem(row) if owner_id else ""
        return item

    def _owner_problem(self, row: Dict[str, Any]) -> str:
        """Why this schedule cannot run as its owner (empty = fine).

        Looked up on read as well as on fire: the page has to say "alice left the application"
        next to the schedule, not only bury it in `last_error` after a failed tick.
        """
        owner_id = row.get("owner_user_id") or ""
        if not owner_id:
            return ""
        user = self.repos.users.get(owner_id)
        if not user:
            return "the owner account no longer exists"
        name = user.get("username") or owner_id
        if user.get("disabled"):
            return f"the owner {name} is disabled"
        if not self.repos.members.role_of(row["application_id"], owner_id):
            return f"the owner {name} is no longer a member of this application"
        return ""

    def _references(self, row: Dict[str, Any]) -> Tuple[str, str]:
        """(invalid_reason, pipeline_label): does the target still exist, and which binding is it.

        A schedule stores only the component *name* (no foreign key), so after the component is
        deleted the schedule would fail once per cycle and the UI would only show "failed again"
        without the root cause (Phase-4 review issue 5). Compute it here on list/detail; the
        cost is one row lookup.

        The label exists because a component may bind the same workflow twice (staging / prod)
        and "which binding" is what decides the default parameters — a bare pipeline name makes
        two schedules that run different things look identical.
        """
        try:
            if row["kind"] == "release":
                from .components import ComponentService

                comp = ComponentService(self.settings, self.repos,
                                        application_id=row["application_id"]) \
                    .get(row["component"])
                if not comp:
                    return f"Component {row['component']} no longer exists", ""
                pipes = comp.get("pipelines") or []
                # The id wins over the name, exactly like ReleaseService._pick_pipeline: a
                # component may bind the same workflow twice (staging / prod), so matching on
                # "name or id" would report the first binding for either schedule.
                if row["pipeline_id"] or row["pipeline"]:
                    if row["pipeline_id"]:
                        hit = [p for p in pipes if p["id"] == row["pipeline_id"]]
                    else:
                        hit = [p for p in pipes if p["name"] == row["pipeline"]]
                    if not hit:
                        return (f"The workflow "
                                f"{row['pipeline'] or row['pipeline_id']} on the component no "
                                f"longer exists"), ""
                    return "", _pipe_label(hit[0])
                # No explicit choice = the component default pipeline, resolved at trigger time
                default = next((p for p in pipes if p.get("default")),
                               pipes[0] if pipes else None)
                return "", _pipe_label(default)

            from .workflow_source import app_settings
            from .workflows import WorkflowService

            svc = WorkflowService(app_settings(self.settings, row["application_id"],
                                               self.repos))
            if svc.get(row["workflow"]) is None:
                return f"Workflow {row['workflow']} no longer exists", ""
        except Exception as exc:      # noqa: BLE001 -- a failed check must not break the list
            _log.warning("Reference check failed for schedule %s: %s", row.get("id"), exc)
        return "", ""

    def _require(self, schedule_id: str) -> Dict[str, Any]:
        row = self.repos.schedules.get(schedule_id)
        if not row or row["application_id"] != self.application_id:
            raise NotFound(f"Schedule not found: {schedule_id}")
        return row

    @staticmethod
    def _spec(expr: str):
        try:
            return cron_mod.parse(expr)
        except cron_mod.CronError as exc:
            raise BadRequest(str(exc)) from exc

    @staticmethod
    def _params_of(row: Dict[str, Any]) -> Dict[str, Any]:
        raw = row.get("params_json") or "{}"
        try:
            data = json.loads(raw)
        except (TypeError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def _normalize(self, kind: str, component: str, pipeline: str, pipeline_id: str,
                   version_mode: str, version: str, workflow: str,
                   workflow_path: str, params: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        kind = (kind or "release").strip()
        if kind not in ("release", "run"):
            raise BadRequest("kind must be release or run")
        version_mode = (version_mode or "patch").strip()
        if version_mode not in ("patch", "fixed"):
            raise BadRequest("version_mode must be patch or fixed")
        if params is not None and not isinstance(params, dict):
            raise BadRequest("params must be an object")

        out: Dict[str, Any] = {
            "kind": kind, "component": (component or "").strip(),
            "pipeline": (pipeline or "").strip(),
            "pipeline_id": (pipeline_id or "").strip(),
            "version_mode": version_mode,
            "version": (version or "").strip(),
            "workflow": (workflow or "").strip(),
            "workflow_path": (workflow_path or "").strip(),
            "params_json": json.dumps(params or {}, ensure_ascii=False, sort_keys=True),
        }

        if kind == "release":
            if not out["component"]:
                raise BadRequest("Release schedules must specify a component")
            # The component must exist and its bound pipeline must match -- stop it when the
            # schedule is created, rather than discovering the typo at 2 a.m.
            from .components import ComponentService

            comp = ComponentService(self.settings, self.repos,
                                    application_id=self.application_id).require(out["component"])
            pipes = comp.get("pipelines") or []
            if not pipes:
                raise BadRequest(
                    f"Component {out['component']} has no pipeline bound yet")
            if out["pipeline_id"] or out["pipeline"]:
                # Same priority as ReleaseService._pick_pipeline (id first): a component may bind
                # one workflow twice, and validating on "name or id" would accept an id that
                # points nowhere as long as some binding happens to share the name.
                if out["pipeline_id"]:
                    hit = [p for p in pipes if p["id"] == out["pipeline_id"]]
                else:
                    hit = [p for p in pipes if p["name"] == out["pipeline"]]
                if not hit:
                    raise BadRequest(
                        f"Component {out['component']} has no pipeline bound: "
                        f"{out['pipeline'] or out['pipeline_id']}")
            out["workflow"] = ""
            out["workflow_path"] = ""
        else:
            if not out["workflow"]:
                raise BadRequest("Run schedules must specify a workflow")
            from .workflows import WorkflowService

            svc = WorkflowService(self._app_settings())
            wf = svc.get(out["workflow"])
            if wf is None:
                raise NotFound(f"Workflow not found: {out['workflow']}")
            out["component"] = ""
            out["pipeline"] = ""
            out["pipeline_id"] = ""
            out["workflow_path"] = wf.get("path") or ""
        return out

    def _app_settings(self) -> Settings:
        from .workflow_source import app_settings

        return app_settings(self.settings, self.application_id, self.repos)

    def _audit(self, action: str, schedule_id: str, actor: str,
               request_id: str, details: Dict[str, Any]) -> None:
        try:
            self.repos.audit.record(
                action=action, actor=actor, request_id=request_id,
                target_type="schedule", target_id=schedule_id,
                application_id=self.application_id, details=details)
        except Exception as exc:
            _log.warning("Failed to write audit record: %s", exc)

    @staticmethod
    def _out(row: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "id": row["id"],
            "application_id": row["application_id"],
            "name": row["name"],
            "enabled": bool(row["enabled"]),
            "kind": row["kind"],
            "component": row["component"],
            "pipeline": row["pipeline"],
            "pipeline_id": row["pipeline_id"],
            "version_mode": row["version_mode"],
            "version": row["version"],
            "workflow": row["workflow"],
            "workflow_path": row["workflow_path"],
            "params": ScheduleService._params_of(row),
            "cron": row["cron"],
            "cron_text": cron_mod.describe(row["cron"]),
            "next_run_at": row["next_run_at"],
            "last_run_at": row["last_run_at"],
            "last_run_id": row["last_run_id"],
            "last_status": row["last_status"],
            "last_error": row["last_error"],
            "created_by": row["created_by"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }


# ---------------------------------------------------------------- background thread


class ScheduleWorker:
    """Schedule dispatcher thread (daemon, dies with the process).

    In a multi-replica deployment only one process should enable `CLEARFLIGHT_SCHEDULER_ENABLED`: the
    claim mechanism (CAS update of next_run_at) prevents duplicate triggers, but two processes
    idling for nothing is meaningless.
    """

    def __init__(self, interval_seconds: Optional[int] = None,
                 repos: Optional[Repositories] = None,
                 settings: Optional[Settings] = None):
        self.settings = settings or get_settings()
        self.service = ScheduleService(repos, self.settings, application_id="default")
        self.interval = max(interval_seconds or self.settings.scheduler_interval, 1)
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.last_tick_at: Optional[str] = None
        self.last_fired: List[Dict[str, Any]] = []

    def start(self) -> None:
        if not self.settings.scheduler_enabled:
            _log.info("Schedule worker disabled (CLEARFLIGHT_SCHEDULER_ENABLED=0)")
            return
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        try:
            self.service.resync()      # no catch-up for what was missed while stopped
        except Exception as exc:
            _log.warning("Failed to reschedule the schedules: %s", exc)
        self._thread = threading.Thread(target=self._loop, name="clearflight-scheduler", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                fired = self.service.tick()
                if fired:
                    self.last_fired = fired
                    for item in fired:
                        if item.get("error"):
                            _log.warning("Schedule %s (%s) did not fire: %s",
                                         item["name"], item["schedule_id"], item["error"])
                        else:
                            _log.info("Schedule %s triggered run=%s",
                                      item["name"], item["run_id"])
                self.last_tick_at = _iso(_now())
            except Exception as exc:      # pragma: no cover - the thread must not die
                _log.warning("Schedule worker error: %s", exc)
            self._stop.wait(self.interval)


_WORKER: Optional[ScheduleWorker] = None


def start_schedule_worker(repos: Optional[Repositories] = None,
                          settings: Optional[Settings] = None) -> Optional[ScheduleWorker]:
    global _WORKER
    if _WORKER is None:
        _WORKER = ScheduleWorker(repos=repos, settings=settings)
        _WORKER.start()
    return _WORKER


def stop_schedule_worker() -> None:
    global _WORKER
    if _WORKER is not None:
        _WORKER.stop()
        _WORKER = None


def worker_status() -> Dict[str, Any]:
    if _WORKER is None:
        return {"running": False}
    return {"running": bool(_WORKER._thread and _WORKER._thread.is_alive()),
            "interval_seconds": _WORKER.interval,
            "last_tick_at": _WORKER.last_tick_at or "",
            "last_fired": _WORKER.last_fired}
