"""Per-step context bundle for programmable steps (`clearflight_python_script`).

A Python step is not a standalone script: it runs at a specific point of a specific run. This
module writes the snapshot it is allowed to see — variables, launch parameters, results of the
steps before it, form inputs, run identity — into a small directory next to the run:

    <run_dir>/script-context/<stage>-<step>-<rand>/
        context.json        # 0644, already masked: no credential plaintext, ever
        credentials.json    # 0600, only the credentials the step declares, removed with the run
        _clearflight_sdk.py  # `import clearflight`
        _clearflight_guard.py  # audit-hook policy
        launcher.py         # trusted entry point

Why a directory instead of environment variables: the context is structured and can be large
(step outputs include stdout), and anything in the environment of a demoted process is readable
by every other process of the same user. A 0600 file next to the run is the smallest surface
that still keeps `ps e` clean.

Why the context is masked *here* rather than in the SDK: masking at the producer means a field
that is a secret at launch time cannot reappear by accident when a script prints the whole
context, so the guarantee does not depend on the SDK being used correctly.
"""
from __future__ import annotations

import json
import os
import shutil
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from . import redact
from .core import hostenv
from .core.config import Settings
from .core.logging import get_logger
from .schema import Stage, Step, Workflow

_log = get_logger("clearflight.script_context")

#: Bumped when the JSON shape changes; scripts can check `clearflight.context["schema"]`.
SCHEMA_VERSION = 1

_RUNTIME_DIR = Path(__file__).with_name("runtime")
_RUNTIME_FILES = ("launcher.py", "_clearflight_sdk.py", "_clearflight_guard.py")

_DIR_MODE = 0o755
_CONTEXT_MODE = 0o644
_SECRET_MODE = 0o600


@dataclass
class Bundle:
    """Where the files for one step live and which variables point at them."""

    dir: Path
    context_file: Path
    credentials_file: Optional[Path] = None
    credentials: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    owner: Optional[Tuple[str, str]] = None
    #: Directories the module mounts read-only (service code + Python installation). Passed as
    #: newline-separated paths; the module filters out anything containing the workspace.
    protect_paths: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)

    def env(self) -> Dict[str, str]:
        """Environment handed to the module process (never to the user's script)."""
        out = {
            "CLEARFLIGHT_CONTEXT_DIR": str(self.dir),
            "CLEARFLIGHT_CONTEXT_FILE": str(self.context_file),
        }
        if self.credentials:
            out["CLEARFLIGHT_CREDENTIALS_FILE"] = str(self.credentials_file)
        if self.protect_paths:
            out["CLEARFLIGHT_PROTECT_PATHS"] = "\n".join(self.protect_paths)
        return out

    def refresh(self) -> None:
        """(Re)write the plaintext credential file just before a task starts.

        The module deletes the file as soon as it has read it, so the window in which plaintext
        exists on disk is "between two task launches", not "for the whole run". It is rewritten
        per task and per retry, which is also why an aborted step leaves nothing behind.
        """
        if not self.credentials or self.credentials_file is None:
            return
        _write(self.credentials_file, self.credentials, _SECRET_MODE)
        if self.owner and self.owner[0]:
            try:
                hostenv.chown(self.credentials_file, user=self.owner[0],
                              group=self.owner[1] or None)
            except (OSError, LookupError):
                pass

    def drop_credentials(self) -> None:
        """Remove the plaintext credential file (called after the step's attempts finish)."""
        if self.credentials_file is None:
            return
        try:
            os.unlink(self.credentials_file)
        except OSError:
            pass

    def cleanup(self) -> None:
        self.drop_credentials()
        shutil.rmtree(self.dir, ignore_errors=True)


def _slug(value: str) -> str:
    out = "".join(c if c.isalnum() or c in "._-" else "_" for c in str(value or ""))
    return (out or "x")[:32]


def _service_paths(settings: Settings) -> List[str]:
    """Directories that must stay read-only for a script: the service's own code.

    A step that could rewrite `clearflight/engine.py` or a module file would change what every later run
    does, which is a far bigger deal than a wrong artifact. The data directory is deliberately
    not included — the workspace lives there.
    """
    root = Path(getattr(settings, "root", "."))
    out: List[str] = []
    # Derived from this file's own location rather than hardcoded: the package was renamed once
    # (af -> clearflight) and a stale literal here would silently stop protecting the service code.
    package_dir = Path(__file__).resolve().parent.name
    for name in (package_dir, "modules", "web"):
        path = root / name
        if path.is_dir():
            out.append(str(path))
    # Files, not directories: the credential key must not be rewritten by a script. It lives
    # next to the workspace, which is exactly why it needs its own entry. (The database is a
    # PostgreSQL server now, not a file under the data dir.)
    key_path = getattr(settings, "secret_key_path", None)
    if key_path is not None and Path(key_path).is_file():
        out.append(str(key_path))
    return out


