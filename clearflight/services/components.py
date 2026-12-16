"""Component service: the component registry lives in the database (`components` +
`component_pipelines`).

A component is created and edited through the UI or the HTTP API, and nowhere else. Until 3.1.0
`components/*.yml` was a second entry point: the directory was scanned on every read, hand
edits won on "Rescan", and every write was mirrored back to a file. That dual-write made "what
does releasing this component run" depend on which of the two had been touched last, and it
kept a whole state machine (`synced` / `pending` / `detached`) alive to describe a copy nobody
read. The file channel is gone; `GET /components/{name}/yaml` still renders a row as yml text
for export, but the text is never written to disk and never read back.

Consequences worth knowing:

* Dropping a yml into the directory does nothing -- create the component in the UI (or
  `POST /components`) instead.
* Deleting a row is the only way to delete a component; no file is removed with it.
"""
from __future__ import annotations

import json
import threading
from typing import Any, Dict, List, Optional

from ..components import (NAME_RE, PipelineRef, normalize_pipelines, render_component_yaml)
from ..core.db import IntegrityError
from ..core.config import Settings, get_settings
from ..core.logging import get_logger
from ..repositories import Repositories, get_repositories
from ..services import versions
from .component_templates import (ComponentTemplateService, field_issues, validate_custom)
from .errors import AppError, BadRequest, Conflict, FieldValidation, NotFound
from .git_credentials import GitCredentialEnv
from .git_probe import DEFAULT_TIMEOUT, READ_FILE_TIMEOUT, probe, validate_build_file
from .labels import MAX_BATCH, MAX_LABELS, clean_labels, merge_labels
from .workflow_source import app_settings, validate_repo_url

_log = get_logger("clearflight.components")

# Sentinel for "the caller did not mention the template" (an empty string means "detach").
UNSET = object()

# Serialize writes within the process. Across processes the revision token and the
# `UNIQUE(application_id, name)` constraint are the backstop.
_WRITE_LOCK = threading.Lock()


