"""Workflow service: discover / load / validate / summarize."""
from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml

from ..core.config import Settings, get_settings
from ..core.logging import get_logger
from ..core.security import PathPolicy, SecurityError
from ..schema import Workflow, WorkflowError, load_workflow_dict, load_workflow_file

_log = get_logger("clearflight.workflows")


class WorkflowService:
    def __init__(self, settings: Optional[Settings] = None):
        self.settings = settings or get_settings()
        self.paths = PathPolicy(self.settings)

    # ------------------------------------------------------------ queries

    def list(self, refresh: bool = False) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        seen: set = set()
        for d in self.settings.workflow_dirs:
            if not d.exists():
                continue
            for p in sorted(d.rglob("*")):
                if p.suffix.lower() not in (".yml", ".yaml"):
                    continue
                rp = str(p.resolve())
                if rp in seen:
                    continue
                seen.add(rp)
                try:
                    wf = load_workflow_file(p)
                except WorkflowError:
                    continue  # plain ansible playbooks fail validation, skip silently
                out.append(self.summary(wf))
        out.sort(key=lambda x: x["name"])
        return out

    def get(self, name_or_path: str) -> Optional[Dict[str, Any]]:
        for item in self.list():
            if item["name"] == name_or_path or item["path"] == name_or_path:
                return item
        # A direct path is also allowed, but only inside this application's own directories
        try:
            p = self._confine(self.paths.workflow_file(name_or_path))
        except SecurityError:
            return None
        try:
            return self.summary(load_workflow_file(p))
        except WorkflowError:
            return None

    def load(self, name_or_path: str) -> Workflow:
        """Load an executable object; raise NotFound when it does not exist."""
        from .errors import NotFound

        item = self.get(name_or_path)
        if not item:
            raise NotFound(f"Workflow not found: {name_or_path}")
        return load_workflow_file(item["path"])

    def load_path(self, path: str) -> Workflow:
        p = self._confine(self.paths.workflow_file(path))
        try:
            return load_workflow_file(p)
        except WorkflowError as exc:
            from .errors import BadRequest

            raise BadRequest(str(exc)) from exc

    def _confine(self, p: Path) -> Path:
        """Reject a path that belongs to another application.

        `PathPolicy` deliberately allows the whole data dir and the project root -- module
        resolution needs that. Workflow paths must be narrower: without this check any member
        could read, and run, another application's YAML by passing its absolute path.
        """
        target = p.resolve()
        roots = [d.resolve() for d in self.settings.workflow_dirs]
        for root in roots:
            if target == root or root in target.parents:
                return target
        raise SecurityError(
            f"workflow path is outside this application: {target}", "not_found", 404)

    # ------------------------------------------------------------ validation

    def validate_text(self, text: str, application_id: str = "",
                      repos: Optional[Any] = None) -> Dict[str, Any]:
        """Validate a piece of YAML text (without writing it to disk).

        `application_id` enables the app-scoped warnings: a `roles:` entry that the
        application does not define, or a `roles:` on a step that is not a manual gate (so the
        declaration can never take effect).
        """
        try:
            raw = yaml.safe_load(text or "")
        except yaml.YAMLError as exc:
            return {"valid": False, "errors": [f"YAML parse failed: {exc}"], "workflow": None,
                    "warnings": []}
        if not isinstance(raw, dict):
            return {"valid": False, "errors": ["Workflow must be a YAML mapping"],
                    "workflow": None, "warnings": []}
        try:
            wf = load_workflow_dict(raw)
        except WorkflowError as exc:
            return {"valid": False, "errors": _split_errors(str(exc)), "workflow": None,
                    "warnings": []}
        warnings = self._role_warnings(wf, application_id, repos)
        return {"valid": True, "errors": [], "workflow": self.summary(wf),
                "warnings": warnings}

    def _role_warnings(self, wf: Workflow, application_id: str,
                       repos: Optional[Any]) -> List[str]:
        """App-scoped warnings that cannot be raised as errors (the workflow may be a draft
        for another application)."""
        out: List[str] = []
        defined = set()
        if application_id and repos is not None:
            from .roles import RoleService
            defined = {r["name"] for r in
                       RoleService(repos, application_id).list()}
        for stage in wf.stages:
            for st in stage.steps:
                if not st.roles:
                    continue
                effective = st.trigger or wf.trigger or "manual"
                if effective != "manual" and not st.inputs:
                    out.append(
                        f"{stage.name}/{st.name}: roles {st.roles} has no effect because the "
                        f"step is not a manual gate (trigger={effective or 'auto'})")
                if defined:
                    unknown = [r for r in st.roles if r not in defined]
                    if unknown:
                        out.append(
                            f"{stage.name}/{st.name}: role(s) {unknown} are not defined in "
                            f"this application — only administrators can pass this gate")
        return out

    # ------------------------------------------------------------ summary

    def summary(self, wf: Workflow) -> Dict[str, Any]:
        default_parallel = self.settings.stage_parallel_default
        return {
            "name": wf.name,
            "description": wf.description or "",
            "version": wf.version,
            "path": wf.path or "",
            "stages": [
                {
                    "name": s.name,
                    "display": s.display or s.name,
                    "needs": list(s.needs),
                    "parallel": s.parallel,
                    "parallel_effective": s.is_parallel(default_parallel),
                    "when": s.when,
                    "steps": [
                        {
                            "name": st.name,
                            "module": (
                                f"{len(st.tasks)} tasks ("
                                + ", ".join(t.module or f"playbook:{t.playbook}" or "?" for t in st.tasks)
                                + ")"
                                if st.tasks
                                else (st.module or f"playbook:{st.playbook}")
                            ),
                            "tasks": [
                                {"name": t.name or "", "module": t.module or f"playbook:{t.playbook}",
                                 "when": t.when, "ignore_errors": t.ignore_errors}
                                for t in st.tasks
                            ] if st.tasks else None,
                            "description": st.description or "",
                            "needs": list(st.needs),
                            "when": st.when,
                            "retries": st.retries,
                            "trigger": st.trigger or "",
                            "roles": list(st.roles),
                            # A step that declares inputs pauses mid-run to wait for a form;
                            # expose the field names to the UI so the list page shows which
                            # steps are approval gates.
                            "inputs": [si.key for si in st.inputs] if st.inputs else [],
                        }
                        for st in s.steps
                    ],
                }
                for s in wf.stages
            ],
            "on_failure": list(wf.on_failure),
            "total_steps": wf.total_steps,
            "user_credentials": _user_credential_names(wf),
            "vars": dict(wf.vars or {}),
        }


def _user_credential_names(wf) -> List[str]:
    """Every personal credential name the workflow declares, in declaration order."""
    names: List[str] = list(wf.user_credentials or [])
    for stage in wf.stages:
        names += list(stage.user_credentials or [])
        for step in stage.steps:
            names += list(step.user_credentials or [])
    out: List[str] = []
    for name in names:
        if name and name not in out:
            out.append(name)
    return out


def _split_errors(text: str) -> List[str]:
    """Pydantic errors come as one big blob; splitting them per line reads better."""
    raw = text.replace("ValidationError", "").strip()
    lines = [ln.strip(" -") for ln in raw.splitlines() if ln.strip()]
    return lines[:20] or [text]
