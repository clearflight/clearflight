"""Release service: translate "release version X of component Y" into a workflow run, and
keep the ledger.

One release = one record in the releases table + one run (execution still reuses the engine
and run details). The version, component name and environment are injected into params with
the highest priority, so the ledger and the execution see the same values.
"""
from __future__ import annotations

import re
import threading
import uuid
from typing import Any, Dict, List, Optional

from ..core.config import Settings, get_settings
from ..core.logging import get_logger
from ..core.metrics import incr
from ..repositories import Repositories, get_repositories
from ..repositories.releases import STANDARD_STAGES
from ..repositories.step_reports import lights_of
from .components import ComponentService
from .errors import BadRequest, Conflict, NotFound
from .labels import MAX_BATCH, MAX_LABELS, clean_labels, merge_labels, parse_search
from .runs import RunService

_log = get_logger("clearflight.releases")

VERSION_RE = re.compile(r"^[0-9A-Za-z._+-]{1,64}$")
TERMINAL = ("success", "failed", "canceled")

# Serialize label writes in this process; releases have no revision token, so the read-merge-write
# in add_tags() would otherwise drop a label when two people tag at the same instant.
_TAG_LOCK = threading.Lock()


class ReleaseService:
    def __init__(self, repos: Optional[Repositories] = None,
                 settings: Optional[Settings] = None,
                 application_id: str = "default"):
        self.repos = repos or get_repositories()
        self.settings = settings or get_settings()
        self.application_id = application_id or "default"
        self.components = ComponentService(self.settings, self.repos,
                                           application_id=self.application_id)
        self.runs = RunService(self.repos, self.settings,
                               application_id=self.application_id)

    # ---------------------------------------------------------------- create

    def create(self, component: str, version: str = "", pipeline: str = "", env: str = "",
               params: Optional[Dict[str, Any]] = None, backend: Optional[str] = None,
               actor: str = "", request_id: str = "",
               pipeline_id: str = "",
               actor_id: str = "", actor_source: str = "",
               branch: str = "") -> Dict[str, Any]:
        comp = self.components.require(component)
        pipe = self._pick_pipeline(comp, pipeline, env, pipeline_id)

        version = (version or "").strip() or self.suggest_version(component, pipe["env"])
        if not VERSION_RE.match(version):
            raise BadRequest("Version may only contain letters, digits, . _ + - (max 64)")
        env = pipe["env"]

        if self.repos.releases.has_active(
                component, version, env, application_id=self.application_id):
            raise Conflict(
                f"{component} {version} is already being released in {env}, wait for it to "
                f"finish or cancel it first")
        if self.repos.releases.has_success(
                component, version, env, application_id=self.application_id):
            raise Conflict(
                f"{component} {version} has already been released successfully in {env}, "
                f"bump the version")

        merged: Dict[str, Any] = {}
        merged.update(pipe.get("params") or {})
        merged.update(params or {})
        # Component metadata, namespaced so it cannot collide with the workflow's own vars.
        # A template only describes metadata (see component_templates.py); it never changes
        # what a release runs, so this is exposed for opt-in use in templates:
        #   {{ component_meta.custom.jdk | default('17') }}
        # `branch` is the branch chosen in the release dialog, falling back to the component's
        # saved branch. The whole custom object travels with the release params (and evidence).
        component_meta: Dict[str, Any] = {
            "name": comp.get("name") or component,
            "branch": (branch or comp.get("branch") or "").strip(),
            "custom": dict(comp.get("custom") or {}),
        }
        # The ledger fields must win: otherwise user params would make the "released version"
        # differ from the "executed version"
        merged.update({"version": version, "component": component, "env": env,
                       "component_meta": component_meta})

        run = self.runs.create(
            workflow=pipe.get("name") or "",
            workflow_path=pipe.get("path") or "",
            params=merged,
            backend=backend,
            actor=actor,
            request_id=request_id,
            application_id=self.application_id,
            actor_id=actor_id, actor_source=actor_source,
        )
        run_id = run["id"]
        release_id = uuid.uuid4().hex[:12]
        self.repos.releases.create(
            release_id=release_id,
            component=component,
            version=version,
            env=env,
            workflow=run.get("workflow") or pipe.get("name") or "",
            workflow_path=run.get("workflow_path") or pipe.get("path") or "",
            run_id=run_id,
            params=merged,
            created_by=actor or "",
            request_id=request_id,
            application_id=self.application_id,
        )
        incr("releases_created", component=component)
        self.repos.audit.record(
            action="release.create", actor=actor, request_id=request_id,
            target_type="release", target_id=release_id,
            application_id=self.application_id,
            details={"component": component, "version": version, "env": env,
                     "workflow": run.get("workflow", ""), "run_id": run_id})
        return self.detail(release_id) or {"id": release_id, "status": "pending"}

    def _pick_pipeline(self, comp: Dict[str, Any], pipeline: str, env: str,
                       pipeline_id: str = "") -> Dict[str, Any]:
        """Pick one bound pipeline.

        Priority: id -> exact pipeline+env -> pipeline -> env -> the one flagged default ->
        the first.

        The id is the identity of the binding and is the most precise; the following
        combinations exist for "the same pipeline bound twice": pipeline alone hits the first
        one, and adding env locates it uniquely. The last two tiers are the fallback when
        nothing is specified -- old components have no default flag, so the first entry in
        list order is taken.
        """
        pipes: List[Dict[str, Any]] = comp.get("pipelines") or []
        if not pipes:
            raise BadRequest(f"Component {comp['name']} has no pipeline bound")
        if pipeline_id:
            for p in pipes:
                if p.get("id") == pipeline_id:
                    return p
            raise BadRequest(
                f"Component {comp['name']} has no binding with id {pipeline_id}")
        if pipeline and env:
            for p in pipes:
                if p.get("env") == env and pipeline in (p.get("name"), p.get("display"), p.get("path")):
                    return p
        if pipeline:
            for p in pipes:
                if pipeline in (p.get("name"), p.get("display"), p.get("path")):
                    return p
            raise BadRequest(f"Component {comp['name']} has no pipeline bound: {pipeline}")
        if env:
            for p in pipes:
                if p.get("env") == env:
                    return p
            raise BadRequest(
                f"Component {comp['name']} has no pipeline for the {env} environment")
        for p in pipes:
            if p.get("default"):
                return p
        return pipes[0]

    def suggest_version(self, component: str, env: str = "") -> str:
        return self.components.next_version(component, env)

    # ---------------------------------------------------------------- queries

    def list(self, limit: int = 20, cursor: str = "", component: str = "",
             status: str = "", env: str = "", tags: Any = "", q: str = "") -> Dict[str, Any]:
        # `tags` accepts the raw query string ("prod hotfix") or an already-split list; both
        # routes end up in the same AND filter.
        wanted = tags if isinstance(tags, (list, tuple)) else parse_search(str(tags or ""))
        limit = max(1, min(int(limit or 20), 100))
        page = self.repos.releases.page(limit=limit, cursor=cursor or "",
                                        component=component or "", status=status or "",
                                        env=env or "", tags=list(wanted), q=q or "",
                                        application_id=self.application_id)
        items = page["items"]
        if items:
            for it in items:
                self._sync(it)
            stages = self.repos.stages.list_by_runs(
                [i["run_id"] for i in items if i.get("run_id")])
            reports = self.repos.step_reports.list_by_runs(
                [i["run_id"] for i in items if i.get("run_id")])
            for it in items:
                it["stages"] = stages.get(it.get("run_id") or "", [])
                by_stage = reports.get(it.get("run_id") or "", {})
                for st in it["stages"]:
                    lights = lights_of(by_stage.get(st.get("id")))
                    # `report: null` means "nothing to show" — the cell must look exactly like
                    # it did before this feature, not like a report that failed to load.
                    st["report"] = {"lights": lights} if lights else None
        return page

    def detail(self, release_id: str) -> Optional[Dict[str, Any]]:
        item = self.repos.releases.get(release_id, application_id=self.application_id)
        if not item:
            return None
        self._sync(item)
        if item.get("run_id"):
            item["run"] = self.runs.detail(item["run_id"])
            item["stages"] = (item["run"] or {}).get("stages", [])
        else:
            item["run"] = None
            item["stages"] = []
        return item

    def stats(self) -> Dict[str, Any]:
        counts = self.repos.releases.status_counts(self.application_id)
        total = sum(counts.values())
        active = counts.get("pending", 0) + counts.get("running", 0) + counts.get("waiting", 0)
        return {
            "counts": counts,
            "active": active,
            "total": total,
            "success_rate": round(
                counts.get("success", 0) / max(total - active, 1) * 100, 1),
            "components": len({c["name"] for c in self.components.list()}),
        }

    # ---------------------------------------------------------------- ledger columns

    def columns(self) -> Dict[str, Any]:
        """Stage columns of the ledger, materialised on first read.

        The set is **not** derived from the current page any more: paging used to add and drop
        columns whenever the next 20 rows came from a different workflow.
        """
        seen = self.repos.stages.names_for_application(self.application_id)
        rows = self.repos.ledger_columns.list(self.application_id)
        if not rows:
            rows = self._seed_columns(seen)
        missing = [s["name"] for s in seen if s["name"] not in {r["name"] for r in rows}]
        if missing:
            self.repos.ledger_columns.append_missing(self.application_id, missing,
                                                     actor="system")
            rows = self.repos.ledger_columns.list(self.application_id)
        return self._column_view(rows, seen)

    def save_columns(self, columns: List[Dict[str, Any]], actor: str = "",
                     request_id: str = "") -> Dict[str, Any]:
        """Replace the whole list. An empty list means "back to the seeded default"."""
        names: List[str] = []
        for col in columns:
            name = (col.get("name") or "").strip()
            if not name:
                raise BadRequest("Column name must not be empty")
            if name in names:
                raise BadRequest(f"Duplicate column: {name}")
            names.append(name)
        if len(names) > 60:
            raise BadRequest("At most 60 stage columns can be configured")

        if not names:
            self.repos.ledger_columns.delete_all(self.application_id)
            self.repos.audit.record(
                action="release.columns.reset", actor=actor, request_id=request_id,
                target_type="application", target_id=self.application_id,
                application_id=self.application_id)
            return self.columns()

        self.repos.ledger_columns.replace(
            self.application_id,
            [{"name": (c.get("name") or "").strip(),
              "label": (c.get("label") or "").strip(),
              "visible": bool(c.get("visible", True))} for c in columns],
            actor=actor)
        self.repos.audit.record(
            action="release.columns.update", actor=actor, request_id=request_id,
            target_type="application", target_id=self.application_id,
            application_id=self.application_id,
            details={"columns": len(names), "visible": sum(
                1 for c in columns if c.get("visible", True))})
        return self.columns()

    def _seed_columns(self, seen: List[Dict[str, str]]) -> List[Dict[str, Any]]:
        """Materialise the initial layout from the most recent release's stage order.

        Built-in stages are kept when this application has actually run them, even if the newest
        workflow does not contain them -- otherwise one small pipeline released last would remove
        `test` / `release` from everybody's ledger. Stages that never ran are not invented.
        """
        run_id = self.repos.releases.latest_run_id(self.application_id)
        ref = [s["name"] for s in self.repos.stages.list_by_run(run_id)] if run_id else []
        seen_names = {s["name"] for s in seen}
        seed = [n for n in STANDARD_STAGES if n in ref or n in seen_names]
        seed += [n for n in ref if n not in seed]
        if not seed:
            seed = list(STANDARD_STAGES)
        self.repos.ledger_columns.replace(
            self.application_id, [{"name": n, "label": "", "visible": True} for n in seed],
            actor="system")
        return self.repos.ledger_columns.list(self.application_id)

    def _column_view(self, rows: List[Dict[str, Any]],
                     seen: List[Dict[str, str]]) -> Dict[str, Any]:
        display = {s["name"]: s.get("display") or "" for s in seen}
        return {"columns": [
            {"name": r["name"], "label": r.get("label") or "",
             "display": display.get(r["name"], ""),
             "position": r["position"], "visible": bool(r["visible"]),
             "standard": r["name"] in STANDARD_STAGES,
             "seen": r["name"] in display}
            for r in rows]}

    # ---------------------------------------------------------------- labels

    def tag_usage(self) -> Dict[str, Any]:
        """Labels used in this ledger, most used first (the search box's suggestions)."""
        return {"tags": self.repos.releases.tag_usage(self.application_id)}

    def add_tags(self, ids: List[str], *, add: Optional[List[str]] = None,
                 remove: Optional[List[str]] = None, actor: str = "",
                 request_id: str = "") -> Dict[str, Any]:
        """Add / remove labels on several releases at once.

        Row by row, not one big statement: the merge is case-insensitive and has to see the
        current list, which a set-based UPDATE would make unreadable. Releases have no revision
        token (nothing else edits them), so the only risk is two label writes racing; the
        in-process lock closes that window within one worker, and a lost label from two workers
        at the same instant is recoverable by tagging again — unlike a lost release.

        Validation happens **before the first write**, so a typo cannot leave half the
        selection labelled.
        """
        add_list = clean_labels(add, kind="add")
        remove_list = clean_labels(remove, kind="remove")
        if not add_list and not remove_list:
            raise BadRequest("Specify at least one label to add or remove")

        wanted: List[str] = []
        for raw in ids or []:
            rid = str(raw or "").strip()
            if rid and rid not in wanted:
                wanted.append(rid)
        if not wanted:
            raise BadRequest("Choose at least one release")
        if len(wanted) > MAX_BATCH:
            raise BadRequest(f"At most {MAX_BATCH} releases per request")

        updated: List[str] = []
        unchanged = 0
        missing: List[str] = []
        skipped: List[Dict[str, str]] = []
        with _TAG_LOCK:
            for rid in wanted:
                item = self.repos.releases.get(rid, application_id=self.application_id)
                if not item:
                    missing.append(rid)
                    continue
                before = list(item.get("tags") or [])
                after = merge_labels(before, add_list, remove_list)
                if after == before:
                    unchanged += 1
                    continue
                if len(after) > MAX_LABELS:
                    skipped.append({"id": rid,
                                    "reason": f"at most {MAX_LABELS} labels per release"})
                    continue
                if self.repos.releases.set_tags(
                        rid, after, application_id=self.application_id):
                    updated.append(rid)
                else:
                    missing.append(rid)

        try:
            self.repos.audit.record(
                action="release.tags", actor=actor, request_id=request_id,
                target_type="release", target_id=",".join(updated)[:200],
                application_id=self.application_id,
                details={"releases": updated, "add": add_list, "remove": remove_list,
                         "unchanged": unchanged, "missing": missing, "skipped": skipped})
        except Exception as exc:  # auditing is a side channel
            _log.warning("Failed to write audit record: %s", exc)

        return {"updated": len(updated), "unchanged": unchanged, "ids": updated,
                "missing": missing, "skipped": skipped,
                "tags": add_list, "removed": remove_list}

    # ---------------------------------------------------------------- control

    def cancel(self, release_id: str, actor: str = "", request_id: str = "") -> Dict[str, Any]:
        item = self.repos.releases.get(release_id, application_id=self.application_id)
        if not item:
            raise NotFound(f"Release not found: {release_id}")
        if not item.get("run_id"):
            raise Conflict("The run history of this release has been cleaned up and cannot "
                           "be canceled")
        self.runs.cancel(item["run_id"], actor=actor, request_id=request_id)
        self._sync(item)
        self.repos.audit.record(action="release.cancel", actor=actor, request_id=request_id,
                                target_type="release", target_id=release_id,
                                application_id=self.application_id)
        return self.detail(release_id) or item

    # ---------------------------------------------------------------- internals

    def _sync(self, item: Dict[str, Any]) -> None:
        """Lazily write the snapshot back on a terminal status (a failure does not affect
        display: the read path already treats the run as the source of truth)."""
        if not item.get("run_id") or item.get("status") not in TERMINAL:
            return
        try:
            if self.repos.releases.sync_status(item["run_id"]):
                fresh = self.repos.releases.get(item["id"], application_id=self.application_id)
                if fresh:
                    item.update(fresh)
        except Exception as exc:  # a failed write-back must never break queries
            _log.debug("Failed to write back release status: %s", exc)
