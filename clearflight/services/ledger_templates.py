"""Run ledger templates: which fields a run is read by, and where each value comes from.

A ledger is a **projection, never a store**. The template is a schema (ordered sections and
fields, one row per application + workflow); the values are resolved from records the run
already produced -- the run row, its `run_contexts` rows, its `artifacts` rows and its
`step_reports` rows -- on every read. Nothing is written when a ledger is opened:

* a field that was empty stays empty (a re-run of the producing step changes it, because the
  value is re-read, not cached);
* editing a template changes how **every** run of that workflow reads, including finished
  ones -- the template answers "what do we record about a release", not "what was recorded
  that day";
* a permanent record is an export (`export_markdown`), not a second table.

Seven sources, deliberately without an expression language. A field is one value from one
place: `ref` is a key, `stage` / `step` narrow it, `pick` reduces a match set. No `{{ }}`, no
filters, no arithmetic -- a computed value belongs in the pipeline, where the next stage can
also see it.

Two boundaries that keep this from becoming the third reporting mechanism in the product:

* **Step report fields are read-only inputs.** `source='report'` reads what a producer wrote;
  the ledger never grades a run itself, and its own `status` means "resolved / missing /
  truncated", not "good / bad".
* **Artifact bodies are never read.** Only the `artifacts` table (path, size, sha256, name),
  so a ledger cannot become a download channel for something that was not meant to be one.
"""
from __future__ import annotations

import io
import json
import re
from typing import Any, Dict, List, Optional, Tuple

from ..components import NAME_RE
from ..core.db import IntegrityError
from ..core.logging import get_logger
from ..core.security import safe_run_id
from ..repositories import Repositories, get_repositories
from .errors import BadRequest, Conflict, FieldValidation, NotFound
from .workflow_source import app_settings
from .workflows import WorkflowService

_log = get_logger("clearflight.services.ledger_templates")

SOURCES = ("run", "var", "context", "input", "report", "artifact", "literal")
FORMATS = ("text", "number", "status", "time", "duration", "bytes", "link", "code", "json")
#: `artifact` picks a fact about the match set; `report` picks which half of a report field.
ARTIFACT_PICKS = ("path", "size", "sha256", "count", "exists", "all")
REPORT_PICKS = ("value", "status")
FALLBACKS = ("dash", "hide")
#: Run columns a template may echo. A whitelist, not `getattr`: a template is user data, and
#: "print whatever is on the row" would leak columns added later without anyone deciding to.
RUN_FIELDS = ("id", "status", "workflow", "backend", "actor", "created_at", "started_at",
              "finished_at", "duration_ms", "component", "message")

MAX_TEMPLATES = 50
MAX_FIELDS = 40
MAX_SECTIONS = 12
MAX_VALUE_CHARS = 2000
MAX_SCAN_ROWS = 5000
MAX_TITLE = 200
#: An import is a schema, not a data file: 200 KB is one field list read by a person.
MAX_YAML_CHARS = 200_000

KEY_RE = re.compile(r"^[a-z][a-z0-9_]{0,40}$")
#: A ref is a key or a workspace-relative path: no `..`, no control characters (a CJK file
#: name is legal in an artifact path), 300 characters at most.
_SAFE_REF_RE = re.compile(r"^(?!.*\.\.)[^\x00-\x1f]{1,300}$")

_MISSING = object()


