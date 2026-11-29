"""Component templates: an application's own field schema for its components.

A component has seven fixed attributes. What else a team records -- `runtime`, `replicas`,
`data_classification` -- belongs to the team, not to the product, so each application can
define a template: an ordered list of typed fields. A component points at one template
(`components.template_id`) and stores its values in `components.custom_json`.

Three rules keep this from turning into a second source of truth:

* **A template never changes what a release runs.** Bindings stay in `component_pipelines`
  and release policy stays in `control`; a template only describes metadata. `required` is
  enforced when a component is saved, never when it is released -- blocking a release
  retroactively because somebody added a field yesterday would be a bug, not governance.
* **Field keys are stable.** Renaming a key is "remove one field and add another": the value
  cannot be carried across, so the UI does not offer it.
* **Values survive schema edits.** A removed field keeps its value in `custom_json` (hidden,
  restorable by adding the key back); a retyped field loses it, because "3" cannot be read as
  a boolean. Both are only allowed with `force=true`, and the answer names the components
  that would be affected.

Templates are edited in place rather than versioned: versioning would mean the component form
and the template form render from different schemas, plus an "upgrade this component" step
for a purely descriptive field. `check()` gives the safety instead -- it computes the impact
of a proposed schema without writing anything.
"""
from __future__ import annotations

import io
import json
import re
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

from ..components import NAME_RE
from ..core.db import IntegrityError
from ..core.logging import get_logger
from ..repositories import Repositories, get_repositories
from .errors import BadRequest, Conflict, FieldValidation, NotFound

_log = get_logger("clearflight.component_templates")

FIELD_TYPES = ("text", "textarea", "number", "select", "radio", "multiselect",
               "checkbox", "date", "url", "tags", "json")

MAX_TEMPLATES = 50
MAX_FIELDS = 40
MAX_OPTIONS = 100
MAX_VALUE_BYTES = 8 * 1024
MAX_CUSTOM_BYTES = 64 * 1024
MAX_YAML_CHARS = 200_000

