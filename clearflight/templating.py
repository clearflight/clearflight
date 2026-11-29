"""Jinja2 rendering: variable substitution for fields such as args / when / artifacts.

Deliberately independent of ansible's Templar, so behavior is identical in environments without
ansible (using the built-in executor). Adds the ansible-style filters commonly used in CI.

Undefined variables are an error, not an empty string. A silent `""` turns into "the value I
passed is not arriving" and costs a debugging session; the message names the closest keys so
the typo is visible at the point of failure. `| default('')` is the explicit way to say
"empty is intended".
"""
from __future__ import annotations

import json
import os
import re
import shlex
from typing import Any, Dict, Iterable, List, Optional, Sequence

from jinja2 import ChainableUndefined
from jinja2.sandbox import SandboxedEnvironment


class UndefinedVariableError(ValueError):
    """A template (or a `when`) referenced a name that is not in the variable table."""

    def __init__(self, name: str, candidates: Sequence[str] = ()) -> None:
        self.name = name
        self.candidates = list(candidates)
        msg = f"Undefined variable `{name}`"
        if self.candidates:
            msg += "; did you mean " + " / ".join(f"`{c}`" for c in self.candidates) + "? "
        else:
            msg += ". "
        msg += ("Declare it under vars, pass it as a launch param, or register it in an "
                "earlier step; write `| default('')` when empty is intended.")
        super().__init__(msg)


class Undefined(ChainableUndefined):
    """Placeholder for a missing name.

    Chainable (`a.b.c` and `| default()`) but loud the moment it is actually consumed: turning
    it into a string, iterating it, or taking its length raises. Boolean use stays falsy, so
    `{% if optional %}` and `{{ 'x' if flag else 'y' }}` keep working without a definition.
    """

    __slots__ = ()

    def _name(self) -> str:
        name = getattr(self, "_undefined_name", None)
        return str(name) if name else "?"

    def __str__(self) -> str:
        raise UndefinedVariableError(self._name())

    def __iter__(self):
        raise UndefinedVariableError(self._name())

    def __len__(self) -> int:
        raise UndefinedVariableError(self._name())


ENV = SandboxedEnvironment(undefined=Undefined, autoescape=False)


def _distance(a: str, b: str, cap: int = 3) -> int:
    """Levenshtein distance, cut off at `cap` (only used to rank typo suggestions)."""
    if abs(len(a) - len(b)) > cap:
        return cap + 1
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return min(prev[-1], cap + 1)


def suggest_names(name: str, ctx: Dict[str, Any], limit: int = 5) -> List[str]:
    """Closest keys to `name` among the template context (top level + one level of nesting).

    Nested keys matter because `{{ inputs.build.tag }}` failing on `tag` is as much a typo as
    a top-level one; the candidate list would otherwise be empty and the message useless.
    """
    name = str(name or "")
    if not name:
        return []
    low = name.lower()
    pool: List[str] = []
    seen: set = set()
    for key, value in ctx.items():
        if str(key).startswith("_"):
            continue
        candidates: Iterable[Any] = (key,)
        if isinstance(value, dict):
            candidates = (key, *value.keys())
        for cand in candidates:
            text = str(cand)
            if text in seen:
                continue
            seen.add(text)
            pool.append(text)
    scored: List[tuple] = []
    for cand in pool:
        if cand == name:
            continue
        dist = _distance(low, cand.lower())
        if dist <= 2 or (len(name) >= 4 and low in cand.lower()):
            scored.append((dist, len(cand), cand))
    scored.sort()
    return [cand for _, _, cand in scored[:limit]]


# ---------------------------------------------------------------- filters


def _ternary(value: Any, true_val: Any, false_val: Any, none_val: Any = None) -> Any:
    if value is None and none_val is not None:
        return none_val
    return true_val if value else false_val


