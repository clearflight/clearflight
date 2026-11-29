"""Control: platform release policy (system level).

An instance has exactly **one** template, constraining the workflows of every application.
Four jobs live here:

    template()   read the template (10 second cache; the template is global and does not vary
                 per application)
    save/patch   write the template (lint before saving, so one mistyped rule cannot condemn
                 every release)
    report()     evaluate a parsed Workflow (pure computation, delegated to policy.py)
    enforce()    gate: warn lets it through, block raises 422; `CLEARFLIGHT_POLICY_ENFORCE=0` turns it
                 off in an emergency

Why the template lives in the database while workflows live in files: the former is
cross-team configuration (needs versions, audit, optimistic locking), the latter is business
assets (they travel with the code). Keeping them apart avoids two sources of truth for the same
policy.

`export_yaml` / `import_yaml` are a transport for that one template, not a second source of truth:
the file is parsed, linted and written through `save`, so a policy kept in git still gets the
version bump, the optimistic lock and the audit row.
"""
from __future__ import annotations

import io
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from ..core.config import Settings, get_settings
from ..core.logging import get_logger
from ..repositories import Repositories, get_repositories
from ..repositories.controls import SCOPE_GLOBAL
from ..schema import Workflow, load_workflow_file
from .errors import BadRequest, Conflict, NotFound, PolicyViolation
from .policy import Report, evaluate, lint_rules
from .workflow_source import app_settings
from .workflows import WorkflowService

_log = get_logger("clearflight.control")

CACHE_TTL = 10.0

# The template is global, so the cache lives at module level too: every request creates a new
# ControlService, and an instance-level cache would be no cache at all.
_cache_lock = threading.Lock()
_cache: Dict[str, Any] = {"at": 0.0, "value": None}


def invalidate_cache() -> None:
    with _cache_lock:
        _cache["at"] = 0.0
        _cache["value"] = None