class ComponentService:
    def __init__(self, settings: Optional[Settings] = None,
                 repos: Optional[Repositories] = None,
                 application_id: str = "default"):
        self.settings = settings or get_settings()
        self.application_id = application_id or "default"
        # If this app's workflow comes from a git repository, workflow_dirs points at the
        # checkout directory -- the workflow referenced by component validation must be findable
        # there, otherwise the binding passes now and blows up only at run time.
        self.app_settings = app_settings(self.settings, self.application_id, repos)
        self._repos = repos
        # template id -> row, filled on first use; a page lists components and their cards
        # both need the field schema, and one query per card would be N+1
        self._tpl_map: Optional[Dict[str, Dict[str, Any]]] = None

    @property
    def repos(self) -> Repositories:
        if self._repos is None:
            self._repos = get_repositories()
        return self._repos

    # ---------------------------------------------------------------- queries

    def list(self, template: str = "") -> List[Dict[str, Any]]:
        self._tpl_map = None
        rows = self.repos.components.list(self.application_id)
        if template:
            wanted = self.templates.resolve(template)
            rows = [r for r in rows if wanted and r.get("template_id") == wanted["id"]]
        names = [c["name"] for c in rows]
        last: Dict[str, Any] = {}
        try:
            last = self.repos.releases.last_by_components(
                names, application_id=self.application_id)
        except Exception as exc:  # components must be listed even if the release ledger fails
            _log.warning("Failed to read the latest releases: %s", exc)
        out = [self._decorate(self.summary(r), last.get(r["name"])) for r in rows]
        out.sort(key=lambda x: (x.get("display") or x.get("name") or ""))
        return out

    def get(self, name: str) -> Optional[Dict[str, Any]]:
        self._tpl_map = None
        row = self.repos.components.get(self.application_id, name)
        if row is None:
            return None
        try:
            last = self.repos.releases.last_by_components(
                [name], application_id=self.application_id).get(name)
        except Exception:
            last = None
        return self._decorate(self.summary(row), last)

    def require(self, name: str) -> Dict[str, Any]:
        item = self.get(name)
        if not item:
            raise NotFound(f"Component not found: {name}")
        return item

    def _row(self, name: str) -> Dict[str, Any]:
        row = self.repos.components.get(self.application_id, name)
        if row is None:
            raise NotFound(f"Component not found: {name}")
        return row

    @property
    def templates(self) -> ComponentTemplateService:
        return ComponentTemplateService(repos=self.repos, application_id=self.application_id)

    def _template_for(self, row: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """The template a component points at, or None. Cached for the request's lifetime."""
        template_id = (row or {}).get("template_id") or ""
        if not template_id:
            return None
        if self._tpl_map is None:
            self._tpl_map = {t["id"]: t
                             for t in self.repos.component_templates.list(self.application_id)}
        return self._tpl_map.get(template_id)

    def next_version(self, name: str, env: str = "") -> str:
        """Suggested version for the next release: latest in the same env -> latest overall ->
        default_version."""
        row = self.repos.components.get(self.application_id, name) or {}
        default = row.get("default_version") or versions.DEFAULT_VERSION
        try:
            current = self.repos.releases.latest_version(
                name, env, application_id=self.application_id)
            if not current and env:
                current = self.repos.releases.latest_version(
                    name, application_id=self.application_id)
        except Exception:
            current = None
        return versions.next_version(current, default)

    def version_hint(self, name: str, env: str = "") -> Dict[str, Any]:
        """Version info for the create-release dialog: current version / suggested / fallback."""
        row = self.repos.components.get(self.application_id, name)
        if row is None:
            raise NotFound(f"Component not found: {name}")
        default = row.get("default_version") or versions.DEFAULT_VERSION
        pipelines = row.get("pipelines") or []
        current = None
        try:
            if env:
                current = self.repos.releases.latest_version(
                    name, env, application_id=self.application_id)
            if not current:
                current = self.repos.releases.latest_version(
                    name, application_id=self.application_id)
        except Exception as exc:  # a suggestion is still needed when the ledger fails
            _log.warning("Failed to read the latest version of component %s: %s", name, exc)
        return {
            "component": name,
            "env": env or (pipelines[0]["env"] if pipelines else "default"),
            "current": current or "",
            "next": versions.next_version(current, default),
            "default_version": default,
        }

    def default_env(self, name: str) -> str:
        row = self.repos.components.get(self.application_id, name)
        pipelines = (row or {}).get("pipelines") or []
        if not pipelines:
            return "default"
        return pipelines[0].get("env") or "default"

    # ---------------------------------------------------------------- write: bind workflows

    def check_pipelines(self, items: Any) -> List[PipelineRef]:
        """Validate a set of bindings; raise BadRequest when invalid (nothing is written)."""
        if items is None or not isinstance(items, list):
            raise BadRequest("pipelines must be a list")
        if not items:
            # A component with no binding cannot answer "what does releasing it run"
            raise BadRequest("A component must keep at least one workflow binding; they cannot "
                             "all be deleted")
        refs: List[PipelineRef] = []
        seen: set = set()
        for i, raw in enumerate(items):
            if not isinstance(raw, dict):
                raise BadRequest(f"pipeline must be an object: {raw!r}")
            params = raw.get("params") or {}
            if not isinstance(params, dict):
                raise BadRequest("pipeline.params must be an object")
            try:
                ref = PipelineRef(
                    id=str(raw.get("id") or "").strip() or f"p{i + 1}",
                    name=str(raw.get("name") or "").strip(),
                    path=str(raw.get("path") or "").strip(),
                    env=str(raw.get("env") or "").strip(),
                    display=(str(raw.get("display") or "").strip() or None),
                    params=dict(params),
                    default=bool(raw.get("default")),
                )
            except Exception as exc:
                raise BadRequest(f"Invalid pipeline definition: {_verr(exc)}") from exc
            # The identity is the id; env is just a label, and duplicates are perfectly legal
            # (two different workflows both without env both land on default -- exactly the
            # source of the old "duplicate environment" false alarm)
            if ref.id in seen:
                raise BadRequest(f"pipeline ids within a component must be unique: {ref.id}")
            seen.add(ref.id)
            refs.append(ref)
        if sum(1 for r in refs if r.default) > 1:
            raise BadRequest("At most one workflow can be marked default (default: true)")
        return refs

    def _check_workflow(self, ref: PipelineRef) -> Dict[str, Any]:
        """The workflow must really exist; otherwise it only blows up at "start release", which
        is too late."""
        from .workflows import WorkflowService

        key = ref.key
        item = WorkflowService(self.app_settings).get(key)
        if not item:
            raise BadRequest(f"Workflow not found: {key}")
        return item

    def create(
        self,
        name: str,
        *,
        display: str = "",
        description: str = "",
        repo: str = "",
        owner: str = "",
        build_file: str = "",
        pipelines: Any = None,
        template: str = "",
        custom: Optional[Dict[str, Any]] = None,
        actor: str = "",
        request_id: str = "",
        client_ip: str = "",
    ) -> Dict[str, Any]:
        """Create a component row.

        The form only collects what "a person knows and git does not": name, display name,
        description, repository, owner, which workflows to bind. **No git access at creation
        time** -- a probe requires handshaking the remote, private repositories can hang until
        timeout, and a freshly created component often does not even have repository permissions
        configured yet; branch / tag are queried live when the user opens the component
        (`refs()`), which is where a version really needs to be chosen. So the initial
        `default_version` is always 0.1.0 and `branch` is left out.

        Never overwrite an existing component: the same name returns 409.
        """
        # No automatic lowercasing: `MyComp` silently becoming `mycomp` makes people think they
        # created the wrong thing; telling them it must be lowercase is clearer.
        name = (name or "").strip()
        if not NAME_RE.match(name):
            raise BadRequest(
                "A component name may contain only lowercase letters/digits/./-/_ and must "
                "start with a letter or digit (max 64)")

        if self.repos.components.get(self.application_id, name):
            raise Conflict(f"Component {name} already exists")

        refs = self.check_pipelines(pipelines or [])
        for ref in refs:
            self._check_workflow(ref)   # binding a missing workflow would blow up too late

        repo = (repo or "").strip()
        if repo:
            try:
                repo = validate_repo_url(repo)
            except ValueError as exc:
                raise BadRequest(str(exc)) from exc
        try:
            build_file = validate_build_file(build_file)
        except ValueError as exc:
            raise BadRequest(str(exc)) from exc

        tpl = self.templates.resolve(template)
        if (template or "").strip() and tpl is None:
            raise FieldValidation([{
                "loc": ["body", "template"],
                "msg": f"Component template not found: {template}", "type": "value_error"}])
        fields = tpl["fields"] if tpl else []
        # Defaults are filled on create only: an edit that omits a field keeps its value
        # (see validate_custom), it must not silently reset it to the template default.
        values = validate_custom(fields, custom or {}, fill_defaults=bool(tpl))

        meta = {
            "name": name,
            "display": (display or "").strip(),
            "description": (description or "").strip(),
            "repo": repo,
            "branch": "",
            "owner": (owner or "").strip(),
            "tags": [],
            "default_version": "0.1.0",
            "build_file": build_file,
            "template_id": tpl["id"] if tpl else "",
            "custom": values,
        }
        pipes = _pipes_from_refs(refs)

        with _WRITE_LOCK:
            try:
                self.repos.components.insert(
                    self.application_id, meta, pipes, actor=actor, origin="ui")
            except IntegrityError as exc:  # unique(application_id, name)
                raise Conflict(f"Component {name} already exists") from exc

        out = self.get(name) or {}
        try:
            self.repos.audit.record(
                action="component.create",
                actor=actor,
                request_id=request_id,
                target_type="component",
                target_id=name,
                client_ip=client_ip or None,
                application_id=self.application_id,
                details={"repo": repo,
                         "template": (tpl or {}).get("name", ""),
                         "pipelines": [p.get("name") or p.get("path") for p in pipes]},
            )
        except Exception as exc:   # auditing is a side channel
            _log.warning("Failed to write audit record: %s", exc)
        return out

    def _scm_env(self) -> GitCredentialEnv:
        """Resolve this application's SCM credential into a git subprocess env.

        One application has one SCM credential; both workflow sync and the component refs /
        build-file reader use it, so the component repository must be reachable with the
        application's token.
        """
        app = self.repos.applications.get(self.application_id) or {}
        return GitCredentialEnv(self.repos, (app.get("scm_credential") or "").strip(),
                                self.application_id)

    def refs(self, name: str, *, refresh: bool = False,
             timeout: float = DEFAULT_TIMEOUT) -> Dict[str, Any]:
        """Read the component repository's refs live: default branch + tag list.

        Called only when the user opens a component (never from the list endpoint) -- a screen
        of a dozen components each handshaking the remote would drag the page down.

        A missing repo, an invalid URL and an unreachable remote all avoid raising; they are
        distinguished by `ok=False` + `error` (`no_repo` / `bad_repo` / `unreachable`) and the
        frontend shows the matching hint: "view repository info" is an auxiliary action and must
        not make the whole component detail page fail.
        """
        comp = self.get(name)
        if not comp:
            raise NotFound(f"Component not found: {name}")

        repo = (comp.get("repo") or "").strip()
        empty = {"component": name, "repo": repo, "ok": False,
                 "branch": "", "branches": [], "tags": [], "version": "", "error": ""}
        if not repo:
            return {**empty, "error": "no_repo"}
        try:
            repo = validate_repo_url(repo)
        except ValueError as exc:
            return {**empty, "repo": repo, "error": "bad_repo", "detail": str(exc)}

        try:
            with self._scm_env() as (env, credential_configured):
                meta = probe(repo, timeout=timeout, refresh=refresh, env=env,
                             credential_configured=credential_configured)
        except AppError:
            # The application's SCM credential name is dangling (deleted / never created):
            # report "missing token" instead of letting the detail endpoint 500.
            meta = {"ok": False, "branch": "", "branches": [], "tags": [], "version": "",
                    "error": "scm_token_missing",
                    "detail": "This repository needs authentication — configure an SCM token "
                              "for the application"}
        return {"component": name, "repo": repo, **meta}

    def file_version(self, name: str, branch: str = "",
                     timeout: float = READ_FILE_TIMEOUT) -> Dict[str, Any]:
        """Read the version from the component's build file on a branch. Never raises.

        Called by the release dialog after the user picks a branch: a shallow clone reads
        `build_file` (pom.xml / package.json / …) and parses its version. Every failure
        degrades to `ok=False` + `error`, so the dialog falls back to "type the version".
        """
        comp = self.get(name)
        if not comp:
            raise NotFound(f"Component not found: {name}")
        repo = (comp.get("repo") or "").strip()
        build_file = (comp.get("build_file") or "").strip()
        base = {"component": name, "repo": repo, "ok": False, "file": build_file,
                "branch": (branch or "").strip(), "version": "", "error": "", "detail": ""}
        if not repo:
            return {**base, "error": "no_repo"}
        if not build_file:
            return {**base, "error": "no_file"}

        from .git_probe import read_file_version

        try:
            with self._scm_env() as (env, credential_configured):
                meta = read_file_version(repo, branch, build_file, timeout=timeout,
                                         extra_env=env,
                                         credential_configured=credential_configured)
        except AppError:
            meta = {**base, "error": "scm_token_missing",
                    "detail": "This repository needs authentication — configure an SCM token "
                              "for the application"}
        return {"component": name, "repo": repo, **meta}

    def update(
        self,
        name: str,
        *,
        display: Optional[str] = None,
        description: Optional[str] = None,
        repo: Optional[str] = None,
        owner: Optional[str] = None,
        default_version: Optional[str] = None,
        build_file: Optional[str] = None,
        template: Any = UNSET,
        custom: Optional[Dict[str, Any]] = None,
        actor: str = "",
        request_id: str = "",
        client_ip: str = "",
        expected_mtime_ns: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Update a component's metadata and, optionally, its template values.

        `None` = do not change, an empty string = clear. `name` is not editable: it is the
        reference key in the release ledger, so renaming equals replacing the component
        (historical releases would no longer match).

        For `template`, "not mentioned" and "detach" must be distinguishable, so it uses a
        sentinel instead of `None`: `template=""` removes the template, leaving the values in
        place (they become historical, no longer rendered).

        Only the passed keys are touched; everything else keeps its value.
        """
        wanted: Dict[str, Any] = {}
        for key, value in (("display", display), ("description", description),
                           ("repo", repo), ("owner", owner),
                           ("default_version", default_version), ("build_file", build_file)):
            if value is not None:
                wanted[key] = str(value).strip()
        if wanted.get("default_version") == "":
            raise BadRequest("default_version cannot be empty")
        if wanted.get("repo"):
            try:
                wanted["repo"] = validate_repo_url(wanted["repo"])
            except ValueError as exc:
                raise BadRequest(str(exc)) from exc
        if "build_file" in wanted:
            try:
                wanted["build_file"] = validate_build_file(wanted["build_file"])
            except ValueError as exc:
                raise BadRequest(str(exc)) from exc

        row = self._row(name)
        expected = _token(expected_mtime_ns)
        if expected is not None and int(row["updated_ns"]) != expected:
            raise Conflict("The component was changed elsewhere, refresh and retry")

        current_template_id = row.get("template_id") or ""
        current_custom = dict(row.get("custom") or {})
        new_template_id = current_template_id
        new_custom = current_custom

        if template is not UNSET:
            ref = str(template or "").strip()
            tpl = self.templates.resolve(ref) if ref else None
            if ref and tpl is None:
                raise FieldValidation([{
                    "loc": ["body", "template"],
                    "msg": f"Component template not found: {ref}", "type": "value_error"}])
            new_template_id = tpl["id"] if tpl else ""
            fields = tpl["fields"] if tpl else []
            # Switching templates keeps every old value (keys the new schema does not
            # declare are carried over), and fills defaults for keys it declares and the
            # component never had.
            submitted = current_custom if custom is None else custom
            new_custom = validate_custom(fields, submitted, previous=current_custom,
                                         fill_defaults=bool(tpl))
        elif custom is not None:
            tpl = self._template_for(row)
            fields = tpl["fields"] if tpl else []
            if not fields:
                raise FieldValidation([{
                    "loc": ["body", "custom"],
                    "msg": "This component has no template; choose one before adding "
                           "custom fields", "type": "value_error"}])
            new_custom = validate_custom(fields, custom, previous=current_custom)

        if new_template_id != current_template_id:
            wanted["template_id"] = new_template_id
        if new_custom != current_custom:
            wanted["custom_json"] = json.dumps(
                new_custom, ensure_ascii=False, separators=(",", ":"))
        if not wanted:
            if template is not UNSET or custom is not None:
                # A PUT that repeats what is already stored is a no-op, not an error: the same
                # request with an unchanged `display` answers 200 `changed=false`, and one
                # endpoint must not have two answers for "there was nothing to do" (3.2.0
                # review). Only a request that carries no updatable field at all is refused.
                return {**self.summary(row), "changed": False}
            raise BadRequest("No fields to update")

        meta_keys = ("display", "description", "repo", "owner", "default_version", "build_file")
        meta_wanted = {k: v for k, v in wanted.items() if k in meta_keys}
        before = {k: str(row.get(k) or "").strip() for k in meta_wanted}
        if before == meta_wanted and len(meta_wanted) == len(wanted):
            # Write nothing when nothing changed: a bumped revision would make other pages
            # believe the component was modified
            return {**self.summary(row), "changed": False}

        with _WRITE_LOCK:
            changed = self.repos.components.update_meta(
                self.application_id, name, dict(wanted), actor=actor,
                expected_ns=int(row["updated_ns"]))
            if not changed:
                raise Conflict("The component was changed elsewhere, refresh and retry")

        self._tpl_map = None
        out = {**(self.get(name) or {}), "changed": True}
        diff = {k: {"before": before[k], "after": wanted[k]}
                for k in before if before[k] != wanted[k]}
        tpl_name = (self._template_for({"template_id": new_template_id}) or {}).get("name", "")
        try:
            self.repos.audit.record(
                action="component.update",
                actor=actor,
                request_id=request_id,
                target_type="component",
                target_id=name,
                client_ip=client_ip or None,
                application_id=self.application_id,
                details={"fields": diff,
                         "template": {"name": tpl_name,
                                      "changed": new_template_id != current_template_id},
                         "custom": {"added": sorted(set(new_custom) - set(current_custom)),
                                    "removed": sorted(set(current_custom) - set(new_custom))}},
            )
        except Exception as exc:  # auditing is a side channel
            _log.warning("Failed to write audit record: %s", exc)
        return out

    def add_tags(
        self,
        names: List[str],
        *,
        add: Optional[List[str]] = None,
        remove: Optional[List[str]] = None,
        actor: str = "",
        request_id: str = "",
        client_ip: str = "",
    ) -> Dict[str, Any]:
        """Add / remove labels on several components at once (the list view's bulk action).

        One row at a time, each with its own revision token: components are independent rows and
        an all-or-nothing transaction would hold a lock across the whole selection. A component
        that changed concurrently is retried once, then reported in `skipped` -- a stale "label
        added" toast is worse than "try again".

        Validation happens **before the first write**: a bad label rejects the whole request, so a
        typo cannot leave half the selection labelled.
        """
        add_list = clean_labels(add, kind="add")
        remove_list = clean_labels(remove, kind="remove")
        if not add_list and not remove_list:
            raise BadRequest("Specify at least one label to add or remove")

        wanted: List[str] = []
        for raw in names or []:
            name = str(raw or "").strip()
            if name and name not in wanted:
                wanted.append(name)
        if not wanted:
            raise BadRequest("Choose at least one component")
        if len(wanted) > MAX_BATCH:
            raise BadRequest(f"At most {MAX_BATCH} components per request")

        targets: List[Dict[str, Any]] = []
        missing: List[str] = []
        for name in wanted:
            row = self.repos.components.get(self.application_id, name)
            if row is None:
                missing.append(name)
            else:
                targets.append(row)
        if not targets:
            raise NotFound("No such component: " + ", ".join(missing[:5]))

        updated: List[str] = []
        unchanged = 0
        skipped: List[Dict[str, str]] = []
        with _WRITE_LOCK:
            for row in targets:
                name = row["name"]
                ok = False
                for _attempt in (0, 1):
                    before = list(row.get("tags") or [])
                    after = merge_labels(before, add_list, remove_list)
                    if after == before:
                        unchanged += 1
                        ok = True
                        break
                    if len(after) > MAX_LABELS:
                        skipped.append({"name": name,
                                        "reason": f"at most {MAX_LABELS} labels per component"})
                        ok = True
                        break
                    changed = self.repos.components.update_meta(
                        self.application_id, name,
                        {"tags_json": json.dumps(after, ensure_ascii=False)},
                        actor=actor, expected_ns=int(row["updated_ns"]))
                    if changed:
                        updated.append(name)
                        ok = True
                        break
                    # Lost the optimistic lock: re-read and merge again (the new labels may have
                    # arrived in the meantime, and the merge is additive so nothing is lost).
                    fresh = self.repos.components.get(self.application_id, name)
                    if fresh is None:
                        skipped.append({"name": name, "reason": "component was deleted"})
                        ok = True
                        break
                    row = fresh
                if not ok:
                    skipped.append({"name": name,
                                    "reason": "changed concurrently, refresh and retry"})

        try:
            self.repos.audit.record(
                action="component.tags", actor=actor, request_id=request_id,
                target_type="component", target_id=",".join(updated)[:200],
                client_ip=client_ip or None, application_id=self.application_id,
                details={"components": updated, "add": add_list, "remove": remove_list,
                         "unchanged": unchanged, "missing": missing, "skipped": skipped},
            )
        except Exception as exc:  # auditing is a side channel
            _log.warning("Failed to write audit record: %s", exc)

        return {"updated": len(updated), "unchanged": unchanged, "names": updated,
                "missing": missing, "skipped": skipped,
                "tags": add_list, "removed": remove_list}

    def update_pipelines(
        self,
        name: str,
        pipelines: Any,
        *,
        actor: str = "",
        request_id: str = "",
        client_ip: str = "",
        expected_mtime_ns: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Replace the component's pipelines wholesale (rows only).

        Wholesale replacement (rather than per-item add/remove) because the frontend form is a
        list anyway: full replacement is naturally idempotent and has a clear order.
        """
        row = self._row(name)
        expected = _token(expected_mtime_ns)
        if expected is not None and int(row["updated_ns"]) != expected:
            raise Conflict("The component was changed elsewhere, refresh and retry")

        refs = self.check_pipelines(pipelines)
        for ref in refs:
            self._check_workflow(ref)
        want = _pipes_from_refs(refs)
        before = [dict(p) for p in row.get("pipelines") or []]

        with _WRITE_LOCK:
            changed = self.repos.components.replace_pipelines(
                self.application_id, name, want, actor=actor,
                expected_ns=int(row["updated_ns"]))
            if not changed:
                raise Conflict("The component was changed elsewhere, refresh and retry")

        out = self._pipelines_out(name)
        try:
            self.repos.audit.record(
                action="component.pipelines.update",
                actor=actor,
                request_id=request_id,
                target_type="component",
                target_id=name,
                client_ip=client_ip or None,
                application_id=self.application_id,
                details={"before": before, "after": out["pipelines"]},
            )
        except Exception as exc:  # auditing is a side channel; a failure must not break the flow
            _log.warning("Failed to write audit record: %s", exc)
        return out

    def set_default_pipeline(
        self,
        name: str,
        *,
        pipeline_id: str = "",
        pipeline: str = "",
        env: str = "",
        actor: str = "",
        request_id: str = "",
        client_ip: str = "",
        expected_mtime_ns: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Make one binding the default (only the default flag flips, all other fields are
        preserved).

        Locating rules: the id is the most precise (the binding's identity); with only env /
        pipeline, match by label and workflow name (when both are given, both must match). No
        second write path -- it reuses update_pipelines' validation, revision check and audit,
        so there is one less implementation that could drift.
        """
        if not pipeline_id and not pipeline and not env:
            raise BadRequest("One of id / pipeline / env must be provided")
        row = self._row(name)

        pipes = [dict(p) for p in row.get("pipelines") or []]
        target = -1
        for i, p in enumerate(pipes):
            if pipeline_id and p["id"] != pipeline_id:
                continue
            if env and p["env"] != env:
                continue
            if pipeline and pipeline not in (p["name"], p.get("display"), p["path"]):
                continue
            target = i
            break
        if target < 0:
            which = pipeline_id or pipeline or env
            raise BadRequest(f"Component {name} has no matching workflow binding: {which}")

        # Skip the write when it is already the default: a bumped revision would invalidate the
        # optimistic locks other pages are holding
        if pipes[target]["default"] and sum(1 for p in pipes if p["default"]) == 1:
            return {**self._pipelines_out(name), "changed": False}

        for i, p in enumerate(pipes):
            p["default"] = (i == target)

        out = self.update_pipelines(
            name, pipes, actor=actor, request_id=request_id,
            client_ip=client_ip, expected_mtime_ns=expected_mtime_ns,
        )
        out["changed"] = True
        return out

    def delete(self, name: str, *, force: bool = False, actor: str = "",
               request_id: str = "", client_ip: str = "") -> Dict[str, Any]:
        """Delete a component row.

        Guarded: a component with release history is refused with 409 (the ledger would point at
        a name that no longer resolves) unless `force=true` -- the same shape as deleting an
        application.
        """
        row = self.repos.components.get(self.application_id, name)
        if row is None:
            raise NotFound(f"Component not found: {name}")
        releases = 0
        try:
            releases = self.repos.releases.count_by_component(
                name, application_id=self.application_id)
        except Exception as exc:  # a broken ledger must not block deletion outright
            _log.warning("Failed to count releases of %s: %s", name, exc)
        if releases and not force:
            raise Conflict(
                f"Component {name} has {releases} release(s); deleting it would leave that "
                f"history pointing at a component that no longer exists "
                f"(pass force=true to delete anyway)",
                details={"releases": releases})

        self.repos.components.delete(self.application_id, name)

        try:
            self.repos.audit.record(
                action="component.delete", actor=actor, request_id=request_id,
                target_type="component", target_id=name, client_ip=client_ip or None,
                application_id=self.application_id,
                details={"releases": releases, "forced": bool(force)},
            )
        except Exception as exc:  # auditing is a side channel
            _log.warning("Failed to write audit record: %s", exc)
        return {"name": name, "deleted": True,
                "releases": releases, "forced": bool(force)}

    # ---------------------------------------------------------------- assembly

    def _pipelines_out(self, name: str) -> Dict[str, Any]:
        row = self.repos.components.get(self.application_id, name) or {}
        return {
            "name": name,
            "mtime_ns": str(row.get("updated_ns") or 0),
            "pipelines": [
                {"id": p["id"], "name": p["name"], "path": p["path"], "env": p["env"],
                 "display": p["display"], "params": dict(p["params"]), "default": p["default"]}
                for p in row.get("pipelines") or []
            ],
        }

    def export_yaml(self, name: str) -> str:
        """Render a component as yml text (export only; the text is never read back)."""
        row = self._row(name)
        tpl = self._template_for(row)
        return render_component_yaml(
            name=name, display=row.get("display") or "",
            description=row.get("description") or "", repo=row.get("repo") or "",
            branch=row.get("branch") or "", owner=row.get("owner") or "",
            tags=row.get("tags") or [],
            default_version=row.get("default_version") or "0.1.0",
            build_file=row.get("build_file") or "",
            template=(tpl or {}).get("name") or "",
            custom=row.get("custom") or {},
            pipelines=[dict(p) for p in row.get("pipelines") or []])

    def summary(self, row: Dict[str, Any]) -> Dict[str, Any]:
        """API shape of a component row.

        `mtime_ns` keeps its historical name but is now the row's revision token: nanoseconds
        since the epoch are a 19-digit integer, beyond JavaScript's safe integer range (16
        digits) and would be truncated through JSON, so it is always a string.
        """
        tpl = self._template_for(row)
        custom = dict(row.get("custom") or {})
        return {
            "name": row["name"],
            "display": row.get("display") or "",
            "mtime_ns": str(row.get("updated_ns") or 0),
            "description": row.get("description") or "",
            "repo": row.get("repo") or "",
            "branch": row.get("branch") or "",
            "owner": row.get("owner") or "",
            "tags": list(row.get("tags") or []),
            "default_version": row.get("default_version") or "0.1.0",
            "build_file": row.get("build_file") or "",
            # The template is a reference plus the values; the field *definitions* come from
            # GET /component-templates, so a list of cards does not repeat the schema per row
            "template": ({"id": tpl["id"], "name": tpl["name"],
                          "display": tpl.get("display") or ""} if tpl else None),
            "custom": custom,
            "custom_issues": field_issues(tpl["fields"], custom) if tpl else [],
            "pipelines": [
                {
                    "id": p["id"],
                    "name": p["name"],
                    "path": p["path"],
                    "env": p["env"],
                    "display": p["display"],
                    "params": dict(p["params"] or {}),
                    "default": bool(p["default"]),
                }
                for p in row.get("pipelines") or []
            ],
        }

    @staticmethod
    def _decorate(item: Dict[str, Any], last: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        item["last_release"] = _slim(last)
        item["last_version"] = (last or {}).get("version") or item["default_version"]
        item["next_version"] = versions.next_version(
            (last or {}).get("version"), item["default_version"])
        return item


def _pipes_from_refs(refs: List[PipelineRef]) -> List[Dict[str, Any]]:
    """Canonical binding dicts, whichever entry point produced the refs."""
    return normalize_pipelines(refs)


def _token(expected: Optional[str]) -> Optional[int]:
    """Parse the optimistic-lock token; an empty value means "do not check"."""
    if expected in (None, ""):
        return None
    try:
        return int(expected)
    except (TypeError, ValueError):
        raise BadRequest("expected_mtime_ns must be an integer revision token (as a string)") \
            from None


def _verr(exc: Exception) -> str:
    """Compress pydantic's ValidationError into one readable sentence (the raw repr is too
    long)."""
    fn = getattr(exc, "errors", None)
    try:
        items = fn() if callable(fn) else None
    except Exception:
        items = None
    if not items:
        return str(exc)
    parts = []
    for e in items:
        loc = ".".join(str(x) for x in (e.get("loc") or ()))
        msg = str(e.get("msg") or "")
        parts.append(f"{loc}: {msg}" if loc else msg)
    return "; ".join(parts)


def _slim(last: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not last:
        return None
    return {
        "id": last.get("id"),
        "version": last.get("version"),
        "env": last.get("env"),
        "status": last.get("status"),
        "workflow": last.get("workflow"),
        "run_id": last.get("run_id"),
        "created_at": last.get("created_at"),
        "duration_ms": last.get("duration_ms"),
    }