class LedgerTemplateService:
    def __init__(self, repos: Optional[Repositories] = None,
                 settings=None, application_id: str = "default"):
        self._repos = repos
        self.application_id = application_id or "default"
        self.settings = settings
        self._workflows: Optional[WorkflowService] = None

    @property
    def repos(self) -> Repositories:
        if self._repos is None:
            self._repos = get_repositories()
        return self._repos

    @property
    def workflows(self) -> WorkflowService:
        if self._workflows is None:
            from ..core.config import get_settings

            settings = self.settings or get_settings()
            self._workflows = WorkflowService(
                app_settings(settings, self.application_id, self.repos))
        return self._workflows

    # ------------------------------------------------------------ reads

    def list(self) -> List[Dict[str, Any]]:
        return [_decorate(row) for row in self.repos.ledger_templates.list(self.application_id)]

    def get(self, template_id: str) -> Optional[Dict[str, Any]]:
        return self.repos.ledger_templates.get(self.application_id, template_id)

    def require(self, template_id: str) -> Dict[str, Any]:
        row = self.get(template_id)
        if row is None:
            raise NotFound(f"Ledger template not found: {template_id}")
        return _decorate(row)

    def for_workflow(self, workflow: str) -> Optional[Dict[str, Any]]:
        workflow = (workflow or "").strip()
        if not workflow:
            return None
        return self.repos.ledger_templates.get_by_workflow(self.application_id, workflow)

    # ------------------------------------------------------------ writes

    def create(self, name: str, workflow: str, *, display: str = "", description: str = "",
               sections: Optional[List[Dict[str, Any]]] = None,
               fields: Optional[List[Dict[str, Any]]] = None, actor: str = "",
               request_id: str = "", client_ip: str = "",
               origin: str = "") -> Dict[str, Any]:
        name = (name or "").strip()
        if not NAME_RE.match(name):
            raise BadRequest(
                "A template name may contain only lowercase letters/digits/._- and must start "
                "with a letter or digit (max 64)")
        workflow = (workflow or "").strip()
        if not workflow:
            raise BadRequest("A ledger template must be bound to a workflow")
        if self.repos.ledger_templates.count(self.application_id) >= MAX_TEMPLATES:
            raise Conflict(f"An application can have at most {MAX_TEMPLATES} ledger templates")
        if self.repos.ledger_templates.get_by_name(self.application_id, name):
            raise Conflict(f"Ledger template {name} already exists")
        if self.repos.ledger_templates.get_by_workflow(self.application_id, workflow):
            raise Conflict(
                f"Workflow {workflow} already has a ledger template; edit that one instead",
                details={"workflow": workflow})

        clean_sections, clean_fields = validate_schema(sections or [], fields or [])
        try:
            row = self.repos.ledger_templates.insert(
                self.application_id,
                {"name": name, "display": (display or "").strip(),
                 "description": (description or "").strip(), "workflow": workflow},
                clean_sections, clean_fields, actor=actor)
        except IntegrityError as exc:      # unique(application_id, name|workflow)
            raise Conflict(f"Ledger template {name} already exists for {workflow}") from exc

        self._audit("ledger_template.create", row["id"], actor, request_id, client_ip,
                    {"name": name, "workflow": workflow,
                     "fields": [f["key"] for f in clean_fields],
                     **_origin(origin)})
        return self.require(row["id"])

    def update(self, template_id: str, *, workflow: Optional[str] = None,
               display: Optional[str] = None, description: Optional[str] = None,
               sections: Optional[List[Dict[str, Any]]] = None,
               fields: Optional[List[Dict[str, Any]]] = None,
               expected_mtime_ns: Optional[str] = None, actor: str = "",
               request_id: str = "", client_ip: str = "",
               origin: str = "") -> Dict[str, Any]:
        row = self.require(template_id)
        expected = _token(expected_mtime_ns)
        if expected is not None and int(row["mtime_ns"]) != expected:
            raise Conflict("The ledger template was changed elsewhere, refresh and retry")

        wanted: Dict[str, Any] = {}
        if workflow is not None:
            workflow = workflow.strip()
            if not workflow:
                raise BadRequest("A ledger template must be bound to a workflow")
            if workflow != row["workflow"]:
                other = self.repos.ledger_templates.get_by_workflow(
                    self.application_id, workflow)
                if other and other["id"] != template_id:
                    raise Conflict(f"Workflow {workflow} already has a ledger template",
                                   details={"workflow": workflow})
                wanted["workflow"] = workflow
        if display is not None:
            wanted["display"] = display.strip()
        if description is not None:
            wanted["description"] = description.strip()

        old_sections, old_fields = row.get("sections") or [], row.get("fields") or []
        new_sections, new_fields = validate_schema(
            old_sections if sections is None else sections,
            old_fields if fields is None else fields)

        unchanged = (new_sections == old_sections and new_fields == old_fields
                     and all(
                         key not in wanted
                         or wanted[key] == (row.get(key) or "")
                         for key in ("workflow", "display", "description")))
        if unchanged:
            # A no-op save must not bump the revision: every other open tab would then look
            # like it held a stale copy.
            return {**row, "changed": False}

        wanted["sections_json"] = json.dumps(new_sections, ensure_ascii=False)
        wanted["fields_json"] = json.dumps(new_fields, ensure_ascii=False)
        changed = self.repos.ledger_templates.update(
            self.application_id, template_id, wanted, actor=actor,
            expected_ns=int(row["mtime_ns"]))
        if not changed:
            raise Conflict("The ledger template was changed elsewhere, refresh and retry")

        removed = [f["key"] for f in old_fields
                   if f.get("key") not in {n["key"] for n in new_fields}]
        self._audit("ledger_template.update", template_id, actor, request_id, client_ip,
                    {"name": row["name"], "workflow": wanted.get("workflow", row["workflow"]),
                     "fields": len(new_fields), "removed": removed,
                     **_origin(origin)})
        return {**self.require(template_id), "changed": True}

    def delete(self, template_id: str, *, actor: str = "", request_id: str = "",
               client_ip: str = "") -> Dict[str, Any]:
        row = self.require(template_id)
        self.repos.ledger_templates.delete(self.application_id, template_id)
        self._audit("ledger_template.delete", template_id, actor, request_id, client_ip,
                    {"name": row["name"], "workflow": row["workflow"]})
        return {"id": template_id, "name": row["name"], "deleted": True}

    # ------------------------------------------------------------ resolve

    def resolve(self, run_id: str) -> Dict[str, Any]:
        """The ledger of one run, resolved from records that already exist."""
        run_id = safe_run_id(run_id)
        run = self.repos.runs.get(run_id)
        if run is None or run.get("application_id") != self.application_id:
            raise NotFound(f"Run not found: {run_id}")

        template = self.for_workflow(run.get("workflow") or "")
        if template is None:
            return {"run_id": run_id, "template": None, "sections": [],
                    "stats": {"total": 0, "missing": 0}, "warnings": []}
        return self._render(template, run, run_id)

    def preview(self, workflow: str, sections: Any, fields: Any,
                run_id: str = "") -> Dict[str, Any]:
        """The ledger an unsaved draft would produce, resolved against a sample run.

        The editor's preview must not reimplement resolution in JavaScript: a second copy would
        disagree with the tab exactly where it matters (`**`, duplicate artifacts after a rerun,
        which write of a context key wins). So the draft is validated here and rendered by the
        same code path.
        """
        clean_sections, clean_fields = validate_schema(sections or [], fields or [])
        template = {"id": "", "name": "", "display": "", "description": "",
                    "workflow": (workflow or "").strip(),
                    "sections": clean_sections, "fields": clean_fields}

        run = None
        if run_id:
            candidate = self.repos.runs.get(safe_run_id(run_id))
            if candidate is not None and candidate.get("application_id") == self.application_id:
                run = candidate
        if run is None and template["workflow"]:
            page = self.repos.runs.page(limit=1, workflow=template["workflow"],
                                        application_id=self.application_id)
            run = page["items"][0] if page["items"] else None

        if run is None:
            return _render_empty(template, "No run of this pipeline yet; the preview has no "
                                           "values")
        return self._render(template, run, run["id"])

    def _render(self, template: Dict[str, Any], run: Dict[str, Any],
                run_id: str) -> Dict[str, Any]:
        source = _SourceData(self.repos, run_id, run)
        warnings: List[str] = []
        sections_out: List[Dict[str, Any]] = []
        total = missing = 0

        declared = {s.get("key"): s for s in (template.get("sections") or [])}
        buckets: Dict[str, List[Dict[str, Any]]] = {key: [] for key in declared}
        buckets[""] = []

        for field in template.get("fields") or []:
            item = _resolve_field(field, run, source)
            total += 1
            if item["status"] in ("missing", "error"):
                missing += 1
            if item["status"] == "missing" and item.get("note"):
                # One line per missing *source*, not per field. A template may read the same place
                # twice on purpose (a value and its light, a size and its path), and a reader
                # counting warnings should be counting causes, not fields.
                if item["note"] not in warnings:
                    warnings.append(item["note"])
            item.pop("note", None)
            buckets.setdefault(item.get("section") or "", []).append(item)

        for section in template.get("sections") or []:
            key = section.get("key") or ""
            sections_out.append({
                "key": key,
                "label": section.get("label") or key,
                "description": section.get("description") or "",
                "columns": int(section.get("columns") or 2),
                "fields": buckets.get(key, []),
            })
        if buckets.get(""):
            sections_out.append({"key": "", "label": "", "description": "", "columns": 2,
                                 "fields": buckets[""]})

        if source.truncated:
            warnings.append(
                f"Only the first {MAX_SCAN_ROWS} context and artifact rows were scanned")
        return {
            "run_id": run_id,
            "template": {k: template.get(k) for k in
                         ("id", "name", "display", "description", "workflow")},
            "sections": sections_out,
            "stats": {"total": total, "missing": missing},
            "warnings": warnings,
        }

    # ------------------------------------------------------------ suggest

    def suggest(self, workflow: str) -> Dict[str, Any]:
        """Keys an editor can offer for one workflow: from its yml and its latest run."""
        workflow = (workflow or "").strip()
        out: Dict[str, Any] = {"workflow": workflow, "vars": [], "run_fields": list(RUN_FIELDS),
                               "context": [], "artifacts": [], "stages": [],
                               "sample_run_id": ""}
        if not workflow:
            return out
        try:
            wf = self.workflows.load(workflow)
            out["vars"] = sorted(str(k) for k in (wf.vars or {}).keys())
            out["stages"] = [{"name": stage.name,
                              "steps": [step.name for step in (stage.steps or [])]}
                             for stage in (wf.stages or [])]
        except Exception:      # a workflow may have been renamed or removed
            out["vars"] = []

        page = self.repos.runs.page(limit=1, workflow=workflow,
                                    application_id=self.application_id)
        if not page["items"]:
            return out
        run = page["items"][0]
        out["sample_run_id"] = run["id"]

        seen: set = set()
        # Inputs are included too: a ledger field may read a form value, and the editor should
        # be able to offer those keys instead of asking the administrator to type them.
        for row in self.repos.contexts.list_by_run(run["id"], limit=MAX_SCAN_ROWS):
            key = str(row.get("key") or "")
            slot = (row.get("scope"), row.get("stage") or "", row.get("step") or "", key)
            if not key or slot in seen:
                continue
            seen.add(slot)
            value = row.get("value")
            out["context"].append({
                "key": key,
                "scope": row.get("scope") or "",
                "stage": row.get("stage") or "",
                "step": row.get("step") or "",
                "sample": _preview(value),
            })
            if len(out["context"]) >= 80:
                break
        out["context"].sort(key=lambda c: (c["scope"], c["stage"], c["step"], c["key"]))

        for art in self.repos.artifacts.list_by_run(run["id"], limit=80):
            out["artifacts"].append({
                "path": art.get("rel_path") or "",
                "size": int(art.get("size") or 0),
                "stage": art.get("stage_name") or "",
            })
        return out

    # ------------------------------------------------------------ export

    def export_markdown(self, resolved: Dict[str, Any]) -> str:
        """The audit-trail form: one table per section, plus where each value came from."""
        template = resolved.get("template") or {}
        lines = [f"# {template.get('display') or template.get('name') or 'Run ledger'}", ""]
        lines.append(f"- Run: `{resolved.get('run_id')}`")
        if template.get("workflow"):
            lines.append(f"- Workflow: `{template['workflow']}`")
        lines += ["", f"_{resolved.get('stats', {}).get('missing', 0)} field(s) without a value_",
                  ""]
        for section in resolved.get("sections") or []:
            if section.get("label"):
                lines += [f"## {section['label']}", ""]
            lines += ["| Field | Value | Source |", "|---|---|---|"]
            for field in section.get("fields") or []:
                lines.append("| {} | {} | {} |".format(
                    _cell(field.get("label") or field.get("key")),
                    _cell(_export_value(field)),
                    _cell(_source_label(field))))
            lines.append("")
        for warning in resolved.get("warnings") or []:
            lines.append(f"> {warning}")
        return "\n".join(lines).rstrip() + "\n"

    def export_yaml(self, template_id: str) -> str:
        """The template itself as YAML -- the round-trip half of `import_yaml`."""
        return render_yaml(self.require(template_id))

    def import_yaml(self, text: str, *, template_id: str = "",
                    expected_mtime_ns: Optional[str] = None, actor: str = "",
                    request_id: str = "", client_ip: str = "") -> Dict[str, Any]:
        """Create a template from YAML, or replace the schema of the one given by id.

        Importing is a *transport* for the schema, not a second source of truth: the text is
        parsed, checked by `validate_schema` and written through `create` / `update`, so it
        obeys every rule the editor does (and lands in the same audit trail, tagged `yaml`).
        """
        parsed = parse_yaml(text)
        if template_id:
            row = self.update(
                template_id, workflow=parsed["workflow"], display=parsed["display"],
                description=parsed["description"], sections=parsed["sections"],
                fields=parsed["fields"], expected_mtime_ns=expected_mtime_ns,
                actor=actor, request_id=request_id, client_ip=client_ip, origin="yaml")
            return {"template": row, "created": False}

        other = self.repos.ledger_templates.get_by_workflow(
            self.application_id, parsed["workflow"])
        if other is not None:
            # The caller can act on this instead of guessing: the details name the template that
            # already owns the pipeline, so "replace it" needs no second lookup.
            raise Conflict(
                f"Workflow {parsed['workflow']} already has a ledger template "
                f"({other['name']}); replace that one instead",
                details={"workflow": parsed["workflow"], "template_id": other["id"],
                         "template_name": other["name"],
                         "template_display": other.get("display") or ""})
        row = self.create(
            parsed["name"], parsed["workflow"], display=parsed["display"],
            description=parsed["description"], sections=parsed["sections"],
            fields=parsed["fields"], actor=actor, request_id=request_id,
            client_ip=client_ip, origin="yaml")
        return {"template": row, "created": True}

    # ------------------------------------------------------------ helpers

    def _audit(self, action: str, target_id: str, actor: str, request_id: str,
               client_ip: str, details: Dict[str, Any]) -> None:
        try:
            self.repos.audit.record(
                action=action, actor=actor, request_id=request_id,
                target_type="ledger_template", target_id=target_id,
                client_ip=client_ip or None, application_id=self.application_id,
                details=details)
        except Exception as exc:      # auditing is a side channel
            _log.warning("Failed to write audit record: %s", exc)


