"""Run service: create / query / cancel / delete / logs / artifacts.

This layer handles: permission and quota checks, assembling the details (run + stages + steps
+ artifacts), and audit trails. The engine only executes, the repositories only store.
"""
from __future__ import annotations

import json
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from ..core.config import Settings, get_settings
from ..core.logging import get_logger
from ..core.metrics import incr
from ..core.security import PathPolicy, Quota, safe_run_id
from ..engine import InputError, dependent_steps, get_engine
from ..logstore import append as log_append
from ..logstore import read_all as log_read
from ..repositories import Repositories, get_repositories
from ..repositories.artifacts import ArtifactBinaryError
from ..repositories.contexts import BUILTIN_KEYS
from ..repositories.runs import TERMINAL_STATUSES
from ..schema import Workflow, find_step, step_input_to_dict
from .errors import BadRequest, Conflict, NotFound, UnsupportedMediaType
from .workflow_snapshot import load_snapshot, read_snapshot
from .workflow_source import app_settings, current_rev
from .workflows import WorkflowService

_log = get_logger("clearflight.runs")


class RunService:
    def __init__(self, repos: Optional[Repositories] = None,
                 settings: Optional[Settings] = None,
                 application_id: str = "default"):
        self.settings = settings or get_settings()
        self.application_id = application_id or "default"
        self.repos = repos or get_repositories()
        # workflow/component directories are derived per app; db and run directories stay
        # global. If this app's workflow comes from a git repository, workflow_dirs points at
        # the checkout directory.
        self.app_settings = app_settings(self.settings, self.application_id, self.repos)
        self.workflows = WorkflowService(self.app_settings)
        self.paths = PathPolicy(self.settings)
        self.quota = Quota(self.settings)
        # The platform policy gate lives here rather than in ReleaseService -- clicking "run"
        # directly is execution too, and guarding only releases would leave a back door.
        from .control import ControlService

        self.control = ControlService(settings=self.settings, repos=self.repos)

    # ------------------------------------------------------------ create

    def create(self, workflow: str, params: Optional[Dict[str, Any]] = None,
               workflow_path: str = "",                backend: Optional[str] = None,
               actor: str = "", request_id: str = "",
               application_id: str = "",
               actor_id: str = "", actor_source: str = "") -> Dict[str, Any]:
        # application_id defaults to an empty string (not "default"), so that the
        # `or self.application_id` below takes effect; otherwise runs started by a non-default
        # application would all land under default.
        params = params or {}
        application_id = application_id or self.application_id
        wf = self._load_workflow(workflow, workflow_path)
        # Policy validation uses "the parsed result that will really execute this time", not
        # another copy on disk
        self.control.enforce(wf, application_id=application_id)

        active = self.repos.runs.count_active(application_id)
        self.quota.check_new_run(active)
        self.quota.check_queue(max(active - self.settings.max_active_runs, 0))

        engine = get_engine()
        # Approval is declared in the workflow, not chosen per submission: `trigger: manual`
        # / `inputs` / `roles` gate on every entry point, and nothing the caller sends can
        # skip them. The decision lives in the engine at the gate itself, next to the step's
        # own declaration.
        run_id = engine.submit(
            wf, params, request_id=request_id,
            application_id=application_id,
            # Snapshot: pin "which yml this run executes" inside the run directory, so later
            # source changes cannot affect it
            workflow_rev=current_rev(application_id, self.repos),
            snapshot_text=self._source_text(wf),
            backend=backend or "",
            # Submitter identity: stored in the runs table and read back by the engine as
            # built-in variables such as {{ user }}
            actor=actor, actor_id=actor_id, actor_source=actor_source)
        incr("runs_created", workflow=wf.name)
        # Audit records only the parameter names, not the values: params is free-form user
        # input and anyone may casually paste a token in; the values already live in
        # runs.params_json, so audit need not duplicate them (and it lives longer)
        self.repos.audit.record(action="run.create", actor=actor, request_id=request_id,
                                target_type="run", target_id=run_id,
                                application_id=application_id,
                                # actor_source separates "clicked by a person" from "fired by
                                # a schedule" from "called by a client token" — the name alone
                                # cannot tell them apart (a schedule's actor is its label).
                                details={"workflow": wf.name, "params": sorted(params),
                                         "actor_source": actor_source or ""})
        return self.detail(run_id) or {"id": run_id, "status": "pending"}

    def run_sync(self, wf: Workflow, params: Optional[Dict[str, Any]] = None,
                 on_event=None, actor: str = "", actor_id: str = "",
                 actor_source: str = "") -> Dict[str, Any]:
        from ..engine import Engine

        # The synchronous path goes through the gate as well: otherwise a caller that waits inline is an
        # express lane around the policy
        self.control.enforce(wf, application_id=self.application_id)
        engine = Engine(settings=self.settings, repos=self.repos)
        return engine.run_sync(
            wf, params, on_event,
            workflow_rev=current_rev(self.application_id, self.repos),
            snapshot_text=self._source_text(wf),
            actor=actor, actor_id=actor_id, actor_source=actor_source)

    def trigger_step(self, run_id: str, stage: str, step: str, actor: str = "",
                     request_id: str = "") -> bool:
        """Manually trigger a manual step that is waiting (approve the gate)."""
        run_id = safe_run_id(run_id)
        run = self._require_run(run_id)
        ok = get_engine().trigger_step(run_id, stage, step)
        if ok:
            self.repos.audit.record(action="run.approve", actor=actor, request_id=request_id,
                                    target_type="run", target_id=run_id,
                                    application_id=run.get("application_id") or self.application_id,
                                    details={"stage": stage, "step": step})
        return ok

    def submit_inputs(self, run_id: str, stage: str, step: str,
                      values: Dict[str, Any], actor: str = "",
                      request_id: str = "") -> Dict[str, Any]:
        """Submit the input values of a manual step with inputs and let it proceed.

        InputError raised by the engine is translated here into an AppError the API layer
        understands: validation failure -> 400 (with error details so the frontend can mark
        fields), not found / not declared / run not active -> 404 / 400.
        """
        run_id = safe_run_id(run_id)
        run = self._require_run(run_id)
        try:
            out = get_engine().submit_inputs(run_id, stage, step, values or {})
        except InputError as exc:
            details = {"errors": exc.errors} if exc.errors else None
            if exc.code == "step_not_found":
                raise NotFound(str(exc)) from exc
            raise BadRequest(str(exc), details=details) from exc
        # Only the field names, never the values: inputs are free-form and may carry a
        # secret. The values already live in the run context, which is the place to read them.
        self.repos.audit.record(action="run.input", actor=actor, request_id=request_id,
                                target_type="run", target_id=run_id,
                                application_id=run.get("application_id") or self.application_id,
                                details={"stage": stage, "step": step,
                                         "fields": sorted((values or {}).keys())})
        return out

    def step_inputs(self, run_id: str, stage: str, step: str) -> Dict[str, Any]:
        """Submitted input values + the field spec (for the frontend to render / echo the
        form)."""
        run_id = safe_run_id(run_id)
        self._require_run(run_id)
        # A missing step returns 404 directly: an empty spec would make the frontend think
        # "this step has no fields" and hide a mistyped path
        wf = self._workflow_for_run(run_id)
        if wf is not None and find_step(wf, stage, step) is None:
            raise NotFound(f"Cannot find stage[{stage}] step[{step}] in the workflow definition")
        values = self.repos.contexts.inputs_by_step(run_id, stage, step)
        spec = self.step_inputs_spec(run_id, stage, step)
        return {"stage": stage, "step": step, "values": values, "spec": spec}

    def step_roles(self, run_id: str, stage: str, step: str) -> List[str]:
        """The roles this step requires. An empty list = any member can trigger it."""
        self._require_run(run_id)
        wf = self._workflow_for_run(safe_run_id(run_id))
        if wf is None:
            return []
        target = find_step(wf, stage, step)
        if target is None:
            return []
        return list(target.roles or [])

    def step_inputs_spec(self, run_id: str, stage: str, step: str) -> List[Dict[str, Any]]:
        """The input field spec of this step (read from the workflow definition, available
        while running too)."""
        wf = self._workflow_for_run(run_id)
        if wf is None:
            return []
        target = find_step(wf, stage, step)
        if target is None:
            return []
        ctx = self._input_render_context(run_id)
        return [step_input_to_dict(s, ctx) for s in target.inputs]

    def input_forms(self, run_id: str) -> List[Dict[str, Any]]:
        """Every step in the run that declares inputs, plus its submission state (fetched in
        one go for the run detail page)."""
        run_id = safe_run_id(run_id)
        self._require_run(run_id)
        wf = self._workflow_for_run(run_id)
        if wf is None:
            return []
        status_by_step = {
            (stage_name, row["name"]): row["status"]
            for row in self.repos.steps.list_by_run(run_id)
            for stage_name in [self._stage_name(run_id, row["stage_id"])]
        }
        ctx = self._input_render_context(run_id)
        out: List[Dict[str, Any]] = []
        for stage in wf.stages:
            for step in stage.steps:
                if not step.inputs:
                    continue
                out.append({
                    "stage": stage.name,
                    "step": step.name,
                    "status": status_by_step.get((stage.name, step.name), ""),
                    "spec": [step_input_to_dict(s, ctx) for s in step.inputs],
                    "values": self.repos.contexts.inputs_by_step(
                        run_id, stage.name, step.name),
                })
        return out

    def _stage_name(self, run_id: str, stage_id: str) -> str:
        for st in self.repos.stages.list_by_run(run_id):
            if st["id"] == stage_id:
                return st["name"]
        return ""

    def _input_render_context(self, run_id: str) -> Dict[str, Any]:
        """Template context used to render an input field's default value.

        Mirrors the engine's step variable table closely enough for pre-fill purposes: flat
        register names at the top level (`{{ ver.next_version }}`) plus the `ctx` / `inputs` /
        `artifacts` namespaces.
        """
        run_id = safe_run_id(run_id)
        ctx = self.repos.contexts.tree(run_id)
        variables: Dict[str, Any] = dict(self.repos.contexts.flat(run_id))
        variables["ctx"] = ctx
        variables["inputs"] = ctx.get("inputs", {})
        variables["artifacts"] = ctx.get("artifacts", {})
        return variables

    def _workflow_for_run(self, run_id: str) -> Optional[Workflow]:
        """Look up the workflow definition from the run record: **prefer this run's own
        snapshot**.

        Snapshot-first is essential -- rerun / input spec / gate forms all go through here, and
        reading the source directory would make the old run's definition "drift" after the user
        edits the workflow, with gate fields appearing or vanishing out of nowhere.
        """
        run = self.repos.runs.get(safe_run_id(run_id))
        if not run:
            return None
        snap = load_snapshot(self.settings, run_id,
                             source_path=run.get("workflow_path") or "", repos=self.repos)
        if snap is not None:
            return snap
        try:
            if run.get("workflow_path"):
                return self.workflows.load_path(run["workflow_path"])
            return self.workflows.load(run["workflow"])
        except Exception as exc:      # the workflow file may have been deleted/modified
            _log.warning("Failed to load the workflow definition of run %s: %s", run_id, exc)
            return None

    def _load_workflow(self, workflow: str, workflow_path: str) -> Workflow:
        if workflow_path:
            return self.workflows.load_path(workflow_path)
        return self.workflows.load(workflow)

    @staticmethod
    def _source_text(wf: Workflow) -> str:
        """Raw workflow yml (for the snapshot); '' when it cannot be read (the snapshot
        degrades to not being written)."""
        try:
            return Path(wf.path).read_text(encoding="utf-8") if wf.path else ""
        except OSError as exc:
            _log.warning("Failed to read the raw workflow, no snapshot for this run: %s", exc)
            return ""

    def snapshot(self, run_id: str) -> Optional[Dict[str, Any]]:
        """The workflow snapshot of this run (raw text + rev + sha256); None when there is
        none.

        Returns None both when it does not exist and when it does not belong to the current
        application (the same rule as `detail()`), and the routing layer turns that into 404 --
        the caller has to handle None anyway.
        """
        run_id = safe_run_id(run_id)
        run = self.repos.runs.get(run_id)
        if not self._owns(run):
            return None
        text = read_snapshot(self.settings, run_id, repos=self.repos)
        if text is None:
            return None
        return {
            "run_id": run_id,
            "workflow": run.get("workflow", ""),
            "rev": run.get("workflow_rev") or "",
            "sha256": run.get("workflow_sha256") or "",
            "has_snapshot": True,
            "content": text,
        }

    # ------------------------------------------------------------ queries

    def _owns(self, run: Optional[Dict[str, Any]]) -> bool:
        """Whether this run belongs to the current application.

        `runs.application_id` is NOT NULL with a default of 'default', so every run has a
        value, and this is a strict equality check -- there is no legacy branch treating an
        empty string as belonging.
        """
        return bool(run) and run.get("application_id") == self.application_id

    def audit(self, run_id: str, *, limit: int = 50,
              before_id: Optional[int] = None) -> Dict[str, Any]:
        """The run's own action trail: who started it, who cancelled, who approved a gate.

        `_require_run` first: another tenant's run must 404, not return an empty page that
        confirms the id exists.
        """
        run_id = safe_run_id(run_id)
        self._require_run(run_id)
        return self.repos.audit.for_run(run_id, limit=limit, before_id=before_id,
                                        application_id=self.application_id)

    def _require_run(self, run_id: str) -> Dict[str, Any]:
        """Fetch the record by run_id and check ownership; anything outside the current
        application is 404.

        The middleware only knows "are you a member of the application you named in
        X-Application-ID"; **whether a resource belongs to that application** must be checked
        by each entry point itself. Before Phase-3 review issue 1/2 only `detail()` and
        `submit_inputs()` checked, and every other run_id-based entry point (logs / context /
        artifacts / snapshot / input forms / cancel / rerun / delete / SSE) could be used
        across tenants.

        Return 404 rather than 403 uniformly: for a non-member, "does not exist" and "not
        yours" should feel the same, otherwise it can be used to enumerate other people's runs.
        """
        run_id = safe_run_id(run_id)
        run = self.repos.runs.get(run_id)
        if not self._owns(run):
            raise NotFound(f"Run not found: {run_id}")
        return run

    def assert_run(self, run_id: str) -> Dict[str, Any]:
        """Ownership check only, no data: for entries that stream files themselves (log
        download / SSE)."""
        return self._require_run(run_id)

    def detail(self, run_id: str) -> Optional[Dict[str, Any]]:
        run = self.repos.runs.get(safe_run_id(run_id))
        if not self._owns(run):
            return None
        stages = self.repos.stages.list_by_run(run_id)
        steps_by_stage: Dict[str, List[Dict[str, Any]]] = {}
        for st in stages:
            steps_by_stage[st["id"]] = self.repos.steps.list_by_stage(st["id"])
        artifacts = self.repos.artifacts.list_by_run(run_id)
        art_by_stage: Dict[str, List[Dict[str, Any]]] = {}
        art_by_step: Dict[str, List[Dict[str, Any]]] = {}
        for a in artifacts:
            art_by_stage.setdefault(a.get("stage_id") or "", []).append(a)
            art_by_step.setdefault(a.get("step_id") or "", []).append(a)

        wf = self._workflow_for_run(run_id)
        # Stage reports are one row per stage: fetch them in one query, then attach. The detail
        # page gets the full field list (values included); the ledger only gets labels/colours.
        reports = self.repos.step_reports.list_by_run(run_id)
        for st in stages:
            st["steps"] = steps_by_stage.get(st["id"], [])
            st["artifacts"] = art_by_stage.get(st["id"], [])
            st["report"] = reports.get(st["id"]) or None
            for s in st["steps"]:
                s["artifacts"] = art_by_step.get(s["id"], [])
                # Roles required by the gate: the frontend shows "QA required" instead of
                # waiting for a 403 after the click
                target = find_step(wf, st["name"], s["name"]) if wf is not None else None
                s["roles"] = list(target.roles or []) if target is not None else []
        run["stages"] = stages
        run["artifacts"] = artifacts
        # Only a summary, so detail is not bloated by the whole context (full content lives at
        # the /context endpoint)
        run["context_summary"] = {
            "count": self.repos.contexts.count(run_id),
            "keys": self.repos.contexts.keys(run_id, limit=50),
        }
        return run

    # ------------------------------------------------------------ context

    def context(self, run_id: str, stage: str = "", key: str = "",
                scope: str = "", limit: int = 200, offset: int = 0,
                truncate: int = 2000) -> Dict[str, Any]:
        """The context of one run: a layered view plus a flat entry list."""
        run_id = safe_run_id(run_id)
        self._require_run(run_id)
        items = self.repos.contexts.list_by_run(
            run_id, scope=scope, stage=stage, key=key, limit=limit, offset=offset)
        for it in items:
            # Built-in run metadata (run_id / component / application_id ...) also has scope
            # var; without flagging it, it mixes with user params and you cannot tell which
            # ones come from the system
            it["builtin"] = it.get("key") in BUILTIN_KEYS
            raw = json.dumps(it.get("value"), ensure_ascii=False, default=str)
            if truncate and len(raw) > truncate:
                it["value"] = raw[:truncate] + "…"
                it["truncated"] = True
        return {
            "run_id": run_id,
            "count": self.repos.contexts.count(run_id),
            "tree": self.repos.contexts.tree(run_id),
            "flat": self.repos.contexts.flat(run_id),
            "items": items,
        }

    def context_key(self, run_id: str, key: str, stage: str = "", step: str = "",
                    scope: str = "") -> Dict[str, Any]:
        """Get the full value of a single key in the context (large values are fetched on
        demand and are not affected by truncate)."""
        run_id = safe_run_id(run_id)
        self._require_run(run_id)
        if not key:
            raise BadRequest("Missing key")
        row = self.repos.contexts.get(run_id, key, stage=stage, step=step, scope=scope)
        if row is None:
            raise NotFound(f"Key not found in context: {key}")
        return {"run_id": run_id, **row}

    def list(self, limit: int = 20, cursor: str = "", status: str = "",
             workflow: str = "") -> Dict[str, Any]:
        limit = max(1, min(int(limit or 20), 100))
        page = self.repos.runs.page(limit=limit, cursor=cursor or "",
                                    status=status or "", workflow=workflow or "",
                                    application_id=self.application_id)
        # The list page needs each run's stage summary + step progress (one batch query to
        # avoid N+1)
        if page["items"]:
            ids = [r["id"] for r in page["items"]]
            stages = self.repos.stages.list_by_runs(ids)
            progress = self.repos.steps.progress_by_runs(ids)
            for run in page["items"]:
                run["stages"] = stages.get(run["id"], [])
                p = progress.get(run["id"], {})
                run["progress"] = {"total": p.get("total", 0), "done": p.get("done", 0)}
                run["manual_waiting"] = bool(p.get("manual", 0))
        return page

    def stats(self) -> Dict[str, Any]:
        # Scoped to this application, like everything else on the page: the repository default is
        # `default`, so an unqualified call counted one tenant and the list below showed another.
        # The credentials page had the same shape ("plaintext -1") in 2.4.0 (UI-06).
        counts = self.repos.runs.status_counts(self.application_id)
        return {
            "counts": counts,
            "active": counts.get("pending", 0) + counts.get("running", 0) + counts.get("waiting", 0),
            "total": sum(counts.values()),
            "success_rate": round(
                counts.get("success", 0) / max(sum(counts.values()) - counts.get("running", 0)
                                               - counts.get("pending", 0)
                                               - counts.get("waiting", 0), 1) * 100, 1),
        }

    # ------------------------------------------------------------ control

    def cancel(self, run_id: str, actor: str = "", request_id: str = "") -> Dict[str, Any]:
        run_id = safe_run_id(run_id)
        run = self._require_run(run_id)
        # Use TERMINAL_STATUSES for the terminal list uniformly: a hand-written triple would
        # miss 'timed_out', so a run that already ended by timeout could be canceled once more
        # and its finished_at/duration rewritten (issue 5)
        if run["status"] in TERMINAL_STATUSES:
            raise Conflict(f"Run already finished ({run['status']}), cannot cancel")
        engine = get_engine()
        accepted = engine.cancel(run_id)
        if not accepted:
            # The engine no longer holds this run (e.g. after a process restart); converge the
            # state directly. Conditional on "still active": between the check above and this
            # write the run may have finished on its own, and overwriting that with "canceled"
            # left a run whose steps had all succeeded claiming it was canceled.
            changed = self.repos.runs.cancel_if_active(
                run_id, message="Canceled (the engine no longer holds this run)")
            if changed:
                log_append(run_id, "warn",
                           "Run marked as canceled (the engine no longer holds it)",
                           _repos=self.repos, _settings=self.settings)
        self.repos.audit.record(action="run.cancel", actor=actor, request_id=request_id,
                                target_type="run", target_id=run_id,
                                # Audit must record the real application: `record()` defaults
                                # to "default", which would pile up cross-application audit
                                # entries under default
                                application_id=self.application_id)
        return self.detail(run_id)

    # ------------------------------------------------------------ rerun

    def rerun_plan(self, run_id: str, stage: str, step: str) -> Dict[str, Any]:
        """Rerun impact preview: the downstream steps that would be reset along with it (pure
        query, no side effects)."""
        run, wf, _params, downstream = self._rerun_context(run_id, stage, step)
        return {
            "run_id": run["id"],
            "status": run["status"],
            "target": {"stage": stage, "step": step},
            "downstream": [{"stage": s, "step": p} for s, p in sorted(downstream)],
            "count": len(downstream),
        }

    def rerun(self, run_id: str, stage: str, step: str, mode: str = "all", actor: str = "",
              request_id: str = "") -> Dict[str, Any]:
        """Submit a step rerun. Runs asynchronously and returns the impact immediately.

        `mode` decides the hit set: `all` (default) reruns the step and everything downstream
        of it, because those steps consumed its output; `only` reruns the step alone and leaves
        every other result — and approval — as it is.

        A rerun also goes through the Control gate (Phase-1 review issue 2): `create` and
        `run_sync` both do, and if rerun did not, "keep an old run -> cancel -> rerun" would be
        an express lane around the policy. The gate evaluates **the definition in the
        snapshot**, which matches what actually executes this time.
        """
        if mode not in ("all", "only"):
            raise BadRequest("mode must be 'all' or 'only'")
        run, wf, params, downstream = self._rerun_context(run_id, stage, step)
        self.control.enforce(wf, application_id=self.application_id)
        engine = get_engine()
        include_downstream = mode == "all"
        if not engine.submit_rerun(wf, run_id, stage, step, params, include_downstream):
            raise Conflict("This run is executing and cannot be rerun")
        executed = downstream if include_downstream else []
        self.repos.audit.record(
            action="run.rerun", actor=actor, request_id=request_id,
            target_type="run", target_id=run_id,
            application_id=self.application_id,
            details={"stage": stage, "step": step, "mode": mode,
                     "downstream": len(executed)},
        )
        incr("runs_rerun_requested")
        return {
            "run_id": run_id,
            "accepted": True,
            "mode": mode,
            "target": {"stage": stage, "step": step},
            "downstream": [{"stage": s, "step": p} for s, p in sorted(executed)],
            "count": len(executed),
        }

    def _rerun_context(self, run_id: str, stage: str, step: str
                       ) -> Tuple[Dict[str, Any], Any, Dict[str, Any], Any]:
        """Common validation before a rerun; returns (run, workflow, params, downstream)."""
        run_id = safe_run_id(run_id)
        run = self._require_run(run_id)
        if run["status"] in ("pending", "running", "waiting"):
            raise Conflict("The run is executing; it can be rerun after it finishes")
        # A rerun uses "the definition as it was then": the source directory may already have
        # synced to a new rev / been edited
        wf = load_snapshot(self.settings, run_id,
                           source_path=run.get("workflow_path") or "", repos=self.repos)
        if wf is None:
            try:
                wf = self._load_workflow(run.get("workflow", ""),
                                         run.get("workflow_path", ""))
            except Exception as exc:
                raise Conflict(f"Cannot load the workflow (the file may have been modified or "
                               f"deleted): {exc}") from exc
        self._find_step(wf, stage, step)
        # The workspace is no longer a precondition: if the local directory is missing (a
        # different instance ran the original attempt, or retention purged local files while
        # the run row survived), the engine recreates it and restores declared artifacts from
        # the artifact store. Only the workflow snapshot + context rows (PostgreSQL) are needed.
        return run, wf, run.get("params") or {}, dependent_steps(wf, stage, step)

    @staticmethod
    def _find_step(wf, stage_name: str, step_name: str):
        for st in wf.stages:
            if st.name != stage_name:
                continue
            for sp in st.steps:
                if sp.name == step_name:
                    return sp
        raise NotFound(f"No such step in the workflow: {stage_name}/{step_name}")

    def delete(self, run_id: str, actor: str = "", request_id: str = "") -> Dict[str, Any]:
        run_id = safe_run_id(run_id)
        run = self._require_run(run_id)
        if run["status"] in ("pending", "running", "waiting"):
            raise Conflict("The run is in progress, cancel it first")
        # The run is the source of truth for release status: freeze the terminal state into the
        # ledger snapshot before deleting, otherwise releases.status would stay pending forever
        try:
            self.repos.releases.sync_status(run_id)
        except Exception as exc:  # a failed write-back does not block deletion
            _log.warning("Failed to write back the release snapshot: %s", exc)
        self.repos.runs.delete(run_id)
        self.repos.artifacts.purge_files(run_id)
        _purge_run_files(run_id, self.settings)
        self.repos.audit.record(action="run.delete", actor=actor, request_id=request_id,
                                target_type="run", target_id=run_id,
                                application_id=self.application_id,
                                details={"workflow": run.get("workflow", "")})
        return {"id": run_id, "deleted": True}

    # ------------------------------------------------------------ logs / artifacts

    def logs(self, run_id: str, limit: int = 500, stage: str = "", step: str = "",
             level: str = "") -> Dict[str, Any]:
        run_id = safe_run_id(run_id)
        self._require_run(run_id)
        limit = max(1, min(int(limit or 500), 5000))
        return {
            "run_id": run_id,
            "items": log_read(run_id, limit=limit, stage=stage or None,
                              step=step or None, level=level or None,
                              repos=self.repos, settings=self.settings),
        }

    def artifacts(self, run_id: str, stage_id: str = "",
                  limit: int = 5000) -> List[Dict[str, Any]]:
        run_id = safe_run_id(run_id)
        self._require_run(run_id)
        return self.repos.artifacts.list_by_run(run_id, stage_id or None, limit=limit)

    def artifact_file(self, run_id: str, rel_path: str):
        run_id = safe_run_id(run_id)
        self._require_run(run_id)
        try:
            return self.repos.artifacts.resolve(run_id, rel_path)
        except Exception as exc:
            raise NotFound(str(exc)) from exc

    def artifact_preview(self, run_id: str, rel_path: str) -> Dict[str, Any]:
        """Text preview of an artifact.

        Three different answers, deliberately not merged into one 404: the run does not exist,
        the file does not exist, or the file exists but is binary. The last one used to answer
        "404 not found", which reads as "the artifact is gone" (report A6).
        """
        run_id = safe_run_id(run_id)
        self._require_run(run_id)
        try:
            return self.repos.artifacts.read_text(run_id, rel_path)
        except ArtifactBinaryError as exc:
            raise UnsupportedMediaType(str(exc)) from exc
        except Exception as exc:
            raise NotFound(str(exc)) from exc

    def artifact_stream(self, run_id: str, rel_path: str):
        """Return ``(fileobj, filename, size)`` for a streaming download.

        The GCS backend streams from the bucket through the application (the run's ownership
        was already checked), so the bucket is never exposed and no signing IAM is needed.
        """
        run_id = safe_run_id(run_id)
        self._require_run(run_id)
        repo = self.repos.artifacts
        if not repo.exists_file(run_id, rel_path):
            raise NotFound("Artifact file not found")
        meta = repo.get(run_id, rel_path)
        name = (meta or {}).get("name") or Path(rel_path).name
        size = repo.stat_file(run_id, rel_path)
        return repo.open(run_id, rel_path), name, size


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _purge_run_files(run_id: str, settings: Settings) -> None:
    """Delete the run directory and workspace on disk (a failure does not affect the already
    deleted DB records)."""
    for path in (settings.run_dir(run_id), settings.workspace_dir(run_id)):
        try:
            shutil.rmtree(path, ignore_errors=True)
        except (OSError, TypeError):
            pass


def reap_stale_runs(repos: Repositories, settings: Settings,
                    older_than: Optional[timedelta] = None) -> int:
    """After a restart, converge running/pending runs that can no longer execute to
    canceled."""
    delta = older_than or timedelta(minutes=5)
    cutoff = (datetime.now(timezone.utc) - delta).isoformat()
    n = repos.runs.reap_stale(cutoff)
    if n:
        _log.warning("Found %s stale runs after restart, marked as canceled", n)
    return n
