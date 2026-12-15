"""ClearFlight script SDK — a script writes ``import clearflight``.

A Python step is not a black box: it runs inside a workflow, so it can read what the workflow
knows (variables, launch parameters, previous step results, form inputs), use the credentials the
step declares, and hand results back to later steps.

    import clearflight

    image = clearflight.var("image_tag", "latest")
    token = clearflight.credential("registry", "password")   # only what step.credentials lists
    with open("build.json", "w") as fh:
        fh.write(f'{{"tag": "{image}"}}')

    clearflight.log(f"built {image} from {clearflight.steps['checkout']['commit']}")
    clearflight.set_output("image", image)
    clearflight.artifact("build.json")

This module is *not* the server package: the launcher registers it in ``sys.modules`` under the
name ``clearflight`` before the script starts, so inside a step the name means "the SDK" and
nothing else. Importing the server package from a script is not possible, by design.

Design rules (they are the reason this file is copied into the run rather than installed):

1. **Read-only view.** Everything here is a snapshot taken when the step started. Mutating the
   dicts does not change the run, so a script cannot rewrite the context of the steps after it.
2. **Credentials are second-class citizens.** Values live in memory only: the file the service
   wrote is unlinked at import time, before the first line of user code runs. Nothing is put in
   the environment, in argv, or in `context.json`.
3. **No magic.** A missing variable raises `ClearFlightError` when you ask for it explicitly
   (`clearflight.var("x")` with no default), and never silently invents a value.
"""
from __future__ import annotations

import json
import os
import sys
import time
import uuid
from pathlib import Path
from typing import Any

#: Bumped when the surface a script can rely on changes. 2 = module renamed to `clearflight`.
__version__ = "2"

#: Filled by `set_output` / `artifact`; the launcher writes them to `CLEARFLIGHT_RESULT_FILE` at exit.
_state = {"outputs": {}, "artifacts": []}

#: Sentinel for "not found" in `input()` slot lookups, so a submitted value of `None` is still
#: distinguishable from "this slot never had the key".
_MISSING = object()


class ClearFlightError(RuntimeError):
    """The script asked for something the run cannot give it (bad variable, unknown credential)."""


class ClearFlightFailed(ClearFlightError):
    """Raise / call `clearflight.fail()` to fail the step with a readable message and no traceback."""

    def __init__(self, message: str, code: int = 1) -> None:
        super().__init__(message)
        self.code = int(code or 1)


# ---------------------------------------------------------------- loading


def _read_json(path: str, default):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return default


def _load_context() -> dict:
    path = os.environ.get("CLEARFLIGHT_CONTEXT_FILE") or ""
    data = _read_json(path, {}) if path else {}
    return data if isinstance(data, dict) else {}