# ---------------------------------------------------------------- YAML

_YAML_HEADER = """\
# ClearFlight release evidence template.
#
# One template per pipeline: `workflow` names the pipeline whose runs this sheet describes.
# Import this file on the Release evidence page to create the same sheet in another application.
# Fields render in the order written here; a `section` groups them into a card.
"""
_DOC_KEYS = ("name", "display", "description", "workflow", "sections", "fields")
_DOC_TEXT_KEYS = ("name", "display", "description", "workflow")
_SECTION_TEXT_KEYS = ("key", "label", "description")
_FIELD_TEXT_KEYS = ("key", "label", "source", "ref", "stage", "step", "pick", "format",
                    "fallback", "section", "width", "help")


def _section_doc(section: Dict[str, Any]) -> Dict[str, Any]:
    """One section as written: the defaults (`columns: 2`, no description) stay out."""
    item: Dict[str, Any] = {"key": section.get("key") or "",
                            "label": section.get("label") or ""}
    if (section.get("description") or "").strip():
        item["description"] = section["description"].strip()
    if int(section.get("columns") or 2) != 2:
        item["columns"] = 1
    return item


def _field_doc(field: Dict[str, Any]) -> Dict[str, Any]:
    """One field in reading order, with every default left implicit."""
    item: Dict[str, Any] = {"key": field.get("key") or "", "label": field.get("label") or "",
                            "source": field.get("source") or ""}
    if (field.get("ref") or "").strip():
        item["ref"] = field["ref"]
    for key in ("stage", "step", "pick"):
        if (field.get(key) or "").strip():
            item[key] = field[key]
    if (field.get("format") or "text") != "text":
        item["format"] = field["format"]
    if (field.get("fallback") or "dash") != "dash":
        item["fallback"] = field["fallback"]
    if (field.get("section") or "").strip():
        item["section"] = field["section"]
    if (field.get("width") or "half") == "full":
        item["width"] = "full"
    if field.get("emphasis"):
        item["emphasis"] = True
    if (field.get("help") or "").strip():
        item["help"] = field["help"]
    return item


