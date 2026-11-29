#!/usr/bin/env python3
"""Trusted launcher for a Python step.

`clearflight_python_script` runs this file instead of the user's script directly. Everything the script
needs is prepared here, before its first line executes, and everything it produces is collected
afterwards:

1. `clearflight` (the SDK) is put into `sys.modules` — the script just writes
   `import clearflight`. Importing it
   also reads the step's credentials into memory and unlinks the file, *before* any user code
   and before the guard exists (so the guard never has to allow credential-file access).
2. The audit-hook guard is installed with the step's policy, so a refusal happens at the call
   that tries it, not somewhere inside a library.
3. The script runs with `runpy.run_path(..., run_name="__main__")`, so `__name__`, `__file__`
   and `if __name__ == "__main__":` behave exactly as with `python script.py`.
4. Outputs / artifacts / the failure message are written to `CLEARFLIGHT_RESULT_FILE` (inside the
   workspace, so the guard allows it) for the module to merge into the step result.

The script's own directory is **appended** to `sys.path` (not prepended): a repository must be
able to import its own modules, but must not be able to shadow `clearflight`, `guard` or the standard
library with a file of the same name.
"""
from __future__ import annotations

import json
import os
import runpy
import sys
import traceback

_HERE = os.path.dirname(os.path.abspath(__file__))


def _write_result(failed: bool, message: str = "", code: int = 0) -> None:
    try:
        import _clearflight_sdk as sdk

        payload = {
            "failed": bool(failed),
            "message": str(message or ""),
            "code": int(code or 0),
            "outputs": dict(sdk._state.get("outputs") or {}),
            "artifacts": list(sdk._state.get("artifacts") or []),
        }
        blob = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
    except Exception:  # pragma: no cover - a result file must never mask the real error
        return

    # Preferred channel: an inherited pipe. A file in the shared run workspace is readable and
    # rewritable by a *parallel* step of the same run (same uid, listable directory), so the
    # module would merge somebody else's outputs and failure message (2.9.3 review 🔴4).
    fd_text = (os.environ.get("CLEARFLIGHT_RESULT_FD") or "").strip()
    if fd_text:
        try:
            fd = int(fd_text)
            view = memoryview(blob)
            while view:
                written = os.write(fd, view)
                view = view[written:]
            os.close(fd)
        except Exception:  # pragma: no cover - the module reports "no result" instead
            pass
        return

    path = os.environ.get("CLEARFLIGHT_RESULT_FILE") or ""
    if not path:
        return
    try:
        tmp = f"{path}.tmp"
        with open(tmp, "wb") as fh:
            fh.write(blob)
        os.replace(tmp, path)
    except Exception:  # pragma: no cover - a result file must never mask the real error
        pass


def _report(message: str, code: int = 1) -> int:
    sys.stdout.flush()
    sys.stderr.write(str(message).rstrip() + "\n")
    sys.stderr.flush()
    _write_result(True, message, code)
    return int(code)


def main() -> int:
    if len(sys.argv) < 2:
        return _report("clearflight launcher: no script given", 2)
    script = sys.argv[1]
    if not os.path.isfile(script):
        return _report(f"clearflight launcher: script not found: {script}", 2)

    sys.argv = [script, *sys.argv[2:]]
    sys.dont_write_bytecode = True
    if _HERE not in sys.path:
        sys.path.insert(0, _HERE)

    import _clearflight_sdk as sdk          # noqa: E402  (same directory)
    sys.modules["clearflight"] = sdk

    try:
        import _clearflight_guard as guard_mod  # noqa: E402

        policy = json.loads(os.environ.get("CLEARFLIGHT_GUARD_POLICY") or "{}")
        guard_mod.Guard(
            write_roots=policy.get("write_roots") or [],
            allow_subprocess=bool(policy.get("allow_subprocess")),
            allow_network=bool(policy.get("allow_network")),
            allow_native=bool(policy.get("allow_native")),
        ).install()
    except Exception as exc:  # pragma: no cover - the module fails earlier on a broken policy
        return _report(f"clearflight launcher: cannot install the guard: {exc}", 2)

    # Only now is the script's directory on the path (see module docstring for why it is last)
    script_dir = os.path.dirname(os.path.abspath(script))
    if script_dir not in sys.path:
        sys.path.append(script_dir)

    status = 0
    try:
        runpy.run_path(script, run_name="__main__")
    except SystemExit as exc:
        code = exc.code
        if code is None:
            code = 0
        elif not isinstance(code, int):
            sys.stderr.write(f"{code}\n")
            code = 1
        status = int(code)
        if status:
            _write_result(True, f"the script exited with code {status}", status)
        else:
            _write_result(False)
    except sdk.ClearFlightFailed as exc:
        status = _report(str(exc), exc.code)
    except KeyboardInterrupt:
        status = _report("the script was interrupted", 130)
    except BaseException as exc:  # noqa: BLE001 - user code can raise anything
        traceback.print_exc()
        _write_result(True, f"{type(exc).__name__}: {exc}", 1)
        status = 1
    else:
        # A script that simply returns has produced its outputs; without this the result file is
        # never written and every output silently disappears
        _write_result(False)

    sys.stdout.flush()
    sys.stderr.flush()
    return status


if __name__ == "__main__":
    raise SystemExit(main())
