"""Release policy evaluator: given a parsed Workflow and a set of rules, compute the
violations.

**Pure function** -- it does not read the database, does not read files, does not write
business logs, and depends only on the data structures of `af.schema`. That lets it be reused
in three places without forking:

    ControlService.enforce()  release/run gate
    POST /control/preview     dry run while editing the template
    af control check          CLI check

A rule is a dict (stored in `workflow_templates.rules_json`); see `RULE_TYPES` for the kinds.
Matching semantics are centralized at the top of this file -- do not write another set on the
caller side, two sets inevitably drift.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from ..schema import Step, Workflow, resolve_trigger

#: Supported rule types. Update `lint_rules` and the docs when adding a new type.
RULE_TYPES = (
    "require_stage",
    "allow_stages",
    "require_step",
    "require_module",
    "forbid_module",
    "require_order",
    "require_var",
)

SEVERITIES = ("error", "warn")

#: A user-controlled regex must be bounded: the standard `re` module has no timeout, so a
#: catastrophic pattern stalls the worker that evaluates it. The length cap and the
#: nested-quantifier guard reject the shapes that explode exponentially (N-06).
MAX_REGEX_LEN = 200
#: A quantified group whose body itself carries a quantifier or an alternation -- `(a+)+`,
#: `(.*)*`, `(a|aa)+` -- is the canonical exponential-backtracking shape. `(a|b)+` is also
#: refused: the false positive is harmless (no sane rule needs it) and the false negative
#: would hang a worker.
_NESTED_QUANTIFIER = re.compile(r"\([^()]*(?:[+*]|\|)[^()]*\)\s*[+*]")


def _check_regex_safe(pattern: str) -> None:
    """Raise ValueError on a regex that is too long or shaped to backtrack exponentially."""
    if len(pattern) > MAX_REGEX_LEN:
        raise ValueError(f"regex pattern too long (max {MAX_REGEX_LEN} characters)")
    if _NESTED_QUANTIFIER.search(pattern):
        raise ValueError(
            "regex pattern contains a nested quantifier, e.g. (a+)+, which can backtrack "
            "exponentially; rewrite it without nesting a quantifier inside a quantified group")


#: Keys allowed inside a rule (a mistyped field name must be reported immediately rather than
#: silently ignored -- silent ignoring makes the administrator believe the rule is in effect
#: while not a single thing is checked)
_ALLOWED_KEYS = {
    "id", "type", "severity", "message", "hint", "match",
    "name", "names", "stage", "module", "trigger", "min", "max", "stages",
    "playbook",
}


@dataclass
class Violation:
    """One violation. `where` is a human-readable location, e.g. `stages[deploy].steps`."""

    rule_id: str
    type: str
    severity: str
    message: str
    hint: str = ""
    where: str = ""

    def as_dict(self) -> Dict[str, str]:
        return {
            "rule_id": self.rule_id,
            "type": self.type,
            "severity": self.severity,
            "message": self.message,
            "hint": self.hint,
            "where": self.where,
        }


@dataclass
class Report:
    """One check result. `blocked` is decided by the caller according to enforcement; this
    only reports facts."""

    violations: List[Violation] = field(default_factory=list)

    @property
    def errors(self) -> List[Violation]:
        return [v for v in self.violations if v.severity == "error"]

    @property
    def warns(self) -> List[Violation]:
        return [v for v in self.violations if v.severity == "warn"]

    @property
    def compliant(self) -> bool:
        return not self.violations


# ------------------------------------------------------------------ matching semantics


def _as_list(value: Any) -> List[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value] if value.strip() else []
    if isinstance(value, (list, tuple)):
        return [str(v).strip() for v in value if str(v).strip()]
    return []


def _match_text(value: str, pattern: str, mode: str = "exact") -> bool:
    """`match: exact` (default, case sensitive) / `match: regex` (re.search)."""
    if not pattern:
        return True
    if mode == "regex":
        try:
            _check_regex_safe(pattern)
            return re.search(pattern, value[:10000]) is not None
        except (re.error, ValueError):
            return False
    if mode == "contains":
        return pattern in value
    return value == pattern


def _module_names(step: Step) -> List[str]:
    """The module names a step will actually execute.

    A single module / playbook shorthand, or a multi-task combination; a playbook is recorded
    as `playbook:<name>` so a rule can constrain "must use a playbook, not an ad-hoc command"
    on its own.
    """
    out: List[str] = []
    if step.module:
        out.append(step.module)
    if step.playbook:
        out.append(f"playbook:{step.playbook}")
    for t in (step.tasks or []):
        if t.module:
            out.append(t.module)
        elif t.playbook:
            out.append(f"playbook:{t.playbook}")
    return out


def _step_trigger(step: Step, wf: Workflow) -> str:
    """Trigger as seen by a rule: **an explicit declaration wins, an undeclared one counts as
    auto**.

    Shares `schema.resolve_trigger` with the engine, so "policy says this is a gate" and "the
    engine will stop here" are the same answer. Before, the engine read an absent trigger as
    manual (compensated by an auto-approve flag), which made `require_step(trigger=manual)`
    satisfiable by a declaration the run would skip.
    """
    return resolve_trigger(step.trigger, wf.trigger)


def _all_steps(wf: Workflow) -> Iterable[Tuple[str, Step]]:
    for stage in wf.stages:
        for step in stage.steps:
            yield stage.name, step


# ------------------------------------------------------------------ single rules


def _check_require_stage(wf: Workflow, rule: Dict[str, Any]) -> List[Violation]:
    pattern = str(rule.get("name") or "")
    mode = str(rule.get("match") or "exact")
    hits = [s for s in wf.stages if _match_text(s.name, pattern, mode)]
    lo = int(rule.get("min", 1) or 1)
    hi = int(rule["max"]) if rule.get("max") is not None else None
    if lo <= len(hits) and (hi is None or len(hits) <= hi):
        return []
    return [_v(rule, f"Missing required stage: {pattern}" if not hits
               else f"stage {pattern} appears {len(hits)} times, expected {_range_text(lo, hi)}",
               hint=f"Add - name: {pattern} under stages", where="stages")]


def _check_allow_stages(wf: Workflow, rule: Dict[str, Any]) -> List[Violation]:
    names = _as_list(rule.get("names"))
    if not names:
        # lint rejects an empty list; at runtime treat it as "no restriction" so we do not
        # report everything as a violation
        return []
    mode = str(rule.get("match") or "exact")
    extra = [s.name for s in wf.stages
             if not any(_match_text(s.name, n, mode) for n in names)]
    if not extra:
        return []
    return [_v(rule, "Stages outside the policy: " + ", ".join(extra),
               hint="Allowed stages: " + ", ".join(names), where="stages")]


def _check_require_step(wf: Workflow, rule: Dict[str, Any]) -> List[Violation]:
    stage_name = str(rule.get("stage") or "")
    stage = next((s for s in wf.stages if s.name == stage_name), None)
    if stage is None:
        return [_v(rule, f"Missing stage: {stage_name}, cannot check its steps",
                   hint=f"Add stage {stage_name} first", where="stages")]

    want_name = str(rule.get("name") or "")
    want_module = str(rule.get("module") or "")
    want_trigger = str(rule.get("trigger") or "")
    mode = str(rule.get("match") or "exact")

    def ok(step: Step) -> bool:
        if want_name and not _match_text(step.name, want_name, mode):
            return False
        if want_module and not any(_match_text(m, want_module, mode)
                                   for m in _module_names(step)):
            return False
        if want_trigger and _step_trigger(step, wf) != want_trigger:
            return False
        return True

    hits = [s for s in stage.steps if ok(s)]
    lo = int(rule.get("min", 1) or 1)
    hi = int(rule["max"]) if rule.get("max") is not None else None
    if lo <= len(hits) and (hi is None or len(hits) <= hi):
        return []

    what = _describe_step(want_name, want_module, want_trigger)
    return [_v(rule, f"stage {stage_name} is missing a required step ({what})",
               hint=f"Add a matching step under the steps of stage {stage_name}",
               where=f"stages[{stage_name}].steps")]


def _check_require_module(wf: Workflow, rule: Dict[str, Any]) -> List[Violation]:
    module = str(rule.get("module") or "")
    stage_name = str(rule.get("stage") or "")
    mode = str(rule.get("match") or "exact")
    count = 0
    for st_name, step in _all_steps(wf):
        if stage_name and st_name != stage_name:
            continue
        if any(_match_text(m, module, mode) for m in _module_names(step)):
            count += 1
    lo = int(rule.get("min", 1) or 1)
    hi = int(rule["max"]) if rule.get("max") is not None else None
    if lo <= count and (hi is None or count <= hi):
        return []
    place = f" in stage {stage_name}" if stage_name else ""
    # "Missing" is only true below the lower bound; above it the fix is to remove steps
    too_few = count < lo
    return [_v(rule,
               f"module {module} appears {count} times{place}, "
               f"expected {_range_text(lo, hi)}",
               hint=(f"Add a step with module: {module}" if too_few
                     else f"Remove {count - hi} step(s) using module: {module}"),
               where=f"stages[{stage_name}].steps" if stage_name else "stages")]


def _check_forbid_module(wf: Workflow, rule: Dict[str, Any]) -> List[Violation]:
    module = str(rule.get("module") or "")
    stage_name = str(rule.get("stage") or "")
    mode = str(rule.get("match") or "exact")
    hits: List[str] = []
    for st_name, step in _all_steps(wf):
        if stage_name and st_name != stage_name:
            continue
        if any(_match_text(m, module, mode) for m in _module_names(step)):
            hits.append(f"{st_name}/{step.name}")
    if not hits:
        return []
    return [_v(rule, f"Forbidden module: {module} (used in " + ", ".join(hits) + ")",
               hint="Replace these steps with a supported module, or move them to another "
                    "workflow",
               where=", ".join(f"stages[{h}]" for h in hits))]


def _check_require_order(wf: Workflow, rule: Dict[str, Any]) -> List[Violation]:
    order = _as_list(rule.get("stages") or rule.get("names"))
    if len(order) < 2:
        return []
    positions: List[int] = []
    names = [s.name for s in wf.stages]
    cursor = 0
    for want in order:
        try:
            idx = names.index(want, cursor)
        except ValueError:
            missing = [n for n in order if n not in names]
            return [_v(rule, "Stage order does not match: " + " → ".join(order)
                       + (f" (missing {', '.join(missing)})" if missing else ""),
                       hint="Adjust the declaration order of stages",
                       where="stages")]
        positions.append(idx)
        cursor = idx + 1
    return []


def _check_require_var(wf: Workflow, rule: Dict[str, Any]) -> List[Violation]:
    names = _as_list(rule.get("names"))
    missing = [n for n in names if n not in (wf.vars or {})]
    if not missing:
        return []
    return [_v(rule, "Missing required variables: " + ", ".join(missing),
               hint="Add a default value under vars (even if empty)", where="vars")]


_CHECKS = {
    "require_stage": _check_require_stage,
    "allow_stages": _check_allow_stages,
    "require_step": _check_require_step,
    "require_module": _check_require_module,
    "forbid_module": _check_forbid_module,
    "require_order": _check_require_order,
    "require_var": _check_require_var,
}


def _v(rule: Dict[str, Any], message: str, *, hint: str = "", where: str = "") -> Violation:
    return Violation(
        rule_id=str(rule.get("id") or rule.get("type") or "rule"),
        type=str(rule.get("type") or ""),
        severity=str(rule.get("severity") or "error"),
        # A message written on the rule itself wins: the administrator is the one who knows how
        # this policy should be phrased
        message=str(rule.get("message") or message),
        hint=str(rule.get("hint") or hint),
        where=where,
    )


def _range_text(lo: int, hi: Optional[int]) -> str:
    if hi is None:
        return f"at least {lo} times"
    if lo == hi:
        return f"exactly {lo} times"
    return f"{lo}~{hi} times"


def _describe_step(name: str, module: str, trigger: str) -> str:
    parts = []
    if trigger:
        parts.append("manual approval" if trigger == "manual" else "automatic step")
    if module:
        parts.append(f"module={module}")
    if name:
        parts.append(f"named {name}")
    return ", ".join(parts) if parts else "step"


# ------------------------------------------------------------------ entry points


def evaluate(wf: Workflow, rules: Sequence[Dict[str, Any]]) -> Report:
    """Evaluate in declaration order and return all violations.

    An exception inside a single rule does **not** abort the check: it becomes a "rule is
    invalid" violation and the remaining rules still run. Otherwise one bad regex could make
    the whole report a 500 and the administrator would see nothing about where the problem is.
    """
    out: List[Violation] = []
    for i, rule in enumerate(rules or []):
        if not isinstance(rule, dict):
            continue
        rtype = str(rule.get("type") or "")
        fn = _CHECKS.get(rtype)
        if fn is None:
            out.append(Violation(
                rule_id=str(rule.get("id") or f"r{i + 1}"), type=rtype,
                severity="error", message=f"Unknown rule type: {rtype}",
                hint="Check the type spelling in the template"))
            continue
        try:
            out.extend(fn(wf, rule))
        except Exception as exc:  # noqa: BLE001 -- a broken rule must not crash the whole check
            out.append(Violation(
                rule_id=str(rule.get("id") or f"r{i + 1}"), type=rtype,
                severity="error",
                message=f"Rule could not be executed: {exc}",
                hint="The rule is misconfigured, fix it and save again"))
    return Report(out)


# ------------------------------------------------------------------ lint before save


def lint_rules(rules: Any) -> List[str]:
    """Check the rules themselves before saving the template. Returns a list of errors (empty
    = passed).

    Better to stop it here than to let one mistyped rule go live and mark every release as
    violating -- in that case the user's first reaction is "the system is broken", not "the
    administrator wrote the rule wrong".
    """
    if rules is None:
        return []
    if not isinstance(rules, list):
        return ["rules must be an array"]

    errors: List[str] = []
    seen: set = set()
    for i, rule in enumerate(rules):
        tag = f"rules[{i}]"
        if not isinstance(rule, dict):
            errors.append(f"{tag} must be an object")
            continue

        extra = set(rule) - _ALLOWED_KEYS
        if extra:
            errors.append(f"{tag} contains unknown fields: {sorted(extra)}")

        rid = str(rule.get("id") or "").strip()
        if not rid:
            errors.append(f"{tag} is missing id")
        elif rid in seen:
            errors.append(f"{tag} has a duplicate id: {rid}")
        seen.add(rid)

        rtype = str(rule.get("type") or "")
        if rtype not in RULE_TYPES:
            errors.append(f"{tag} has an invalid type: {rtype!r} "
                          f"(allowed: {' / '.join(RULE_TYPES)})")
            continue

        sev = str(rule.get("severity") or "error")
        if sev not in SEVERITIES:
            errors.append(f"{tag} severity must be error or warn")

        mode = str(rule.get("match") or "exact")
        if mode not in ("exact", "regex", "contains"):
            errors.append(f"{tag} match must be exact / regex / contains")
        elif mode == "regex":
            for key in ("name", "module"):
                pat = rule.get(key)
                if isinstance(pat, str) and pat:
                    try:
                        re.compile(pat)
                        _check_regex_safe(pat)
                    except re.error as exc:
                        errors.append(f"{tag} {key} is not a valid regex: {exc}")
                    except ValueError as exc:
                        errors.append(f"{tag} {key} is not a safe regex: {exc}")

        for key in ("min", "max"):
            if rule.get(key) is not None:
                try:
                    n = int(rule[key])
                    if n < 0:
                        errors.append(f"{tag} {key} cannot be negative")
                except (TypeError, ValueError):
                    errors.append(f"{tag} {key} must be an integer")

        if rtype == "require_stage" and not str(rule.get("name") or "").strip():
            errors.append(f"{tag} (require_stage) requires name")
        if rtype == "allow_stages" and not _as_list(rule.get("names")):
            errors.append(f"{tag} (allow_stages) requires a non-empty names")
        if rtype == "require_step":
            if not str(rule.get("stage") or "").strip():
                errors.append(f"{tag} (require_step) requires stage")
            if not any(str(rule.get(k) or "").strip()
                       for k in ("name", "module", "trigger")):
                errors.append(f"{tag} (require_step) requires at least one of "
                              f"name / module / trigger")
            trig = str(rule.get("trigger") or "")
            if trig and trig not in ("auto", "manual"):
                errors.append(f"{tag} trigger must be auto or manual")
        if rtype in ("require_module", "forbid_module") \
                and not str(rule.get("module") or "").strip():
            errors.append(f"{tag} ({rtype}) requires module")
        if rtype == "require_order" and len(_as_list(rule.get("stages"))) < 2:
            errors.append(f"{tag} (require_order) requires at least two stages")
        if rtype == "require_var" and not _as_list(rule.get("names")):
            errors.append(f"{tag} (require_var) requires a non-empty names")
    return errors