def render_yaml(template: Dict[str, Any]) -> str:
    """Render a template as YAML text.

    Defaults are omitted (`format: text`, `width: half`, `fallback: dash`, `columns: 2`, an
    empty `pick` / `section` / `help`), so the text reads like something a person wrote and
    still round-trips: `parse_yaml` fills the same defaults back in.
    """
    data: Dict[str, Any] = {"name": template.get("name") or ""}
    for key in ("display", "description"):
        value = (template.get(key) or "").strip()
        if value:
            data[key] = value
    data["workflow"] = template.get("workflow") or ""
    data["sections"] = [_section_doc(s) for s in template.get("sections") or []]
    data["fields"] = [_field_doc(f) for f in template.get("fields") or []]

    # ruamel rather than PyYAML: block sequences have to be indented under their key, or the
    # file reads nothing like the rest of the product's yml (see components.render_component_yaml).
    from ruamel.yaml import YAML
    from ruamel.yaml.comments import CommentedMap, CommentedSeq

    def conv(value: Any) -> Any:
        if isinstance(value, dict):
            mapping = CommentedMap()
            for key, val in value.items():
                mapping[key] = conv(val)
            return mapping
        if isinstance(value, (list, tuple)):
            seq = CommentedSeq()
            for item in value:
                seq.append(conv(item))
            return seq
        return value

    ry = YAML()
    ry.indent(mapping=2, sequence=4, offset=2)
    ry.allow_unicode = True
    buf = io.StringIO()
    ry.dump(conv(data), buf)
    return _YAML_HEADER + buf.getvalue()