def _to_bool(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on", "y", "t")
    return bool(value)


def _to_json(value: Any, **kw) -> str:
    return json.dumps(value, ensure_ascii=False, default=str, **kw)


def _from_json(value: Any) -> Any:
    if isinstance(value, (dict, list)):
        return value
    return json.loads(value)


def _regex_replace(value: str, pattern: str, replacement: str = "", **kw) -> str:
    import re

    return re.sub(pattern, replacement, str(value), **kw)


def _basename(value: str) -> str:
    return os.path.basename(str(value))


def _dirname(value: str) -> str:
    return os.path.dirname(str(value))


ENV.filters.update(
    {
        "ternary": _ternary,
        "bool": _to_bool,
        "to_json": _to_json,
        "from_json": _from_json,
        "regex_replace": _regex_replace,
        "quote": shlex.quote,
        "basename": _basename,
        "dirname": _dirname,
    }
)
ENV.tests["defined"] = lambda v: not isinstance(v, Undefined) and v is not None
ENV.tests["undefined"] = lambda v: isinstance(v, Undefined) or v is None
ENV.tests["success"] = lambda v: not isinstance(v, Undefined) and str(v) == "success"


# ---------------------------------------------------------------- API


def is_template(value: Any) -> bool:
    return isinstance(value, str) and ("{{" in value or "{%" in value)


def iter_strings(value: Any) -> Iterable[str]:
    """Every string inside a value, recursively (dict keys included, they may be templates)."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for k, v in value.items():
            yield from iter_strings(k)
            yield from iter_strings(v)
    elif isinstance(value, (list, tuple, set)):
        for item in value:
            yield from iter_strings(item)


#: Names that used to mean something else / are being replaced. Kept here so the engine's
#: deprecation warning and the docs cannot drift apart.
RENAMED_CTX = {"ctx.env": "ctx.run"}


def deprecated_refs(*values: Any) -> List[str]:
    """Which renamed `ctx.*` names appear in these (possibly nested) template values.

    Only the *source text* is inspected, so this costs nothing at render time and can run
    before the step starts — the warning is emitted even when the step later fails.
    """
    found: List[str] = []
    for text in iter_strings(values):
        if not is_template(text):
            continue
        for old in RENAMED_CTX:
            if old in text and old not in found:
                found.append(old)
    return found


def render_value(value: Any, ctx: Dict[str, Any]) -> Any:
    """Render a string as a template recursively; non-strings are returned as is (dict/list
    members are processed recursively).

    Supports variables that reference variables (a var value may itself be a template), up to
    3 extra levels of rendering.

    An undefined name raises `UndefinedVariableError` with the closest matching keys attached —
    the exception is caught once, here, because only this layer holds the full context needed
    to suggest alternatives.
    """
    if isinstance(value, str):
        if not is_template(value):
            return value
        out: Any = _resolve_scalar(_render(value, ctx))
        for _ in range(3):
            if not (isinstance(out, str) and is_template(out)):
                break
            nxt = _resolve_scalar(_render(out, ctx))
            if nxt == out:
                break
            out = nxt
        return out
    if isinstance(value, dict):
        return {k: render_value(v, ctx) for k, v in value.items()}
    if isinstance(value, list):
        return [render_value(v, ctx) for v in value]
    return value


def _render(template: str, ctx: Dict[str, Any]) -> str:
    try:
        return ENV.from_string(template).render(**ctx)
    except UndefinedVariableError as exc:
        raise UndefinedVariableError(exc.name, suggest_names(exc.name, ctx)) from None


def _resolve_scalar(rendered: str) -> Any:
    """If the rendered result is a plain scalar literal (true/number/None), convert it to the
    matching Python type."""
    text = rendered.strip()
    low = text.lower()
    if low in ("true", "false"):
        return low == "true"
    if low in ("none", "null"):
        return None
    try:
        return int(text)
    except ValueError:
        pass
    try:
        return float(text)
    except ValueError:
        pass
    # An empty render stays an empty string: `| default('')` is the explicit way to ask for it,
    # and returning None here would turn that request into a different value than it says.
    return rendered


def render_condition(expr: str, ctx: Dict[str, Any]) -> bool:
    """Evaluate a when expression.

    `when` takes a plain expression, never a template: the value is rendered first and then
    compiled, so `when: "{{ flag }}"` turns a boolean into the string `"false"`, which then
    compiles as an undefined name and evaluates falsy. Same text, opposite meaning — reject it
    up front and show the working form.

    Supports CI-style functions such as `always()` / `success()` / `failed()`.
    """
    if expr is None:
        return True
    expr = expr.strip()
    if not expr:
        return True
    if "{{" in expr or "{%" in expr:
        plain = _strip_template(expr)
        raise ValueError(
            "`when` must be a plain expression, not a template: write "
            f"`when: \"{plain}\"` instead of `when: \"{expr}\"`. The braces render the value "
            "to text first, so a false value becomes the string \"false\" and stops being a "
            "boolean."
        )
    rendered = ENV.from_string(expr).render(**ctx).strip()
    scope = dict(ctx)
    scope.setdefault("always", lambda: True)
    scope.setdefault("success", lambda: True)
    scope.setdefault("failed", lambda: False)
    scope.setdefault("skipped", lambda: False)
    try:
        result = ENV.compile_expression(rendered)(**scope)
    except UndefinedVariableError as exc:
        raise UndefinedVariableError(exc.name, suggest_names(exc.name, ctx)) from None
    except Exception as exc:
        raise ValueError(f"Failed to evaluate when expression `{expr}`: {exc}") from exc
    return _to_bool(result)


def _strip_template(expr: str) -> str:
    """The `when` body a user meant to write: braces removed, surroundings kept."""
    whole = re.fullmatch(r"\s*\{\{\s*(.+?)\s*\}\}\s*", expr, re.S)
    if whole:
        return whole.group(1).strip()
    return re.sub(r"\{\{\s*(.+?)\s*\}\}", r"\1", expr).strip()


def render_args(args: Any, ctx: Dict[str, Any]) -> Dict[str, Any]:
    """Render a step's args into a dict.

    - dict: render value by value
    - str : parse as an ansible-style `k=v k=v` string or a bare command
    """
    if args is None:
        return {}
    if isinstance(args, dict):
        return {k: render_value(v, ctx) for k, v in args.items()}
    if isinstance(args, str):
        return parse_kv(render_value(args, ctx))
    raise ValueError(f"Unsupported args type: {type(args)}")


def parse_kv(text: str) -> Dict[str, Any]:
    """Parse `a=1 b='x y'` or a bare command into {'_raw_params': ...}."""
    text = text.strip()
    if not text:
        return {}
    if "=" not in text.split(" ")[0]:
        # bare command, equivalent to ansible's free-form parameter
        return {"_raw_params": text}
    try:
        parts = shlex.split(text)
    except ValueError:
        parts = text.split()
    out: Dict[str, Any] = {}
    for p in parts:
        if "=" in p:
            k, v = p.split("=", 1)
            out[k.strip()] = _resolve_scalar(v)
        else:
            out.setdefault("_raw_params", "")
            out["_raw_params"] = (out["_raw_params"] + " " + p).strip()
    return out


# free-form modules: the command line itself is the argument, other options are appended as k=v
FREE_FORM_MODULES = {"command", "shell", "raw", "script", "ansible.builtin.command",
                     "ansible.builtin.shell", "ansible.legacy.command", "ansible.legacy.shell"}
FREE_FORM_KEYS = ("_raw_params", "cmd", "command", "free_form")


def to_module_args(args: Dict[str, Any], module: Optional[str] = None) -> str:
    """dict -> argument string for ansible ad-hoc.

    Free-form modules (command/shell/...) emit `<command> k=v`, other modules emit `k=v k=v`.
    """
    if not args:
        return ""
    if set(args.keys()) == {"_raw_params"}:
        return str(args["_raw_params"])

    name = str(module or "").split(".")[-1]
    if name in {"command", "shell", "raw", "script"}:
        cmd = None
        for k in FREE_FORM_KEYS:
            if k in args and args[k] is not None:
                cmd = args[k]
                break
        if cmd is not None:
            rest = {k: v for k, v in args.items() if k not in FREE_FORM_KEYS}
            parts = [str(cmd)]
            for k, v in rest.items():
                if isinstance(v, bool):
                    parts.append(f"{k}={str(v).lower()}")
                elif v is None:
                    continue
                else:
                    parts.append(f"{k}={shlex.quote(str(v))}")
            return " ".join(parts)

    out: List[str] = []
    for k, v in args.items():
        if k == "_raw_params":
            out.insert(0, str(v))
            continue
        if isinstance(v, (dict, list)):
            out.append(f"{k}={shlex.quote(json.dumps(v, ensure_ascii=False))}")
        elif isinstance(v, bool):
            out.append(f"{k}={str(v).lower()}")
        elif v is None:
            continue
        else:
            out.append(f"{k}={shlex.quote(str(v))}")
    return " ".join(out)