class ControlService:
    def __init__(self, settings: Optional[Settings] = None,
                 repos: Optional[Repositories] = None):
        self.settings = settings or get_settings()
        self.repos = repos or get_repositories()

    # ------------------------------------------------------------ read template

    def template(self, *, refresh: bool = False) -> Optional[Dict[str, Any]]:
        """The current template; None when nothing is configured."""
        now = time.monotonic()
        if not refresh:
            with _cache_lock:
                if _cache["value"] is not None and now - _cache["at"] < CACHE_TTL:
                    return _cache["value"]
        try:
            item = self.repos.controls.get(SCOPE_GLOBAL)
        except Exception as exc:  # database not initialized etc. -> treat as unset; releases
            # must not all break
            _log.warning("Failed to read the policy template, treating it as not configured: "
                         "%s", exc)
            return None
        with _cache_lock:
            _cache["value"] = item
            _cache["at"] = now
        return item

    def require(self) -> Dict[str, Any]:
        item = self.template(refresh=True)
        if not item:
            raise NotFound("No release policy template has been configured yet")
        return item

    def public_template(self, *, refresh: bool = False) -> Optional[Dict[str, Any]]:
        """The projection served to the API: rules parsed, time fields complete."""
        return self._public(self.template(refresh=refresh))

    def _public(self, tpl: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        if not tpl:
            return None
        return {
            "id": tpl.get("id", ""),
            "name": tpl.get("name", ""),
            "description": tpl.get("description", ""),
            "version": int(tpl.get("version") or 1),
            "enabled": bool(tpl.get("enabled")),
            "enforcement": tpl.get("enforcement") or "off",
            "rules": tpl.get("rules") or [],
            "created_by": tpl.get("created_by", ""),
            "updated_by": tpl.get("updated_by", ""),
            "created_at": tpl.get("created_at", ""),
            "updated_at": tpl.get("updated_at", ""),
            # Hit when the row was corrupted by hand: rules_json cannot be parsed
            "rules_error": bool(tpl.get("rules_error")),
        }

    # ------------------------------------------------------------ write template

    def save(self, *, name: str, description: str = "", rules: Any = None,
             enabled: bool = True, enforcement: str = "off", actor: str = "",
             expected_version: Optional[int] = None, origin: str = "",
             request_id: str = "", client_ip: str = "") -> Dict[str, Any]:
        """Create or fully replace. Rules are linted first; a failure returns 400 (nothing is
        stored)."""
        name = (name or "").strip()
        if not name:
            raise BadRequest("Template name cannot be empty")
        if len(name) > 128:
            raise BadRequest("Template name is at most 128 characters")
        if enforcement not in ("off", "warn", "block"):
            raise BadRequest("enforcement must be one of off / warn / block")

        rules = rules or []
        errors = lint_rules(rules)
        if errors:
            raise BadRequest("Invalid rules: " + "; ".join(errors[:6]),
                             details={"errors": errors})

        before = self.repos.controls.get(SCOPE_GLOBAL)
        try:
            item = self.repos.controls.upsert(
                template_id=(before or {}).get("id") or f"tpl-{int(time.time())}",
                scope_key=SCOPE_GLOBAL,
                name=name, description=(description or "").strip(),
                rules=rules, enabled=bool(enabled), enforcement=enforcement,
                actor=actor or "system", expected_version=expected_version,
            )
        except Exception as exc:
            if exc.__class__.__name__ == "_VersionConflict":
                raise Conflict(str(exc), code="conflict",
                               details={"current_version": getattr(exc, "current", 0)}) from exc
            raise
        invalidate_cache()
        self.repos.audit.record(
            action="control.template.update", actor=actor or "system",
            request_id=request_id, client_ip=client_ip,
            target_type="control_template", target_id=item.get("id", ""),
            details={
                "name": name, "version": item.get("version"),
                "enforcement": enforcement, "enabled": bool(enabled),
                "rule_count": len(rules),
                # Which door the write came through: the editor, the API, or a YAML file. The
                # three are the same write, but "someone imported a file" is the answer an
                # auditor asks for, and it cannot be reconstructed later.
                "origin": origin or "api",
                # Record only the rule id and type, do not copy the full text: audit must
                # answer "who changed which rule", not archive everything
                "rules": [{"id": r.get("id"), "type": r.get("type"),
                           "severity": r.get("severity", "error")}
                          for r in rules if isinstance(r, dict)],
                "previous_rule_count": len((before or {}).get("rules") or []),
            },
        )
        return self._public(item) or {}

    def patch(self, *, enabled: Optional[bool] = None,
              enforcement: Optional[str] = None, actor: str = "") -> Dict[str, Any]:
        """Change only the switch / level, without touching the rules or bumping the
        version."""
        if enforcement is not None and enforcement not in ("off", "warn", "block"):
            raise BadRequest("enforcement must be one of off / warn / block")
        before = self.repos.controls.get(SCOPE_GLOBAL)
        if not before:
            raise NotFound("No release policy template has been configured yet")
        item = self.repos.controls.patch(
            SCOPE_GLOBAL, enabled=enabled, enforcement=enforcement, actor=actor)
        invalidate_cache()
        self.repos.audit.record(
            action="control.template.patch", actor=actor or "system",
            target_type="control_template", target_id=(item or {}).get("id", ""),
            details={"enabled": bool((item or {}).get("enabled")),
                     "enforcement": (item or {}).get("enforcement")},
        )
        return self._public(item) or {}

    def remove(self, *, actor: str = "") -> None:
        before = self.repos.controls.get(SCOPE_GLOBAL)
        if not before:
            raise NotFound("No release policy template has been configured yet")
        self.repos.controls.delete(SCOPE_GLOBAL)
        invalidate_cache()
        self.repos.audit.record(
            action="control.template.delete", actor=actor or "system",
            target_type="control_template", target_id=before.get("id", ""),
            details={"name": before.get("name"), "version": before.get("version")},
        )

    # ------------------------------------------------------------ YAML transport

    def export_yaml(self) -> str:
        """The policy as a file, so it can live in git next to the workflows it constrains.

        Everything the template decides is written out: `enabled` and `enforcement` are not
        omitted when they hold their defaults, because a file that leaves them out can only be
        read as "whatever the target instance happens to have".
        """
        return render_yaml(self.require())

    def import_yaml(self, text: str, *, expected_version: Optional[int] = None,
                    actor: str = "", request_id: str = "",
                    client_ip: str = "") -> Dict[str, Any]:
        """Create or replace the policy from YAML.

        The text is a *transport*, not a second source of truth: it is parsed, linted by
        `lint_rules` and written through `save`, so it gets the same version bump, the same
        optimistic lock and the same audit entry as the editor -- tagged `yaml`, because
        "who replaced the whole policy from a file" is worth being able to answer.

        Keys left out of the file keep their current value, so a file containing nothing but
        `rules:` changes only the rules. Turning enforcement off means writing
        `enforcement: off`, not deleting the line.
        """
        before = self.template(refresh=True)
        parsed = parse_yaml(text, fallback=before)
        item = self.save(
            name=parsed["name"], description=parsed["description"], rules=parsed["rules"],
            enabled=parsed["enabled"], enforcement=parsed["enforcement"],
            actor=actor, expected_version=expected_version, origin="yaml",
            request_id=request_id, client_ip=client_ip)
        return {"template": item, "created": before is None}

    # ------------------------------------------------------------ evaluation

    def report(self, wf: Workflow, *, application_id: str = "",
               template: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Result of a single check. Returns `enforced=False` when the template is missing,
        disabled, or set to off."""
        tpl = template if template is not None else self.template()
        if not tpl:
            return self._empty_report(wf, application_id, None, "no_template")

        public = self._public(tpl) or {}
        if not public["enabled"]:
            return self._empty_report(wf, application_id, public, "disabled")
        if public["enforcement"] == "off":
            return self._empty_report(wf, application_id, public, "off")

        report: Report = evaluate(wf, public["rules"])
        blocked = public["enforcement"] == "block" and bool(report.errors)
        return {
            "workflow": wf.name,
            "path": wf.path or "",
            "application_id": application_id,
            "template": {"name": public["name"], "version": public["version"],
                         "enforcement": public["enforcement"]},
            "enforced": True,
            "blocked": blocked,
            "compliant": report.compliant,
            "errors": len(report.errors),
            "warns": len(report.warns),
            "violations": [v.as_dict() for v in report.violations],
        }

    def _empty_report(self, wf: Workflow, app_id: str,
                      tpl: Optional[Dict[str, Any]], reason: str) -> Dict[str, Any]:
        return {
            "workflow": wf.name,
            "path": wf.path or "",
            "application_id": app_id,
            "template": ({"name": tpl["name"], "version": tpl["version"],
                          "enforcement": tpl["enforcement"]} if tpl else None),
            "enforced": False,
            "reason": reason,
            "blocked": False,
            "compliant": True,
            "errors": 0,
            "warns": 0,
            "violations": [],
        }

    def enforce(self, wf: Workflow, *, application_id: str = "") -> Dict[str, Any]:
        """The gate. The warn level only returns the report; the block level raises 422 when
        there is an error-level violation.

        With `CLEARFLIGHT_POLICY_ENFORCE=0` the whole thing is skipped (the ops escape hatch) -- when a
        mistyped template keeps everyone from releasing, changing an environment variable is
        faster than fixing the database.
        """
        if not self.settings.policy_enforce:
            return self._empty_report(wf, application_id, None, "disabled_by_env")

        result = self.report(wf, application_id=application_id)
        if result.get("blocked"):
            tpl = result.get("template") or {}
            raise PolicyViolation(
                f"workflow {wf.name} violates the platform policy "
                f"({tpl.get('name', '')} v{tpl.get('version', '')})",
                details={
                    "code": "policy_violation",
                    "workflow": wf.name,
                    "application_id": application_id,
                    "template": tpl,
                    "violations": result.get("violations") or [],
                },
            )
        if result.get("enforced") and result.get("violations"):
            _log.warning("workflow %s has %s policy warnings (warn level, allowed through)",
                         wf.name, len(result["violations"]))
        return result

    # ------------------------------------------------------------ cross-app impact

    def _iter_workflows(self) -> List[Dict[str, Any]]:
        """Enumerate the workflows of all applications: application list x their scan
        directories.

        Used only for "impact", never on the release path (the gate uses the one copy about to
        run).
        """
        out: List[Dict[str, Any]] = []
        try:
            apps = self.repos.applications.list(limit=500)
        except Exception as exc:
            _log.warning("Failed to enumerate applications: %s", exc)
            return out

        for app in apps:
            app_id = app.get("id") or ""
            try:
                settings = app_settings(self.settings, app_id, self.repos)
                svc = WorkflowService(settings)
                for item in svc.list():
                    path = item.get("path") or ""
                    try:
                        wf = load_workflow_file(Path(path))
                    except Exception:
                        continue
                    out.append({"application_id": app_id,
                                "application_name": app.get("name") or app_id,
                                "workflow": wf})
            except Exception as exc:
                _log.warning("Failed to scan workflows of application %s: %s", app_id, exc)
        return out

    def status(self, *, rules: Optional[List[Dict[str, Any]]] = None,
               template: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Impact: which workflows the template will hit once enabled.

        When `rules` is given it is used for a dry run (preview), otherwise the saved template
        is used.
        """
        tpl = template if template is not None else self.template()
        public = self._public(tpl)
        use_rules = (rules if rules is not None
                     else ((public or {}).get("rules") or []))

        items: List[Dict[str, Any]] = []
        # The impact answers "which workflows would this rule set hit" and is **independent of
        # the current level**. Evaluation is required even when the level is off -- otherwise
        # the administrator sees "all compliant" and cannot judge whether to enable it.
        enforcement = ("block" if rules is not None
                       else ((public or {}).get("enforcement") or "off"))
        active = bool((public or {}).get("enabled")) if rules is None else True

        for row in self._iter_workflows():
            wf, app_id = row["workflow"], row["application_id"]
            rep = evaluate(wf, use_rules)
            items.append({
                "workflow": wf.name,
                "path": wf.path or "",
                "application_id": app_id,
                "application_name": row["application_name"],
                "compliant": rep.compliant,
                # blocked = really blocked at the current level (off / warn are always false)
                "blocked": bool(active and enforcement == "block" and rep.errors),
                "errors": len(rep.errors),
                "warns": len(rep.warns),
                "violations": [v.as_dict() for v in rep.violations],
            })

        items.sort(key=lambda x: (x["application_id"], x["workflow"]))
        violating = [x for x in items if not x["compliant"]]
        return {
            "template": public,
            "rules": use_rules,
            "applications": len({x["application_id"] for x in items}),
            "workflows": len(items),
            "compliant": len(items) - len(violating),
            "violating": len(violating),
            "items": items,
            "preview": rules is not None,
        }

    def preview(self, rules: Any) -> Dict[str, Any]:
        """Dry-run a set of **unsaved** rules: see the impact live while editing the
        template."""
        errors = lint_rules(rules)
        if errors:
            raise BadRequest("Invalid rules: " + "; ".join(errors[:6]),
                             details={"errors": errors})
        return self.status(rules=rules or [])


# ---------------------------------------------------------------- YAML transport

_YAML_HEADER = """\
# ClearFlight release policy.
#
# One policy per instance: it constrains the workflows of every application, and is checked when
# a workflow is published or a release starts.
# `enforcement`: off checks nothing, warn flags violations, block refuses the release.
# Import this file on the Release policy page to apply the same rules to another instance.
"""
_POLICY_KEYS = ("name", "description", "enabled", "enforcement", "rules")
#: Reading order for a rule in YAML: what it is, what it matches, how strict it is, what it says.
_RULE_KEY_ORDER = ("id", "type", "name", "names", "stage", "stages", "module", "trigger",
                   "min", "max", "match", "severity", "message", "hint", "playbook")


def _rule_doc(rule: Dict[str, Any]) -> Dict[str, Any]:
    """A rule in a stable, readable key order: what it is first, then what it matches.

    The order is fixed here rather than inherited from storage, so two exports of the same
    policy are byte-identical and a diff shows the rule that changed, not a reshuffle.
    """
    ordered: Dict[str, Any] = {}
    for key in _RULE_KEY_ORDER:
        if rule.get(key) not in (None, ""):
            ordered[key] = rule[key]
    for key in sorted(rule):
        if key in _RULE_KEY_ORDER or rule.get(key) in (None, ""):
            continue
        ordered[key] = rule[key]
    return ordered


def render_yaml(template: Dict[str, Any]) -> str:
    """Render the policy as YAML text; the export half of `parse_yaml`."""
    data: Dict[str, Any] = {"name": template.get("name") or ""}
    description = (template.get("description") or "").strip()
    if description:
        data["description"] = description
    data["enabled"] = bool(template.get("enabled"))
    data["enforcement"] = template.get("enforcement") or "off"
    data["rules"] = [_rule_doc(r) for r in template.get("rules") or [] if isinstance(r, dict)]

    # ruamel rather than PyYAML, same as the component and ledger exports: block sequences are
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


def _text(raw: Dict[str, Any], key: str, default: str, limit: int) -> str:
    if raw.get(key) is None:
        value = default
    else:
        value = raw[key]
        if not isinstance(value, str):
            raise BadRequest("`%s` must be text" % key)
        value = value.strip()
    if len(value) > limit:
        raise BadRequest("`%s` is at most %s characters" % (key, limit))
    return value


def parse_yaml(text: str, fallback: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Read a policy YAML document into the payload `save` takes.

    Structural rules (the seven rule types, required fields, unknown rule keys) stay in
    `lint_rules`; this function only turns text into a mapping and refuses what YAML would
    silently coerce -- a quoted `enabled: "true"` would otherwise be stored as truthy text.

    `fallback` is the current template: a key the file does not mention keeps its value there,
    so a file with only `rules:` edits only the rules.
    """
    if not isinstance(text, str) or not text.strip():
        raise BadRequest("The YAML is empty")
    try:
        from ruamel.yaml import YAML
        raw = YAML(typ="safe").load(text)
    except Exception as exc:  # ruamel raises a family of parser exceptions
        raise BadRequest("This is not valid YAML: %s" % str(exc).splitlines()[0]) from exc
    if raw is None:
        raise BadRequest("The YAML is empty")
    if not isinstance(raw, dict):
        raise BadRequest("The YAML must be a mapping with `name`, `enabled`, `enforcement` "
                         "and `rules`")

    unknown = sorted(str(k) for k in raw if k not in _POLICY_KEYS)
    if unknown:
        # Silently ignoring `enforce: block` would leave the administrator believing a policy is
        # in force while nothing is checked -- the same reason lint_rules rejects unknown keys.
        raise BadRequest("Unknown keys: %s (allowed: %s)"
                         % (", ".join(unknown), ", ".join(_POLICY_KEYS)))

    base = fallback or {}
    name = _text(raw, "name", str(base.get("name") or "Release policy"), 128)
    if not name:
        raise BadRequest("`name` cannot be empty")
    description = _text(raw, "description", str(base.get("description") or ""), 500)

    if raw.get("enabled") is None:
        enabled = bool(base.get("enabled", True))
    else:
        enabled = raw["enabled"]
        if not isinstance(enabled, bool):
            raise BadRequest("`enabled` must be true or false (do not quote it)")

    if raw.get("enforcement") is None:
        enforcement = str(base.get("enforcement") or "off")
    else:
        enforcement = raw["enforcement"]
        if not isinstance(enforcement, str):
            raise BadRequest("`enforcement` must be off / warn / block")
        enforcement = enforcement.strip()
    if enforcement not in ("off", "warn", "block"):
        raise BadRequest("`enforcement` must be one of off / warn / block")

    rules = raw.get("rules")
    if rules is None:
        rules = base.get("rules") or []
    if not isinstance(rules, list):
        raise BadRequest("`rules` must be a list")
    for index, rule in enumerate(rules):
        if not isinstance(rule, dict):
            raise BadRequest("rules[%s] must be a mapping" % index)

    return {"name": name, "description": description, "enabled": enabled,
            "enforcement": enforcement, "rules": rules}