def parse_yaml(text: str) -> Dict[str, Any]:
    """Read a template YAML document into the payload `create` / `update` take.

    Structural rules stay in `validate_schema`; this function only turns text into a mapping and
    rejects what YAML would silently coerce. `ref: true` is the reason the second part exists --
    an unquoted boolean (or number) would become a ref that matches nothing.
    """
    raw = _load_document(text)
    _text_fields(raw, _DOC_TEXT_KEYS, [])

    name = str(raw.get("name") or "").strip()
    if not NAME_RE.match(name):
        _yaml_fail("A template name may contain only lowercase letters/digits/._- and must "
                   "start with a letter or digit (max 64)", ["name"])
    workflow = str(raw.get("workflow") or "").strip()
    if not workflow:
        _yaml_fail("A template YAML must name the pipeline it is for (workflow)", ["workflow"])
    if len(workflow) > 128:
        _yaml_fail("workflow may be at most 128 characters", ["workflow"])

    sections = _require_list(raw.get("sections"), "sections")
    fields = _require_list(raw.get("fields"), "fields")
    for index, section in enumerate(sections):
        if isinstance(section, dict):
            _text_fields(section, _SECTION_TEXT_KEYS, ["sections", index])
    for index, field in enumerate(fields):
        if isinstance(field, dict):
            _text_fields(field, _FIELD_TEXT_KEYS, ["fields", index])

    clean_sections, clean_fields = validate_schema(sections, fields)
    return {"name": name, "workflow": workflow,
            "display": str(raw.get("display") or "").strip(),
            "description": str(raw.get("description") or "").strip(),
            "sections": clean_sections, "fields": clean_fields}


def _load_document(text: str) -> Dict[str, Any]:
    """The YAML text as a mapping, or a 422 that says which line is wrong."""
    if not isinstance(text, str) or not text.strip():
        _yaml_fail("The YAML text is empty")
    if len(text) > MAX_YAML_CHARS:
        _yaml_fail(f"A template YAML may be at most {MAX_YAML_CHARS} characters")

    from ruamel.yaml import YAML
    from ruamel.yaml.error import YAMLError

    ry = YAML(typ="safe")
    ry.allow_duplicate_keys = False
    try:
        raw = ry.load(text)
    except RecursionError:
        # Nesting deeper than the composer's stack. A template is two levels (sections, and
        # fields beside them); anything else is a document shaped to break the parser, and
        # letting it escape would answer 500 to a 200 KB string.
        _yaml_fail("The YAML is nested too deeply; a template is at most sections and fields")
    except YAMLError as exc:      # scanner / parser / composer / constructor errors
        _yaml_fail(f"Not valid YAML: {_yaml_problem(exc)}")
    if raw is None:
        _yaml_fail("The YAML text is empty")
    if not isinstance(raw, dict):
        _yaml_fail("A template YAML is a mapping with name, workflow, sections and fields")

    unknown = []
    for key in raw:
        if key is None:
            _yaml_fail("A key in the YAML is empty; a template YAML has %s"
                       % ", ".join(_DOC_KEYS))
        if str(key) not in _DOC_KEYS:
            unknown.append(str(key))
    if unknown:
        _yaml_fail("Unknown key(s): %s. A template YAML has %s"
                   % (", ".join(sorted(unknown)), ", ".join(_DOC_KEYS)))
    return raw


def _text_fields(raw: Dict[str, Any], keys: Tuple[str, ...], where: List[Any]) -> None:
    for key in keys:
        value = raw.get(key)
        if value is None or isinstance(value, str):
            continue
        _fail(["body"] + where + [key],
              "Must be text; put it in quotes so YAML does not read it as a number or a boolean")


def _yaml_problem(exc: Exception) -> str:
    problem = getattr(exc, "problem", None) or str(exc)
    mark = getattr(exc, "problem_mark", None)
    if mark is not None:
        return f"{problem} (line {mark.line + 1}, column {mark.column + 1})"
    return problem


def _yaml_fail(msg: str, where: Optional[List[Any]] = None) -> None:
    _fail(["body"] + (where or []), msg)


def _origin(origin: str) -> Dict[str, Any]:
    """Audit detail for a write that did not come from the form."""
    return {"source": origin} if origin else {}


# ---------------------------------------------------------------- schema validation