def _load_credentials() -> dict:
    """Read the step's credentials, then drop the channel before user code runs.

    Two channels, in order of preference:

    * `CLEARFLIGHT_CREDENTIALS_FD` -- a pipe handed over by the module. Nothing on disk, so a
      parallel step of the same run cannot find it; that is the point (2.9.3 review 🔴4).
    * `CLEARFLIGHT_CREDENTIALS_FILE` -- fallback for a credential bundle too large for a pipe.
      Unlinked immediately: a script can already read any value through
      `clearflight.credential()`, and a file left behind is one more thing that ends up in a
      backup, an artifact upload or a `find / -name credentials.json`.
    """
    fd_text = (os.environ.get("CLEARFLIGHT_CREDENTIALS_FD") or "").strip()
    if fd_text:
        try:
            fd = int(fd_text)
            with os.fdopen(fd, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    path = os.environ.get("CLEARFLIGHT_CREDENTIALS_FILE") or ""
    data = {}
    if path:
        data = _read_json(path, {})
        try:
            os.unlink(path)
        except OSError:
            pass
    return data if isinstance(data, dict) else {}


_credentials = _load_credentials()
context: dict = _load_context()

run: dict = context.get("run") or {}
workflow: dict = context.get("workflow") or {}
stage: dict = context.get("stage") or {}
step: dict = context.get("step") or {}

#: Input variables of this run: workflow `vars:` plus the parameters chosen at launch.
vars: dict = context.get("vars") or {}
#: Built-in run metadata (run_id, user, workflow, workspace, now, ...).
env: dict = context.get("env") or {}
#: Results of the steps that already finished: ``{step_name: {rc, stdout, status, ...}}``
steps: dict = context.get("steps") or {}
stages: dict = context.get("stages") or {}
#: Values submitted through manual-input gates: ``{step: {...}, "stage/step": {...}}``
inputs: dict = context.get("inputs") or {}
#: Named artifacts collected earlier in this run: ``{stage: {label: [workspace path, ...]}}``
artifacts: dict = context.get("artifacts") or {}
#: Launch parameters (subset of `vars` that the user typed when starting the run).
params: dict = context.get("params") or {}

#: Absolute path of the run workspace — writable, collected as artifacts.
workspace: str = context.get("workspace") or os.environ.get("CLEARFLIGHT_WORKSPACE") or os.getcwd()
#: Shortcuts that scripts reference constantly.
run_id: str = str(run.get("id") or os.environ.get("CLEARFLIGHT_RUN_ID") or "")
step_name: str = str(step.get("name") or "")
stage_name: str = str(stage.get("name") or "")

outputs: dict = _state["outputs"]


# ---------------------------------------------------------------- reading


def var(name: str, default=None):
    """One input variable. Without a default, a missing name raises instead of returning None —
    a typo in a release tag should fail loudly, not deploy `None`."""
    if name in vars:
        return vars[name]
    if default is not None:
        return default
    raise ClearFlightError(f"variable {name!r} is not defined for this run "
                           f"(known: {', '.join(sorted(vars)[:20]) or 'none'})")


def input(key: str, default=None, *, stage: str | None = None, step: str | None = None):
    """A value submitted through a manual-input gate.

    Precedence, highest first:

    1. the gate named by `stage` / `step` (both given, or just `step`);
    2. this step's own submission (`<stage>/<step>`, then the bare `<step>`);
    3. the single other gate in this run that submitted `key` — this is the documented
       cross-step pattern (`clearflight.input("reason")` in a later step). When several gates
       submitted the same key the lookup is ambiguous, so it raises and lists them instead of
       silently picking one.
    """
    def _find(slot: str):
        values = inputs.get(slot)
        if isinstance(values, dict) and key in values:
            return values[key]
        return _MISSING

    if stage or step:
        if stage and step:
            value = _find(f"{stage}/{step}")
        elif step:
            value = _find(step)
        else:
            value = _find(stage)  # pragma: no cover - guarded by the `stage or step` check
        if value is not _MISSING:
            return value
        if default is not None:
            return default
        raise ClearFlightError(f"input {key!r} was not submitted for step {step or stage!r}")

    slot = f"{stage_name}/{step_name}"
    for key_slot in (slot, step_name):
        value = _find(key_slot)
        if value is not _MISSING:
            return value

    # Cross-step: gather the gates that submitted this key, deduplicating the short-name key
    # against its fully-qualified counterpart (the inputs view carries both).
    candidates: dict[str, Any] = {}
    for key_slot in inputs:
        if not (isinstance(inputs[key_slot], dict) and key in inputs[key_slot]):
            continue
        if "/" in key_slot:
            candidates[key_slot] = inputs[key_slot][key]
    for key_slot in inputs:
        if "/" in key_slot or not (isinstance(inputs[key_slot], dict)
                                   and key in inputs[key_slot]):
            continue
        if any(q.endswith("/" + key_slot) for q in candidates):
            continue  # short-name duplicate of an already-seen qualified slot
        candidates[key_slot] = inputs[key_slot][key]

    if len(candidates) == 1:
        return next(iter(candidates.values()))
    if len(candidates) > 1:
        slots = sorted(candidates)
        raise ClearFlightError(
            f"input {key!r} was submitted by several steps ({', '.join(slots)}); "
            f"name the gate with input({key!r}, stage=..., step=...)")
    if default is not None:
        return default
    raise ClearFlightError(f"input {key!r} was not submitted for step {step_name!r}")


def credential(name: str, field=None):
    """Read a credential the step declares in `credentials:`.

    With `field` a single value is returned; without it the whole credential dict. Names are the
    ones bound to *this step* — a script cannot reach a credential the workflow did not hand it.
    """
    if name not in _credentials:
        raise ClearFlightError(
            f"credential {name!r} is not bound to step {step_name!r} "
            f"(bound: {', '.join(sorted(_credentials)) or 'none'}). Add it to the step's "
            f"`credentials:` list")
    values = _credentials[name]
    if field is None:
        return dict(values)
    if field not in values:
        raise ClearFlightError(f"credential {name!r} has no field {field!r} "
                               f"(fields: {', '.join(sorted(values))})")
    return values[field]


def credential_names() -> list:
    """Names the step may use (useful for diagnostics, never the values)."""
    return sorted(_credentials)


def results(name: str, default=None):
    """Shorthand for ``clearflight.steps[name]`` with a readable error when the step never ran."""
    if name in steps:
        return steps[name]
    if default is not None:
        return default
    raise ClearFlightError(f"step {name!r} has no result yet (finished: "
                           f"{', '.join(sorted(steps)) or 'none'})")


# ---------------------------------------------------------------- writing


def set_output(key: str, value) -> None:
    """Publish a value as ``ctx.steps.<step>.outputs.<key>`` for later steps."""
    _state["outputs"][str(key)] = value


def set_outputs(**kwargs) -> None:
    """Publish several outputs at once: ``clearflight.set_outputs(image=tag, digest=sha)``."""
    for key, value in kwargs.items():
        set_output(key, value)


def log(message, level: str = "info") -> None:
    """Write a line to the run log (goes to stdout, so `print` works too)."""
    sys.stdout.write(f"[clearflight:{level}] {message}\n")
    sys.stdout.flush()


def artifact(path) -> str:
    """Record a file produced by the script.

    Collection still follows the step's `artifacts:` patterns — this only documents intent and
    shows the file in the step result, so reviewers do not have to read the whole stdout.
    """
    value = str(path)
    if value not in _state["artifacts"]:
        _state["artifacts"].append(value)
    return value


def _artifact_rel(name: str) -> str:
    raw = str(name or "").strip().replace("\\", "/")
    if not raw or raw.startswith("/") or "\x00" in raw:
        raise ClearFlightError(
            "artifact_path: name must be a path relative to the workspace, "
            "such as 'out/report.json'")
    parts = [p for p in raw.split("/") if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts):
        raise ClearFlightError(
            "artifact_path: name must stay inside the workspace (no '..')")
    return "/".join(parts)


def artifact_path(name: str, timeout: float = 300.0) -> str:
    """Return the absolute path of an artifact produced earlier in this run.

    The file is looked up in the run workspace first — where the producing step wrote it and
    where collection copied it from, so the normal case costs one `stat`. If the workspace no
    longer has it (another node, cleaned workspace, deleted intermediate), the service restores
    it from the artifact store (GCS bucket or local artifacts directory) into the workspace
    and the absolute path is returned. The restored file stays in the workspace and remains
    readable for the rest of the step.

    `name` is the workspace-relative path, the same value `{{ artifacts.<stage>.<label> }}`
    gives and `clearflight.artifacts["<stage>"]["<label>"]` lists.

    Raises `ClearFlightError` when the artifact never existed in this run, when the store has
    no bytes for it, or when the download cannot be served (for example `context: off`).
    """
    rel = _artifact_rel(name)
    ws = Path(workspace)
    candidate = ws / rel
    if candidate.is_file():
        return str(candidate)
    if candidate.exists() and candidate.is_dir():
        raise ClearFlightError(f"artifact {rel!r} is a directory, not a file")

    channel = (os.environ.get("CLEARFLIGHT_ARTIFACT_CHANNEL") or "").strip()
    token = (os.environ.get("CLEARFLIGHT_ARTIFACT_TOKEN") or "").strip()
    if not channel or not token:
        raise ClearFlightError(
            f"artifact {rel!r} is not in the workspace and no artifact download channel is "
            "available for this step (it was created by the service with context enabled)")
    channel_dir = Path(channel)
    if not channel_dir.is_dir():
        raise ClearFlightError(
            f"artifact {rel!r} is not in the workspace and its download channel is gone")

    rid = uuid.uuid4().hex
    req = channel_dir / f"{rid}.req"
    resp = channel_dir / f"{rid}.resp"
    blob = json.dumps({"token": token, "name": rel}, ensure_ascii=False).encode("utf-8")
    fd = os.open(str(req), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(blob)
    answer: dict = {}
    try:
        deadline = time.time() + max(1.0, float(timeout))
        while True:
            if resp.is_file():
                answer = json.loads(resp.read_text(encoding="utf-8"))
                break
            if time.time() > deadline:
                raise ClearFlightError(
                    f"timed out after {timeout:.0f}s waiting for the service to restore "
                    f"artifact {rel!r}")
            time.sleep(0.05)
    finally:
        for path in (req, resp):
            try:
                path.unlink()
            except OSError:
                pass
    if not isinstance(answer, dict) or not answer.get("ok"):
        detail = (answer or {}).get("error") if isinstance(answer, dict) else ""
        raise ClearFlightError(
            f"cannot restore artifact {rel!r}: {detail or 'download failed'}")
    restored = str(answer.get("path") or "")
    if not restored or not os.path.isfile(restored):
        raise ClearFlightError(
            f"the service reported artifact {rel!r} restored but {restored!r} is not a file")
    return restored


def fail(message: str, code: int = 1):
    """Fail the step now, with `message` as the step's message (no traceback noise)."""
    raise ClearFlightFailed(str(message), code)


def as_dict() -> dict:
    """Everything the script can see, for `print(json.dumps(clearflight.as_dict(), indent=2))`."""
    return {
        "run": run, "workflow": workflow, "stage": stage, "step": step,
        "vars": vars, "params": params, "env": env, "steps": steps, "stages": stages,
        "inputs": inputs, "artifacts": artifacts, "workspace": workspace,
        "credentials": credential_names(),
    }