def _write(path: Path, payload: Any, mode: int) -> None:
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(str(tmp), os.O_CREAT | os.O_WRONLY | os.O_TRUNC, mode)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, default=str)
        os.replace(tmp, path)
    finally:
        try:
            os.chmod(path, mode)
        except OSError:
            pass


def _copy_runtime(dest: Path) -> None:
    for name in _RUNTIME_FILES:
        src = _RUNTIME_DIR / name
        target = dest / name
        shutil.copyfile(src, target)
        os.chmod(target, 0o644)


def build_payload(*, run_id: str, workflow: Optional[Workflow], stage: Stage, step: Step,
                  workspace: Path, view: Dict[str, Any], params: Dict[str, Any],
                  application_id: str = "", user: str = "",
                  inputs: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Assemble the dict written to `context.json` (before masking)."""
    env_view = dict(view.get("env") or {})
    return {
        "schema": SCHEMA_VERSION,
        "generated_at": datetime.now().astimezone().isoformat(),
        "run": {
            "id": run_id,
            "application_id": application_id or str(env_view.get("application_id") or ""),
            "user": user or str(env_view.get("user") or ""),
        },
        "workflow": {
            "name": getattr(workflow, "name", "") or str(env_view.get("workflow") or ""),
            "path": getattr(workflow, "path", "") or "",
        },
        "stage": {"name": stage.name},
        "step": {"name": step.name, "module": step.module or ""},
        "vars": dict(view.get("vars") or {}),
        "params": dict(params or {}),
        "env": env_view,
        "steps": dict(view.get("steps") or {}),
        "stages": dict(view.get("stages") or {}),
        "inputs": dict(inputs if inputs is not None else (view.get("inputs") or {})),
        "workspace": str(workspace),
    }


def publish(*, settings: Settings, run_id: str, workflow: Optional[Workflow], stage: Stage,
            step: Step, workspace: Path, view: Dict[str, Any], params: Dict[str, Any],
            credentials: Optional[Dict[str, Dict[str, Any]]] = None,
            inputs: Optional[Dict[str, Any]] = None,
            owner: Optional[Tuple[str, str]] = None) -> Bundle:
    """Write the context directory for one step and return the env that points at it."""
    root = settings.run_dir(run_id) / "script-context"
    root.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(root, _DIR_MODE)
    except OSError:
        pass

    dest = root / f"{_slug(stage.name)}-{_slug(step.name)}-{uuid.uuid4().hex[:8]}"
    dest.mkdir(mode=_DIR_MODE, exist_ok=False)
    try:
        os.chmod(dest, _DIR_MODE)
    except OSError:
        pass

    payload = build_payload(run_id=run_id, workflow=workflow, stage=stage, step=step,
                            workspace=workspace, view=view, params=params, inputs=inputs)
    # Masking happens at the producer: a launch parameter that is a secret must not reach a
    # script just because it happens to sit inside `vars`.
    payload = redact.mask_value_in(payload, run_id)
    context_file = dest / "context.json"
    _write(context_file, payload, _CONTEXT_MODE)

    warnings: List[str] = []
    creds_file = dest / "credentials.json" if credentials else None
    if credentials:
        warnings.append(
            f"{len(credentials)} credential(s) were exposed to this step through the ClearFlight "
            f"SDK; the plaintext file lives only between two task launches and is removed with "
            f"the run directory in any case")
        # Written lazily by Bundle.refresh() right before each task: a step that never runs
        # never puts a secret on disk.

    _copy_runtime(dest)
    if owner and owner[0]:
        for path in (root, dest, context_file, *(dest / n for n in _RUNTIME_FILES)):
            if path is None:
                continue
            try:
                hostenv.chown(path, user=owner[0], group=owner[1] or None)
            except (OSError, LookupError):
                pass

    bundle = Bundle(dir=dest, context_file=context_file, credentials_file=creds_file,
                    credentials=dict(credentials or {}), owner=owner, warnings=warnings,
                    protect_paths=_service_paths(settings))
    _log.debug("script context written: %s (credentials=%s)", dest, bool(credentials))
    return bundle


def sweep(settings: Settings, run_id: str) -> None:
    """Remove every bundle of a run (used by run cleanup and by tests)."""
    root = settings.run_dir(run_id) / "script-context"
    if root.exists():
        shutil.rmtree(root, ignore_errors=True)