def validate_schema(sections: Any, fields: Any) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Normalise and check a whole template. Raises FieldValidation (422)."""
    sections = _require_list(sections, "sections")
    fields = _require_list(fields, "fields")
    if len(sections) > MAX_SECTIONS:
        raise FieldValidation([{"loc": ["body", "sections"],
                                "msg": f"At most {MAX_SECTIONS} sections", "type": "too_many"}])
    if len(fields) > MAX_FIELDS:
        raise FieldValidation([{"loc": ["body", "fields"],
                                "msg": f"At most {MAX_FIELDS} fields", "type": "too_many"}])

    clean_sections: List[Dict[str, Any]] = []
    keys = set()
    for index, raw in enumerate(sections):
        if not isinstance(raw, dict):
            _fail(["body", "sections", index], "Each section must be an object")
        key = str(raw.get("key") or "").strip()
        if not KEY_RE.match(key):
            _fail(["body", "sections", index, "key"],
                  "A section key must start with a lowercase letter and contain only "
                  "lowercase letters, digits or _ (max 41)")
        if key in keys:
            _fail(["body", "sections", index, "key"], f"Duplicate section key: {key}")
        keys.add(key)
        label = str(raw.get("label") or "").strip()
        if not label:
            _fail(["body", "sections", index, "label"], "A section needs a label")
        if len(label) > 60:
            _fail(["body", "sections", index, "label"], "A section label may be at most 60 chars")
        description = str(raw.get("description") or "").strip()
        if len(description) > 200:
            _fail(["body", "sections", index, "description"],
                  "A section description may be at most 200 chars")
        columns = raw.get("columns", 2)
        if columns not in (1, 2):
            _fail(["body", "sections", index, "columns"], "columns must be 1 or 2")
        clean_sections.append({"key": key, "label": label,
                               "description": description, "columns": int(columns)})

    clean_fields: List[Dict[str, Any]] = []
    seen: set = set()
    for index, raw in enumerate(fields):
        field = _normalise_field(raw, index, keys)
        if field["key"] in seen:
            _fail(["body", "fields", index, "key"], f"Duplicate field key: {field['key']}")
        seen.add(field["key"])
        clean_fields.append(field)
    return clean_sections, clean_fields


def _normalise_field(raw: Any, index: int, section_keys: set) -> Dict[str, Any]:
    if not isinstance(raw, dict):
        _fail(["body", "fields", index], "Each field must be an object")

    def err(msg: str, key: str = "") -> None:
        _fail(["body", "fields", index] + ([key] if key else []), msg)

    key = str(raw.get("key") or "").strip()
    if not KEY_RE.match(key):
        err("A field key must start with a lowercase letter and contain only lowercase "
            "letters, digits or _ (max 41)", "key")
    label = str(raw.get("label") or "").strip()
    if not label:
        err("A field needs a label", "label")
    if len(label) > 60:
        err("A label may be at most 60 characters", "label")

    source = str(raw.get("source") or "").strip()
    if source not in SOURCES:
        err(f"Unknown source: {source}", "source")

    ref = str(raw.get("ref") or "").strip()
    if source != "literal":
        if not ref:
            err("A field needs a ref", "ref")
        if not _SAFE_REF_RE.match(ref):
            err("A ref may not contain '..' and must be printable ASCII (max 300)", "ref")

    stage = str(raw.get("stage") or "").strip()
    step = str(raw.get("step") or "").strip()
    if len(stage) > 64 or len(step) > 64:
        err("stage / step may be at most 64 characters", "stage")
    if step and not stage:
        err("A step needs its stage", "step")
    if stage and source not in ("context", "input", "report", "artifact"):
        err(f"source '{source}' does not use stage", "stage")
    if step and source not in ("context", "input"):
        err(f"source '{source}' does not use step", "step")
    if source == "input" and not (stage and step):
        err("An input field needs both stage and step", "stage")

    pick = str(raw.get("pick") or "").strip()
    if source == "artifact":
        pick = pick or "path"
        if pick not in ARTIFACT_PICKS:
            err(f"Unknown artifact pick: {pick}", "pick")
    elif source == "report":
        pick = pick or "value"
        if pick not in REPORT_PICKS:
            err(f"Unknown report pick: {pick}", "pick")
    else:
        if pick:
            err(f"source '{source}' does not use pick", "pick")
        pick = ""

    fmt = str(raw.get("format") or "text").strip()
    if fmt not in FORMATS:
        err(f"Unknown format: {fmt}", "format")

    fallback = str(raw.get("fallback") or "dash").strip()
    if fallback not in FALLBACKS and len(fallback) > 40:
        err("fallback must be 'dash', 'hide' or at most 40 characters", "fallback")

    section = str(raw.get("section") or "").strip()
    if section and section not in section_keys:
        err(f"Unknown section: {section}", "section")

    width = str(raw.get("width") or "half").strip()
    if width not in ("full", "half"):
        err("width must be full or half", "width")

    help_text = str(raw.get("help") or "").strip()
    if len(help_text) > MAX_TITLE:
        err(f"help may be at most {MAX_TITLE} characters", "help")

    if source == "run":
        if not (ref in RUN_FIELDS or ref.startswith("params.")):
            err(f"Unknown run field: {ref} (allowed: {', '.join(RUN_FIELDS)}, params.<key>)",
                "ref")
        if ref.startswith("params.") and len(ref) <= len("params."):
            err("params. needs a key name after the dot", "ref")

    return {
        "key": key, "label": label, "source": source, "ref": ref,
        "stage": stage, "step": step, "pick": pick, "format": fmt,
        "fallback": fallback, "section": section, "width": width,
        "emphasis": bool(raw.get("emphasis")), "help": help_text,
    }


def _require_list(raw: Any, name: str) -> List[Any]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        _fail(["body", name], f"{name} must be a list")
    return raw


def _fail(loc: List[Any], msg: str) -> None:
    raise FieldValidation([{"loc": loc, "msg": msg, "type": "value_error"}])


def _decorate(row: Dict[str, Any]) -> Dict[str, Any]:
    """Counts for the list pane and the editor header; they are computed, never stored."""
    row = dict(row)
    row["section_count"] = len(row.get("sections") or [])
    row["field_count"] = len(row.get("fields") or [])
    return row


def _token(raw: Optional[str]) -> Optional[int]:
    if raw in (None, ""):
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------- resolution


class _SourceData:
    """The run's variable / context / artifact / report rows, indexed once per ledger read.

    One query per table regardless of field count: a 40-field ledger on a run with 300 context
    rows and 200 artifacts costs four queries, not 240.
    """

    def __init__(self, repos: Repositories, run_id: str, run: Dict[str, Any]):
        self.run = run
        self.truncated = False
        self.vars: Dict[str, Any] = {}
        self.steps: Dict[Tuple[str, str, str], Any] = {}
        self.steps_any: Dict[str, Tuple[int, Any]] = {}
        self.inputs: Dict[Tuple[str, str, str], Any] = {}

        rows = repos.contexts.list_by_run(run_id, limit=MAX_SCAN_ROWS + 1)
        if len(rows) > MAX_SCAN_ROWS:
            self.truncated = True
            rows = rows[:MAX_SCAN_ROWS]
        for row in rows:
            scope = row.get("scope") or ""
            key = str(row.get("key") or "")
            if not key:
                continue
            stage, step = row.get("stage") or "", row.get("step") or ""
            seq = int(row.get("seq") or 0)
            value = row.get("value")
            if scope == "var":
                # Highest seq wins, matching `{{ key }}` inside a pipeline.
                if key not in self.vars or seq >= self.vars[key][0]:
                    self.vars[key] = (seq, value)
            elif scope == "step":
                slot = (stage, step, key)
                if slot not in self.steps or seq >= self.steps[slot][0]:
                    self.steps[slot] = (seq, value)
                if key not in self.steps_any or seq >= self.steps_any[key][0]:
                    self.steps_any[key] = (seq, value, stage, step)
            elif scope == "input":
                slot = (stage, step, key)
                if slot not in self.inputs or seq >= self.inputs[slot][0]:
                    self.inputs[slot] = (seq, value)

        self.stages: Dict[str, str] = {}
        self.stage_order: List[str] = []
        for stage in repos.stages.list_by_run(run_id):
            self.stages[stage["id"]] = stage.get("name") or ""
            self.stage_order.append(stage.get("name") or "")

        self.artifacts = repos.artifacts.list_by_run(run_id, limit=MAX_SCAN_ROWS + 1)
        if len(self.artifacts) > MAX_SCAN_ROWS:
            self.truncated = True
            self.artifacts = self.artifacts[:MAX_SCAN_ROWS]

        self.reports = repos.step_reports.list_by_run(run_id)

    def var(self, key: str) -> Any:
        hit = self.vars.get(key)
        return hit[1] if hit else _MISSING

    def context(self, key: str, stage: str = "", step: str = "") -> Tuple[Any, str]:
        """Value plus a human-readable location ("build/bump" or "")."""
        if stage and step:
            hit = self.steps.get((stage, step, key))
            if hit is None:
                return _MISSING, ""
            return hit[1], f"{stage}/{step}"
        if stage:
            best: Optional[Tuple[int, Any]] = None
            for (st, _sp, k), (seq, value) in self.steps.items():
                if st == stage and k == key and (best is None or seq >= best[0]):
                    best = (seq, value)
            if best is None:
                return _MISSING, ""
            return best[1], stage
        hit = self.steps_any.get(key)
        if hit is None:
            return _MISSING, ""
        return hit[1], f"{hit[2]}/{hit[3]}"

    def input(self, key: str, stage: str, step: str) -> Any:
        hit = self.inputs.get((stage, step, key))
        return hit[1] if hit else _MISSING

    def artifact_matches(self, pattern: str, stage: str = "") -> List[Dict[str, Any]]:
        """Artifacts whose stored path matches `pattern`.

        `artifacts.rel_path` carries a collection prefix (`<stage>/…` for a stage-level
        declaration, a step id for a step-level one), while a person writing a ledger thinks in
        workspace paths (`dist/*.tar.gz`). So both the stored path and the path with its first
        segment removed are tried: the pattern works with or without the prefix, and nobody has
        to know which stage collected the file to point at it.
        """
        matcher = _glob_regex(pattern)
        out = []
        for art in self.artifacts:
            if stage and (art.get("stage_name") or "") != stage:
                continue
            rel = art.get("rel_path") or ""
            head, sep, rest = rel.partition("/")
            if matcher.match(rel) or (sep and rest and matcher.match(rest)):
                out.append(art)
        return out

    def report_field(self, key: str, stage: str = "", step: str = "") -> Any:
        """A field a step wrote into `clearflight.report.json`; the latest stage-level row wins."""
        by_name = {v: k for k, v in self.stages.items()}
        stage_ids = [by_name[stage]] if stage else list(self.stages.keys())
        found = _MISSING
        for stage_id in stage_ids:
            report = self.reports.get(stage_id)
            if not report:
                continue
            for field in report.get("fields") or []:
                if str(field.get("key") or "") != key:
                    continue
                # A stage-level statement (step_id='') is ordered last by the repository, so
                # the later row is the more authoritative one.
                found = field
        return found


def _render_empty(template: Dict[str, Any], warning: str) -> Dict[str, Any]:
    """A draft with no sample run: the layout renders, every value is `missing`."""
    by_section: Dict[str, List[Dict[str, Any]]] = {}
    for field in template.get("fields") or []:
        item = dict(field)
        item.update({"value": None, "display": "", "status": "missing", "origin": ""})
        by_section.setdefault(field.get("section") or "", []).append(item)

    sections = []
    for section in template.get("sections") or []:
        key = section.get("key") or ""
        sections.append({"key": key, "label": section.get("label") or key,
                         "description": section.get("description") or "",
                         "columns": int(section.get("columns") or 2),
                         "fields": by_section.pop(key, [])})
    if by_section.get(""):
        sections.append({"key": "", "label": "", "description": "", "columns": 2,
                         "fields": by_section[""]})
    total = len(template.get("fields") or [])
    return {"run_id": "",
            "template": {k: template.get(k) for k in ("id", "name", "display", "workflow")},
            "sections": sections,
            "stats": {"total": total, "missing": total},
            "warnings": [warning]}


def _resolve_field(field: Dict[str, Any], run: Dict[str, Any],
                   source: _SourceData) -> Dict[str, Any]:
    item = dict(field)
    item.update({"value": None, "display": "", "status": "missing", "origin": ""})
    ref = field["ref"]
    source_name = field["source"]

    try:
        if source_name == "literal":
            item["value"] = ref
            item["status"] = "ok"
        elif source_name == "run":
            if ref.startswith("params."):
                value = (run.get("params") or {}).get(ref[len("params."):], _MISSING)
                item["origin"] = ref
            else:
                value = run.get(ref, _MISSING)
                item["origin"] = f"run.{ref}"
            if value is not _MISSING:
                item["value"] = value
                item["status"] = "ok"
        elif source_name == "var":
            value = source.var(ref)
            if value is not _MISSING:
                item["value"] = value
                item["status"] = "ok"
                item["origin"] = "var"
        elif source_name == "context":
            value, where = source.context(ref, field.get("stage") or "", field.get("step") or "")
            if value is not _MISSING:
                item["value"] = value
                item["status"] = "ok"
                item["origin"] = where
                item["stage"] = field.get("stage") or (where.split("/")[0] if "/" in where else "")
                if "/" in where:
                    item["step"] = where.split("/", 1)[1]
        elif source_name == "input":
            value = source.input(ref, field["stage"], field["step"])
            if value is not _MISSING:
                item["value"] = value
                item["status"] = "ok"
                item["origin"] = f"{field['stage']}/{field['step']}"
        elif source_name == "report":
            hit = source.report_field(ref, field.get("stage") or "", field.get("step") or "")
            if hit is not _MISSING:
                raw = hit.get(field.get("pick") or "value")
                if raw not in (None, ""):
                    item["value"] = raw
                    item["status"] = "ok"
                    item["origin"] = f"{field.get('stage') or 'report'}"
                    if field.get("pick") == "status":
                        item["format"] = "status"
        elif source_name == "artifact":
            item.update(_resolve_artifact(field, source))
    except Exception as exc:      # one broken field must not blank the page
        _log.warning("Ledger field %s failed to resolve: %s", field.get("key"), exc)
        item["status"] = "error"
        item["display"] = str(exc)[:200]

    if item["status"] == "ok":
        item["display"] = _display(item["value"], item["format"], item.get("pick") or "")
        if len(item["display"]) > MAX_VALUE_CHARS:
            item["display"] = item["display"][:MAX_VALUE_CHARS] + "…"
            item["value"] = item["display"]
            item["status"] = "truncated"
        if item["display"] == "":
            item["status"] = "missing"
    if item["status"] == "missing" and not item.get("note"):
        item["note"] = (f"{field['source']} {ref} has no value in this run"
                        if field["source"] != "artifact"
                        else f"artifact {ref} matched nothing")
    return item


def _resolve_artifact(field: Dict[str, Any], source: _SourceData) -> Dict[str, Any]:
    matches = source.artifact_matches(field["ref"], field.get("stage") or "")
    pick = field.get("pick") or "path"
    if not matches:
        return {"value": None, "status": "missing",
                "note": f"artifact {field['ref']} matched nothing"}

    last = matches[-1]
    if pick == "count":
        return {"value": len(matches), "status": "ok", "origin": "artifacts"}
    if pick == "exists":
        return {"value": True, "status": "ok", "origin": "artifacts"}
    if pick == "all":
        return {"value": [{"name": a.get("name") or "", "path": a.get("rel_path") or "",
                           "size": int(a.get("size") or 0)} for a in matches],
                "status": "ok", "origin": "artifacts"}
    if pick == "size":
        return {"value": int(last.get("size") or 0), "status": "ok",
                "origin": last.get("rel_path") or ""}
    if pick == "sha256":
        digest = last.get("sha256")
        if not digest:
            return {"value": None, "status": "missing",
                    "note": f"artifact {last.get('rel_path')} has no sha256 recorded"}
        return {"value": digest, "status": "ok", "origin": last.get("rel_path") or ""}
    return {"value": last.get("rel_path") or last.get("name") or "", "status": "ok",
            "origin": last.get("rel_path") or ""}


def _display(value: Any, fmt: str, pick: str) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, list):
        if pick == "all":
            total = sum(int(v.get("size") or 0) for v in value if isinstance(v, dict))
            return f"{len(value)} files · {_bytes(total)}"
        return f"{len(value)} items"
    if isinstance(value, dict):
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    text = str(value)
    if fmt == "json":
        try:
            return json.dumps(json.loads(text), ensure_ascii=False, separators=(",", ":"))
        except (TypeError, ValueError):
            return text
    return text


def _bytes(size: int) -> str:
    step = 1024.0
    value = float(max(0, size))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < step or unit == "TB":
            return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= step
    return f"{size} B"


def _preview(value: Any) -> str:
    text = _display(value, "text", "")
    return text if len(text) <= 80 else text[:79] + "…"


def _glob_regex(pattern: str):
    """`*` / `?` / `**` over an artifact's rel_path, with `/` as the separator.

    `fnmatch` is not used: its `*` crosses `/`, so `dist/*.tar.gz` would also match
    `dist/nested/app.tar.gz` while the yml's `artifacts:` glob does not. `**/` matches zero
    or more directories, which is what the workflow documentation promises.
    """
    out: List[str] = []
    i = 0
    while i < len(pattern):
        char = pattern[i:]
        if char.startswith("**/"):
            out.append("(?:.*/)?")
            i += 3
        elif char.startswith("**"):
            out.append(".*")
            i += 2
        elif pattern[i] == "*":
            out.append("[^/]*")
            i += 1
        elif pattern[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(pattern[i]))
            i += 1
    return re.compile("^" + "".join(out) + "$")


def _cell(text: Any) -> str:
    return " ".join(str(text if text is not None else "").split()).replace("|", "\\|")


def _export_value(field: Dict[str, Any]) -> str:
    if field.get("status") in ("missing", "error"):
        fallback = field.get("fallback") or "dash"
        if fallback == "hide":
            return "—"
        return "—" if fallback == "dash" else fallback
    value = field.get("display")
    if field.get("status") == "truncated":
        return f"{value} (truncated)"
    return value or ""


def _source_label(field: Dict[str, Any]) -> str:
    parts = [field.get("source") or ""]
    origin = field.get("origin") or ""
    # A `run` field resolves from `run.<key>`, so keeping the origin would print "run · run.status":
    # the key is the half that carries information.
    if origin == f"{field.get('source')}.{field.get('ref')}":
        origin = field.get("ref") or ""
    if origin and origin not in parts:
        parts.append(origin)
    elif not origin and field.get("ref"):
        parts.append(field["ref"])
    if field.get("pick") and field["source"] in ("artifact", "report"):
        parts.append(field["pick"])
    return " · ".join(p for p in parts if p)