KEY_RE = re.compile(r"^[a-z][a-z0-9_]{0,40}$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_URL_SCHEMES = ("http", "https")

_OPTION_TYPES = ("select", "radio", "multiselect")
_MISSING = object()


class ComponentTemplateService:
    def __init__(self, repos: Optional[Repositories] = None, application_id: str = "default"):
        self._repos = repos
        self.application_id = application_id or "default"

    @property
    def repos(self) -> Repositories:
        if self._repos is None:
            self._repos = get_repositories()
        return self._repos

    # ------------------------------------------------------------ reads

    def list(self) -> List[Dict[str, Any]]:
        rows = self.repos.component_templates.list(self.application_id)
        usage = self.repos.component_templates.usage_counts(self.application_id)
        for row in rows:
            row["usage"] = usage.get(row["id"], 0)
        return rows

    def get(self, template_id: str) -> Optional[Dict[str, Any]]:
        return self.repos.component_templates.get(self.application_id, template_id)

    def require(self, template_id: str) -> Dict[str, Any]:
        row = self.get(template_id)
        if row is None:
            raise NotFound(f"Component template not found: {template_id}")
        return row

    def resolve(self, ref: str) -> Optional[Dict[str, Any]]:
        """Look a template up by id or by name. Empty means "no template"."""
        ref = (ref or "").strip()
        if not ref:
            return None
        return (self.repos.component_templates.get(self.application_id, ref)
                or self.repos.component_templates.get_by_name(self.application_id, ref))

    def components(self, template_id: str) -> Dict[str, Any]:
        """Who uses this template, and what is still missing on each component."""
        row = self.require(template_id)
        items = self.repos.component_templates.components_using(self.application_id, template_id)
        out = []
        for item in items:
            out.append({
                "name": item["name"],
                "display": item["display"],
                "custom": item["custom"],
                "issues": field_issues(row["fields"], item["custom"]),
            })
        return {"template": row, "components": out, "total": len(out)}

    # ------------------------------------------------------------ writes

    def create(self, name: str, *, display: str = "", description: str = "",
               fields: Optional[List[Dict[str, Any]]] = None, actor: str = "",
               request_id: str = "", client_ip: str = "",
               origin: str = "") -> Dict[str, Any]:
        name = (name or "").strip()
        if not NAME_RE.match(name):
            raise BadRequest(
                "A template name may contain only lowercase letters/digits/./-/_ and must "
                "start with a letter or digit (max 64)")
        if self.repos.component_templates.count(self.application_id) >= MAX_TEMPLATES:
            raise Conflict(f"An application can have at most {MAX_TEMPLATES} component templates")
        if self.repos.component_templates.get_by_name(self.application_id, name):
            raise Conflict(f"Component template {name} already exists")

        clean = validate_fields(fields or [])

        try:
            row = self.repos.component_templates.insert(
                self.application_id,
                {"name": name, "display": (display or "").strip(),
                 "description": (description or "").strip()},
                clean, actor=actor)
        except IntegrityError as exc:      # unique(application_id, name)
            raise Conflict(f"Component template {name} already exists") from exc

        self._audit("component_template.create", row["id"], actor, request_id, client_ip,
                    {"name": name, "fields": [f["key"] for f in clean], **_origin(origin)})
        return row

    def update(self, template_id: str, *, display: Optional[str] = None,
               description: Optional[str] = None,
               fields: Optional[List[Dict[str, Any]]] = None, force: bool = False,
               expected_mtime_ns: Optional[str] = None, actor: str = "",
               request_id: str = "", client_ip: str = "",
               origin: str = "") -> Dict[str, Any]:
        """Replace the template's metadata and schema, in place.

        A schema edit that would lose data (removing or retyping a field that components
        have filled in) is refused with 409 and the list of affected components; `force`
        proceeds, keeping removed values and clearing retyped ones.
        """
        row = self.require(template_id)
        expected = _token(expected_mtime_ns)
        if expected is not None and int(row["mtime_ns"]) != expected:
            raise Conflict("The component template was changed elsewhere, refresh and retry")

        old_fields = row["fields"]
        new_fields = validate_fields(old_fields if fields is None else fields)
        diff = diff_fields(old_fields, new_fields)
        blocking = self._blocking(template_id, diff)

        wanted: Dict[str, Any] = {"fields_json": json.dumps(new_fields, ensure_ascii=False)}
        if display is not None:
            wanted["display"] = display.strip()
        if description is not None:
            wanted["description"] = description.strip()

        unchanged = (new_fields == old_fields
                     and (display is None or display.strip() == (row.get("display") or ""))
                     and (description is None
                          or description.strip() == (row.get("description") or "")))
        if unchanged:
            # Do not bump the revision for a no-op save: other tabs would see a conflict
            return {**row, "changed": False, "blocking": blocking}

        if blocking and not force:
            raise Conflict(
                "This change would lose data on components that already use the template "
                "(pass force=true after confirming)",
                details={"blocking": blocking,
                         "components": len({b["component"] for b in blocking})})

        if force and diff["retyped"]:
            self._clear_values(template_id, diff["retyped"])

        changed = self.repos.component_templates.update(
            self.application_id, template_id, wanted, actor=actor,
            expected_ns=int(row["mtime_ns"]))
        if not changed:
            raise Conflict("The component template was changed elsewhere, refresh and retry")

        self._audit("component_template.update", template_id, actor, request_id, client_ip,
                    {"name": row["name"], "added": diff["added"], "removed": diff["removed"],
                     "retyped": diff["retyped"], "forced": bool(force),
                     "affected": len({b["component"] for b in blocking}),
                     **_origin(origin)})
        return {**self.require(template_id), "changed": True, "blocking": blocking}

    def check(self, template_id: str, fields: List[Dict[str, Any]]) -> Dict[str, Any]:
        """Dry run: what would this schema do to existing components? Nothing is written."""
        row = self.require(template_id)
        clean = validate_fields(fields)
        blocking = self._blocking(template_id, diff_fields(row["fields"], clean))
        total = len(self.repos.component_templates.components_using(
            self.application_id, template_id))
        return {"safe": not blocking, "blocking": blocking, "components_total": total}

    def delete(self, template_id: str, *, detach: bool = False, actor: str = "",
               request_id: str = "", client_ip: str = "") -> Dict[str, Any]:
        row = self.require(template_id)
        usage = self.repos.component_templates.usage_counts(self.application_id).get(
            template_id, 0)
        if usage and not detach:
            raise Conflict(
                f"{usage} component(s) still use this template; detaching keeps their values "
                f"but they no longer render the form (pass detach=true to proceed)",
                details={"components": usage})
        if usage:
            self.repos.component_templates.clear_template(self.application_id, template_id)
        self.repos.component_templates.delete(self.application_id, template_id)
        self._audit("component_template.delete", template_id, actor, request_id, client_ip,
                    {"name": row["name"], "detached": usage})
        return {"id": template_id, "name": row["name"], "deleted": True,
                "detached": usage}

    # ------------------------------------------------------------ YAML

    def export_yaml(self, template_id: str) -> str:
        """The template itself as YAML -- the round-trip half of `import_yaml`."""
        return render_yaml(self.require(template_id))

    def import_yaml(self, text: str, *, template_id: str = "",
                    expected_mtime_ns: Optional[str] = None, force: bool = False,
                    actor: str = "", request_id: str = "",
                    client_ip: str = "") -> Dict[str, Any]:
        """Create a template from YAML, or replace the schema of the one given by id.

        As with the run ledger, the text is a *transport* for the schema, not a second source of
        truth: it is parsed, checked by `validate_fields` and written through `create` /
        `update`, so it obeys every rule the editor does -- including "removing or retyping a
        field with values needs force" -- and lands in the same audit trail, tagged `yaml`.
        """
        parsed = parse_yaml(text)
        if template_id:
            row = self.update(
                template_id, display=parsed["display"], description=parsed["description"],
                fields=parsed["fields"], force=force,
                expected_mtime_ns=expected_mtime_ns, actor=actor, request_id=request_id,
                client_ip=client_ip, origin="yaml")
            return {"template": row, "created": False}

        other = self.repos.component_templates.get_by_name(self.application_id, parsed["name"])
        if other is not None:
            # The caller can act on this instead of guessing: the details name the template that
            # already owns the name, so "replace it" needs no second lookup.
            raise Conflict(
                f"Component template {parsed['name']} already exists; replace that one instead",
                details={"name": parsed["name"], "template_id": other["id"],
                         "template_display": other.get("display") or "",
                         "usage": self.repos.component_templates.usage_counts(
                             self.application_id).get(other["id"], 0)})
        row = self.create(
            parsed["name"], display=parsed["display"], description=parsed["description"],
            fields=parsed["fields"], actor=actor, request_id=request_id,
            client_ip=client_ip, origin="yaml")
        return {"template": row, "created": True}

    # ------------------------------------------------------------ helpers

    def _blocking(self, template_id: str, diff: Dict[str, List[str]]) -> List[Dict[str, str]]:
        """Components whose values a schema edit would remove or fail to interpret."""
        risky = set(diff["removed"]) | set(diff["retyped"])
        if not risky:
            return []
        out: List[Dict[str, str]] = []
        for item in self.repos.component_templates.components_using(
                self.application_id, template_id):
            for key in sorted(risky):
                if _is_empty(item["custom"].get(key)):
                    continue
                out.append({
                    "component": item["name"],
                    "field": key,
                    "reason": "removed" if key in diff["removed"] else "type_changed",
                })
        return out

    def _clear_values(self, template_id: str, keys: List[str]) -> None:
        """A retyped field cannot keep its old value: drop it from every component."""
        for item in self.repos.component_templates.components_using(
                self.application_id, template_id):
            custom = {k: v for k, v in item["custom"].items() if k not in keys}
            if custom != item["custom"]:
                self.repos.component_templates.set_custom(
                    self.application_id, item["name"], custom)

    def _audit(self, action: str, target_id: str, actor: str, request_id: str,
               client_ip: str, details: Dict[str, Any]) -> None:
        try:
            self.repos.audit.record(
                action=action, actor=actor, request_id=request_id,
                target_type="component_template", target_id=target_id,
                client_ip=client_ip or None, application_id=self.application_id,
                details=details)
        except Exception as exc:      # auditing is a side channel
            _log.warning("Failed to write audit record: %s", exc)


# ---------------------------------------------------------------- YAML

_YAML_HEADER = """\
# ClearFlight component template.
#
# `name` is the template's identity in this application (a component picks a template by it).
# Import this file on the Component templates page to create the same form elsewhere.
# Fields render in the order written here; a `group` becomes a heading in the component form.
"""
_DOC_KEYS = ("name", "display", "description", "fields")
_DOC_TEXT_KEYS = ("name", "display", "description")
_FIELD_TEXT_KEYS = ("key", "label", "type", "placeholder", "help", "group", "width",
                    "pattern", "unit")
_FIELD_BOOL_KEYS = ("required", "show_on_card")
# Types whose value is a string: `default: yes` would arrive as a boolean, not as "yes".
_STRING_TYPES = ("text", "textarea", "date", "url", "select", "radio")
_QUOTE_HINT = "Must be text; put it in quotes so YAML does not read it as a number or a boolean"


def _option_doc(option: Dict[str, str]) -> Any:
    """A plain string when the label is the value -- which is how most options are written."""
    value = option.get("value") or ""
    label = option.get("label") or ""
    return value if label == value else {"value": value, "label": label}


def _field_doc(field: Dict[str, Any]) -> Dict[str, Any]:
    """One field in reading order, with every default left implicit."""
    item: Dict[str, Any] = {"key": field.get("key") or "",
                            "label": field.get("label") or "",
                            "type": field.get("type") or "text"}
    if field.get("required"):
        item["required"] = True
    if (field.get("width") or "full") != "full":
        item["width"] = "half"
    if (field.get("group") or "").strip():
        item["group"] = field["group"]
    options = field.get("options") or []
    if options:
        item["options"] = [_option_doc(o) for o in options]
    if field.get("default") is not None:
        item["default"] = field["default"]
    for key in ("placeholder", "help"):
        if (field.get(key) or "").strip():
            item[key] = field[key]
    if (field.get("pattern") or "").strip():
        item["pattern"] = field["pattern"]
    for key in ("max_length", "min", "max", "step", "max_items"):
        value = field.get(key)
        if value is None:
            continue
        # `1.0` reads as a float somebody measured; `1` reads as a minimum. Same number.
        item[key] = int(value) if isinstance(value, float) and value.is_integer() else value
    if (field.get("unit") or "").strip():
        item["unit"] = field["unit"]
    if field.get("show_on_card"):
        item["show_on_card"] = True
    return item


def render_yaml(template: Dict[str, Any]) -> str:
    """Render a template as YAML text.

    Defaults are omitted (`required: false`, `width: full`, an empty `placeholder` / `help` /
    `group` / `unit`, no `default`, no options, no bounds), so the text reads like something a
    person wrote and still round-trips: `parse_yaml` fills the same defaults back in.
    """
    data: Dict[str, Any] = {"name": template.get("name") or ""}
    for key in ("display", "description"):
        value = (template.get(key) or "").strip()
        if value:
            data[key] = value
    data["fields"] = [_field_doc(f) for f in template.get("fields") or []]

    # ruamel rather than PyYAML, same as the ledger and the component export: block sequences are
    # indented under their key, so the file reads like the rest of the product's yml.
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

    Structural rules stay in `validate_fields`; this function only turns text into a mapping and
    rejects what YAML would silently coerce. `default: true` on a text field and `required: "no"`
    are the two that would otherwise do the wrong thing quietly (a boolean stored as "True", a
    quoted "no" read as truthy). Writers are safe: ruamel quotes a string that would otherwise
    resolve to a bool or a number, so `default: '123'` survives the round trip.
    """
    raw = _load_document(text)
    _text_fields(raw, _DOC_TEXT_KEYS, [])

    name = str(raw.get("name") or "").strip()
    if not NAME_RE.match(name):
        _fail(["body", "name"],
              "A template name may contain only lowercase letters/digits/./-/_ and must start "
              "with a letter or digit (max 64)")
    display = str(raw.get("display") or "").strip()
    if len(display) > 120:
        _fail(["body", "display"], "display may be at most 120 characters")
    description = str(raw.get("description") or "").strip()
    if len(description) > 500:
        _fail(["body", "description"], "description may be at most 500 characters")

    fields = _require_list(raw.get("fields"), "fields")
    for index, item in enumerate(fields):
        if isinstance(item, dict):
            _check_field_types(item, index)

    return {"name": name, "display": display, "description": description,
            "fields": validate_fields(fields)}


def _check_field_types(field: Dict[str, Any], index: int) -> None:
    """Refuse YAML values that would be coerced into something the author did not write."""
    where = ["body", "fields", index]
    _text_fields(field, _FIELD_TEXT_KEYS, ["fields", index])
    for key in _FIELD_BOOL_KEYS:
        value = field.get(key)
        if value is not None and not isinstance(value, bool):
            _fail(where + [key], "Must be true or false")

    kind = str(field.get("type") or "").strip()
    default = field.get("default")
    if default is not None and not _is_empty(default):
        if kind in _STRING_TYPES and not isinstance(default, str):
            _fail(where + ["default"], _QUOTE_HINT)
        if kind == "number" and (isinstance(default, bool)
                                 or not isinstance(default, (int, float))):
            _fail(where + ["default"], "Must be a number")
        if kind in ("tags", "multiselect"):
            if not isinstance(default, list) or not all(isinstance(v, str) for v in default):
                _fail(where + ["default"], "Must be a list of text values")
        if kind == "json":
            _json_native(default, where + ["default"])

    options = field.get("options")
    if isinstance(options, list):
        for position, option in enumerate(options):
            if isinstance(option, dict):
                for key in ("value", "label"):
                    value = option.get(key)
                    if value is not None and not isinstance(value, str):
                        _fail(where + ["options", position, key], _QUOTE_HINT)
            elif option is not None and not isinstance(option, str):
                _fail(where + ["options", position], _QUOTE_HINT)


def _json_native(value: Any, where: List[Any]) -> None:
    """Every value inside a `json` default must be something JSON can carry.

    YAML knows types JSON does not: `when: 2024-11-14` arrives as a `date`, `!!binary` as
    bytes. The `json` type accepts a mapping or a list without looking inside, so one of those
    would reach `json.dumps` in the repository and turn the import into a 500 -- the one hole
    in the type checks. Refused here, with the same "put it in quotes" answer as the rest: a
    date silently stringified on the way in would be a value the author never wrote.

    A worklist rather than recursion: the composer already refuses depth near Python's stack
    limit, so recursing here would hold only because two frame counts happen to be close.
    """
    stack: List[Tuple[Any, List[Any]]] = [(value, where)]
    while stack:
        item, path = stack.pop()
        if item is None or isinstance(item, (str, int, float, bool)):
            continue
        if isinstance(item, list):
            stack.extend((child, path + [index]) for index, child in enumerate(item))
            continue
        if isinstance(item, dict) and all(isinstance(key, str) for key in item):
            stack.extend((child, path + [key]) for key, child in item.items())
            continue
        _fail(path, _QUOTE_HINT)


def _load_document(text: str) -> Dict[str, Any]:
    """The YAML text as a mapping, or a 422 that says which line is wrong."""
    if not isinstance(text, str) or not text.strip():
        _fail(["body", "yaml"], "The YAML text is empty")
    if len(text) > MAX_YAML_CHARS:
        _fail(["body", "yaml"], f"A template YAML may be at most {MAX_YAML_CHARS} characters")

    from ruamel.yaml import YAML
    from ruamel.yaml.error import YAMLError

    ry = YAML(typ="safe")
    ry.allow_duplicate_keys = False
    try:
        raw = ry.load(text)
    except RecursionError:
        # Nesting deeper than the composer's stack. A template is two levels (fields, and
        # options inside them); anything else is a document shaped to break the parser, and
        # letting it escape would answer 500 to a 200 KB string.
        _fail(["body", "yaml"],
              "The YAML is nested too deeply; a template is at most fields, and options inside "
              "a field")
    except YAMLError as exc:      # scanner / parser / composer / constructor errors
        _fail(["body", "yaml"], f"Not valid YAML: {_yaml_problem(exc)}")
    if raw is None:
        _fail(["body", "yaml"], "The YAML text is empty")
    if not isinstance(raw, dict):
        _fail(["body", "yaml"],
              "A template YAML is a mapping with name, display, description and fields")

    unknown = []
    for key in raw:
        if key is None:
            _fail(["body", "yaml"],
                  "A key in the YAML is empty; a template YAML has %s" % ", ".join(_DOC_KEYS))
        if str(key) not in _DOC_KEYS:
            unknown.append(str(key))
    if unknown:
        _fail(["body", "yaml"], "Unknown key(s): %s. A template YAML has %s"
              % (", ".join(sorted(unknown)), ", ".join(_DOC_KEYS)))
    return raw


def _text_fields(raw: Dict[str, Any], keys: Tuple[str, ...], where: List[Any]) -> None:
    for key in keys:
        value = raw.get(key)
        if value is None or isinstance(value, str):
            continue
        _fail(["body"] + where + [key], _QUOTE_HINT)


def _yaml_problem(exc: Exception) -> str:
    problem = getattr(exc, "problem", None) or str(exc)
    mark = getattr(exc, "problem_mark", None)
    if mark is not None:
        return f"{problem} (line {mark.line + 1}, column {mark.column + 1})"
    return problem


def _origin(origin: str) -> Dict[str, Any]:
    """Audit detail for a write that did not come from the form."""
    return {"source": origin} if origin else {}


# ---------------------------------------------------------------- field definitions


def validate_fields(raw: Any) -> List[Dict[str, Any]]:
    """Normalise and semantically check a field list. Raises FieldValidation (422)."""
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise FieldValidation([{"loc": ["body", "fields"], "msg": "fields must be a list",
                                "type": "type_error"}])
    if len(raw) > MAX_FIELDS:
        raise FieldValidation([{
            "loc": ["body", "fields"],
            "msg": f"At most {MAX_FIELDS} fields per template", "type": "too_many"}])

    out: List[Dict[str, Any]] = []
    seen: Dict[str, int] = {}
    for index, item in enumerate(raw):
        field = _normalise_field(item, index)
        if field["key"] in seen:
            raise FieldValidation([{
                "loc": ["body", "fields", index, "key"],
                "msg": f"Duplicate field key: {field['key']}", "type": "value_error"}])
        seen[field["key"]] = index
        out.append(field)
    return out


def _normalise_field(raw: Any, index: int) -> Dict[str, Any]:
    if not isinstance(raw, dict):
        raise FieldValidation([{"loc": ["body", "fields", index],
                                "msg": "Each field must be an object", "type": "type_error"}])

    def err(msg: str, key: str = "") -> None:
        loc = ["body", "fields", index] + ([key] if key else [])
        raise FieldValidation([{"loc": loc, "msg": msg, "type": "value_error"}])

    key = str(raw.get("key") or "").strip()
    if not KEY_RE.match(key):
        err("A field key must be 1-41 characters, start with a lowercase letter and "
            "contain only lowercase letters, digits or _", "key")
    label = str(raw.get("label") or "").strip()
    if not label:
        err("A field needs a label", "label")
    if len(label) > 60:
        err("A label may be at most 60 characters", "label")
    kind = str(raw.get("type") or "").strip()
    if kind not in FIELD_TYPES:
        err(f"Unknown field type: {kind}", "type")

    options = _normalise_options(raw.get("options"), index, kind, err)
    default = raw.get("default")
    if default in ("", None):
        default = None
    if default is not None and not _is_empty(default):
        ok, value, msg = _check_value(kind, default, options, {}, "default")
        if not ok:
            err(f"Default value is invalid: {msg}", "default")
        default = value

    max_length = _clean_int(raw.get("max_length"), 1, 8000)
    max_items = _clean_int(raw.get("max_items"), 1, MAX_OPTIONS)
    number_min = _clean_number(raw.get("min"))
    number_max = _clean_number(raw.get("max"))
    if number_min is not None and number_max is not None and number_min > number_max:
        err("min cannot be greater than max", "min")
    step = _clean_number(raw.get("step"))
    if step is not None and step <= 0:
        err("step must be greater than 0", "step")

    pattern = str(raw.get("pattern") or "").strip()
    if pattern:
        try:
            re.compile(pattern)
        except re.error as exc:
            err(f"Invalid regular expression: {exc}", "pattern")

    width = str(raw.get("width") or "full")
    if width not in ("full", "half"):
        width = "full"

    # Attributes that do not apply to this type are cleared rather than kept: switching a
    # field from text to number and back should not resurrect a stale max_length
    if kind not in ("text", "textarea"):
        max_length = None
    if kind != "text":
        pattern = ""
    if kind != "number":
        number_min = number_max = step = None
    if kind not in ("tags", "multiselect"):
        max_items = None

    help_text = str(raw.get("help") or "").strip()
    if len(help_text) > 200:
        err("Help text may be at most 200 characters", "help")
    group = str(raw.get("group") or "").strip()
    if len(group) > 40:
        err("Group name may be at most 40 characters", "group")

    return {
        "key": key,
        "label": label,
        "type": kind,
        "required": bool(raw.get("required")),
        "default": default,
        "options": options,
        "placeholder": str(raw.get("placeholder") or "").strip()[:120],
        "help": help_text,
        "group": group,
        "show_on_card": bool(raw.get("show_on_card")),
        "width": width,
        "max_length": max_length,
        "pattern": pattern,
        "min": number_min,
        "max": number_max,
        "step": step,
        "max_items": max_items,
        "unit": str(raw.get("unit") or "").strip()[:20],
    }


def _normalise_options(raw: Any, index: int, kind: str, err) -> List[Dict[str, str]]:
    if kind not in _OPTION_TYPES:
        return []
    if not isinstance(raw, list) or not raw:
        err("This field type needs at least one option", "options")
    if len(raw) > MAX_OPTIONS:
        err(f"At most {MAX_OPTIONS} options", "options")
    out: List[Dict[str, str]] = []
    seen = set()
    for i, item in enumerate(raw):
        if isinstance(item, dict):
            value = str(item.get("value") or "").strip()
            label = str(item.get("label") or "").strip()
        else:
            value = str(item or "").strip()
            label = ""
        if not value:
            err("An option needs a value", "options")
        if value in seen:
            err(f"Duplicate option value: {value}", "options")
        seen.add(value)
        out.append({"value": value, "label": label or value})
    return out


def diff_fields(old: List[Dict[str, Any]], new: List[Dict[str, Any]]) -> Dict[str, List[str]]:
    """Which keys were added / removed / retyped (the three that can lose data)."""
    old_by = {f["key"]: f for f in old}
    new_by = {f["key"]: f for f in new}
    return {
        "added": [k for k in new_by if k not in old_by],
        "removed": [k for k in old_by if k not in new_by],
        "retyped": [k for k in new_by
                    if k in old_by and old_by[k]["type"] != new_by[k]["type"]],
    }


# ---------------------------------------------------------------- values


def validate_custom(fields: List[Dict[str, Any]], custom: Any, *,
                    previous: Optional[Dict[str, Any]] = None,
                    fill_defaults: bool = False) -> Dict[str, Any]:
    """Check a component's values against a template. Returns the object to store.

    `custom` is the whole value object: a declared key that is absent means "cleared", which
    is how the form expresses an emptied input. `previous` is used for one thing only -- a key
    the template no longer declares (a removed field) keeps its old value, so a schema edit
    never silently deletes data.

    Note the asymmetry, because it is deliberate: unknown keys *with* a previous value are
    historical and survive; unknown keys *without* one are a typo and are rejected.
    """
    if custom is None:
        custom = {}
    if not isinstance(custom, dict):
        raise FieldValidation([{"loc": ["body", "custom"],
                                "msg": "custom must be an object", "type": "type_error"}])
    previous = previous or {}
    by_key = {f["key"]: f for f in fields}
    out: Dict[str, Any] = {}
    errors: List[Dict[str, Any]] = []

    for field in fields:
        key = field["key"]
        raw = custom.get(key, _MISSING)
        if raw is _MISSING:
            raw = field["default"] if fill_defaults else None
        if _is_empty(raw):
            if field["required"]:
                errors.append({"loc": ["body", "custom", key],
                               "msg": f"{field['label']} is required", "type": "value_error"})
            continue
        ok, value, msg = _check_value(field["type"], raw, field["options"], field, key)
        if not ok:
            errors.append({"loc": ["body", "custom", key], "msg": msg, "type": "value_error"})
            continue
        out[key] = value

    for key, value in custom.items():
        if key in by_key:
            continue
        if key in previous:
            out[key] = previous[key]
        else:
            errors.append({"loc": ["body", "custom", key],
                           "msg": f"Unknown field: {key}", "type": "value_error"})

    # Historical values not submitted at all (template removed the field earlier)
    for key, value in previous.items():
        if key not in by_key and key not in out:
            out[key] = value

    if errors:
        raise FieldValidation(errors)
    size = len(json.dumps(out, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    if size > MAX_CUSTOM_BYTES:
        raise FieldValidation([{
            "loc": ["body", "custom"],
            "msg": f"Custom fields take {size} bytes; the limit is {MAX_CUSTOM_BYTES}",
            "type": "too_large"}])
    return out


def field_issues(fields: List[Dict[str, Any]], custom: Dict[str, Any]) -> List[Dict[str, str]]:
    """Required fields that are still empty. Used for the card badge, never to block."""
    out = []
    for field in fields:
        if field["required"] and _is_empty((custom or {}).get(field["key"])):
            out.append({"key": field["key"], "label": field["label"], "reason": "required"})
    return out


def _check_value(kind: str, value: Any, options: List[Dict[str, str]],
                 field: Dict[str, Any], key: str) -> Tuple[bool, Any, str]:
    """(ok, normalised value, message). No implicit conversion: "3" is not a number."""
    if kind in ("text", "textarea", "date", "url"):
        if not isinstance(value, str):
            return False, None, f"{key} must be a string"
        text = value
        limit = field.get("max_length")
        if kind == "url" and not limit:
            limit = 2048
        if limit and len(text) > int(limit):
            return False, None, f"{key} may be at most {limit} characters"
        if kind == "date":
            if not _DATE_RE.match(text):
                return False, None, f"{key} must be a date (YYYY-MM-DD)"
            try:
                datetime.strptime(text, "%Y-%m-%d")
            except ValueError:
                return False, None, f"{key} is not a valid date"
        if kind == "url" and not _is_link(text):
            # A `url` field is meant to be clickable, so "any string up to 2048 characters" is
            # not a check: it accepted "not a link" and `../../pwn` alike (3.2.0 review).
            # http(s) only -- `ssh://` / `git@host:path` belong in `repo`, which has its own
            # validator and a place in the release flow.
            return False, None, f"{key} must be an http(s) link (for example https://example.com/x)"
        if kind == "text" and field.get("pattern"):
            if not re.search(str(field["pattern"]), text):
                return False, None, f"{key} does not match the required pattern"
        return True, text, ""

    if kind == "number":
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return False, None, f"{key} must be a number"
        lo, hi = field.get("min"), field.get("max")
        if lo is not None and value < lo:
            return False, None, f"{key} must be at least {lo}"
        if hi is not None and value > hi:
            return False, None, f"{key} must be at most {hi}"
        return True, value, ""

    if kind == "checkbox":
        if not isinstance(value, bool):
            return False, None, f"{key} must be true or false"
        return True, value, ""

    if kind in ("select", "radio"):
        if not isinstance(value, str):
            return False, None, f"{key} must be a string"
        allowed = {o["value"] for o in options}
        if value not in allowed:
            return False, None, f"{key} must be one of: {', '.join(sorted(allowed))}"
        return True, value, ""

    if kind in ("multiselect", "tags"):
        if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
            return False, None, f"{key} must be a list of strings"
        cleaned: List[str] = []
        for item in value:
            text = item.strip()
            if text and text not in cleaned:
                cleaned.append(text)
        limit_items = field.get("max_items")
        if limit_items and len(cleaned) > int(limit_items):
            return False, None, f"{key} may have at most {limit_items} values"
        if kind == "multiselect":
            allowed = {o["value"] for o in options}
            bad = [v for v in cleaned if v not in allowed]
            if bad:
                return False, None, f"{key} has unknown values: {', '.join(bad)}"
        return True, cleaned, ""

    if kind == "json":
        if not isinstance(value, (dict, list)):
            return False, None, f"{key} must be a JSON object or array"
        return True, value, ""

    return False, None, f"Unknown field type: {kind}"


def _is_link(text: str) -> bool:
    """True for an absolute http(s) URL with a host. Whitespace anywhere means "not a link"."""
    if not text or any(ch.isspace() for ch in text):
        return False
    try:
        parts = urlsplit(text)
        host = parts.hostname
    except ValueError:
        return False
    return parts.scheme.lower() in _URL_SCHEMES and bool(host)


def _is_empty(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, str):
        return not value.strip()
    if isinstance(value, (list, dict)):
        return not value
    return False


def _clean_int(value: Any, low: int, high: int) -> Optional[int]:
    if value in (None, ""):
        return None
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if low <= number <= high else None


def _clean_number(value: Any) -> Optional[float]:
    if value in (None, ""):
        return None
    if isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _require_list(raw: Any, name: str) -> List[Any]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        _fail(["body", name], f"{name} must be a list")
    return raw


def _fail(loc: List[Any], msg: str) -> None:
    raise FieldValidation([{"loc": loc, "msg": msg, "type": "value_error"}])


def _token(expected: Optional[str]) -> Optional[int]:
    if expected in (None, ""):
        return None
    try:
        return int(expected)
    except (TypeError, ValueError):
        raise BadRequest("expected_mtime_ns must be an integer revision token (as a string)")
