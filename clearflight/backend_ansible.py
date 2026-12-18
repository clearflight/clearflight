"""ansible-runner backend: run a single module in ad-hoc mode.

    ansible_runner.run(module="command", module_args="cmd=make build", host_pattern="localhost")

`event_data.res` in the event stream is the structured module return value
(rc / stdout / stderr / changed / failed / the module's own fields).
"""
from __future__ import annotations

import importlib.util
import json
import os
import shlex
import shutil
import sys
import tempfile
import time
import traceback
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from . import templating
from .core.child_env import KEEP_KEYS, guard_injection, inherited_environment
from .core.config import get_settings
from .core import toolchain
from .modules import module_dirs_env
from .redact import MASK
from .backend_local import ExecContext, ModuleResult
from .core.logging import get_logger

_log = get_logger("clearflight.backend_ansible")

# Only the interpreter's buffering and the target-syslog switch survive from the old "quiet"
# set (DEF-013). The `ANSIBLE_*` warning / colour / host-key flags used to be injected here,
# which put ten executor-only variables into every business step's environment. They are not
# needed: `quiet=True` plus the `awx_display` callback already keep the output clean, and a
# workflow that really needs e.g. `ANSIBLE_HOST_KEY_CHECKING=False` can set it in its own
# `env:` block (that namespace is not reserved) or in its inventory. No `ANSIBLE_STDOUT_CALLBACK`
# here either: `prepare()` points it at `awx_display`, and overriding it with `default` stops
# event collection entirely while the run still reports success (DEF-012).
# `ANSIBLE_NO_TARGET_SYSLOG` makes AnsibleModule skip `_log_invocation()` / `log()` -- without
# it every module writes an `Invoked with <args...>` line to the host's journald/syslog,
# which is not ClearFlight's run log and is not covered by its redaction. A step can override
# it in `env:` when a module really needs its own syslog output.
_QUIET_ENV = {
    "PYTHONUNBUFFERED": "1",
    "ANSIBLE_NO_TARGET_SYSLOG": "True",
}

# These modules natively support a chdir argument: once injected, relative paths anchor to
# the run workspace, so relative paths across tasks inside one step line up (otherwise every
# ad-hoc call gets a different cwd and a dir created by one task is invisible to the next).
_CHDIR_MODULES = {"command", "shell", "raw", "script"}


def _inject_chdir(module: str, args_dict: Dict[str, Any], ctx: ExecContext) -> None:
    name = str(module or "").split(".")[-1]
    if name not in _CHDIR_MODULES:
        return
    if "chdir" in args_dict:
        return
    ws = getattr(ctx, "workspace", None)
    if ws:
        args_dict["chdir"] = str(ws)


_CACHE: Dict[str, Any] = {}


def available() -> bool:
    """Probe whether ansible-runner and ansible are available."""
    if "ok" in _CACHE:
        return bool(_CACHE["ok"])
    ok = False
    reason = ""
    try:
        import ansible_runner  # noqa: F401

        ok = True
    except Exception as exc:
        reason = f"ansible-runner unavailable: {exc}"
    if ok:
        if shutil.which("ansible-playbook") is None:
            # `find_spec` only resolves the package, it never imports it. That keeps ansible-core
            # (GPL-3.0-or-later) out of this process entirely: we talk to it through
            # `ansible-playbook` as a separate program, never by linking against its modules.
            # Do not "simplify" this back to `import ansible` to get an error message — the
            # message is the same, but the licensing story stops being trivially clean.
            if importlib.util.find_spec("ansible") is None:
                ok, reason = False, "ansible-core unavailable: not installed"
        else:
            # Only a real ping counts as available (guards against a broken install)
            try:
                ctx = ExecContext(run_id="_probe", workspace=tempfile.gettempdir())
                res = _adhoc("ping", {}, ctx, timeout=60)
                ok = not res.failed
                reason = "" if ok else f"ansible self-check failed: {res.msg}"
            except Exception as exc:
                ok, reason = False, f"ansible self-check error: {exc}"
    _CACHE["ok"] = ok
    _CACHE["reason"] = reason
    return ok


def reason() -> str:
    available()
    return str(_CACHE.get("reason", ""))


def version() -> str:
    try:
        from importlib.metadata import version as _v

        return f"ansible-core {_v('ansible-core')} / ansible-runner {_v('ansible-runner')}"
    except Exception:
        return "unknown"


# ---------------------------------------------------------------- internals


def _json_safe(variables: Dict[str, Any]) -> Dict[str, Any]:
    """Drop variables that cannot be JSON-serialized so the runner does not fail writing extravars."""
    out: Dict[str, Any] = {}
    for k, v in (variables or {}).items():
        try:
            json.dumps(v, default=str)
        except Exception:
            continue
        if callable(v):
            continue
        out[k] = v
    return out


def _prepare_pdd(ctx: ExecContext, tag: str) -> str:
    base = get_settings().run_dir(ctx.run_id) / "ansible" / tag
    if base.exists():
        shutil.rmtree(base, ignore_errors=True)
    base.mkdir(parents=True, exist_ok=True)
    # 0700: ansible-runner writes envvars / extravars as plaintext into <pdd>/env/, so a run
    # bound to credentials would leave secrets there; other local users must not read it
    try:
        os.chmod(base, 0o700)
    except OSError:
        pass
    # Note: do not create the inventory file by hand; ansible-runner writes the inventory
    # string to <pdd>/inventory/hosts, and a pre-created file makes the write lock fail
    return str(base)


def _envvars(ctx: ExecContext) -> Dict[str, str]:
    env = dict(_QUIET_ENV)
    env.update({k: str(v) for k, v in (ctx.env or {}).items()})
    env["CLEARFLIGHT_RUN_ID"] = ctx.run_id
    # The module search path is *not* injected here: it is executor configuration, so it goes
    # to `env/cmdline` as `-M` instead (`_module_path_cmdline`). Keeping it out of the child
    # environment is what closes ENV01b -- a step that merely calls a custom module used to be
    # able to read where the deployment lives.
    # Policy a custom module enforces on its own (clearflight_python_script's source allowlist): the module
    # runs as a child of ansible, so it can only see what is handed over here.
    policy = str(getattr(get_settings(), "py_script_allowed_hosts", "") or "")
    if policy:
        env["CLEARFLIGHT_PY_SCRIPT_ALLOWED_HOSTS"] = policy
    repo = str(getattr(get_settings(), "py_script_repo", "") or "")
    if repo:
        env["CLEARFLIGHT_PY_SCRIPT_REPO"] = repo
    return env


def _uses_custom_module(module: Any) -> bool:
    """Whether this ad-hoc module is one of ours, i.e. resolvable only through module_dirs."""
    name = str(module or "").split(".")[-1]
    if not name:
        return False
    return any((Path(d) / f"{name}.py").is_file() for d in get_settings().module_dirs)


def _module_path_cmdline(pdd: str, ctx: ExecContext, **kwargs: Any) -> None:
    """Hand ansible our module directory on the command line, not through the environment.

    ansible-runner reads `<pdd>/env/cmdline` with `shlex.split()` while building the run
    command (`config/runner.py:246`), so `-M <dirs>` reaches ansible without ever entering
    `config.env`. That is the whole point: `ANSIBLE_LIBRARY` in the step environment told every
    custom-module step where the deployment lives (ENV01b / DEF-013).

    Not written when the step itself set `ANSIBLE_LIBRARY`: `-M` wins over the variable, so
    adding it would silently override the caller's own module path. Playbooks get the path for
    the same reason custom modules do -- they can reference our modules by name.
    """
    if (ctx.env or {}).get("ANSIBLE_LIBRARY") or (kwargs.get("envvars") or {}).get("ANSIBLE_LIBRARY"):
        return
    if not kwargs.get("playbook") and not _uses_custom_module(kwargs.get("module")):
        return
    dirs = module_dirs_env()
    if not dirs:
        return
    env_dir = Path(pdd) / "env"
    env_dir.mkdir(parents=True, exist_ok=True)
    (env_dir / "cmdline").write_text(f"-M {shlex.quote(dirs)}", encoding="utf-8")


def _child_env(base: Dict[str, str], envvars: Dict[str, str]) -> Dict[str, str]:
    """The environment the ansible child really runs with.

    `envvars` alone is not enough: ansible-runner seeds `config.env` from `os.environ.copy()`
    and merges `envvars` on top, so every service variable still reaches the ansible child --
    including `CLEARFLIGHT_DB_URL`, which carries the database password, and
    `CLEARFLIGHT_SECRET_KEY` (DEF-011). So the inherited part is rebuilt from the shared
    allow-list, and only this run's deliberate injections are added back.

    `base` is `runner.config.env` *after* `prepare()`. It is not the same thing as
    `os.environ`: prepare() writes its own ansible configuration there -- most importantly
    `ANSIBLE_CALLBACK_PLUGINS`, `ANSIBLE_LOAD_CALLBACK_PLUGINS` and
    `ANSIBLE_STDOUT_CALLBACK`, which is how the runner's own callback plugin gets loaded and
    how `runner_on_*` events reach us. They exist only in that dict, never in `os.environ`,
    so a blind replace silently disables event collection: the play runs, `status` says
    successful, `events` holds nothing but `verbose`, and the engine treats the step as
    having produced no result -- then re-runs it on the local backend. Every step executes
    twice while the run still reports success (DEF-012). Carrying `KEEP_KEYS` over keeps the
    callback wiring; the `CLEARFLIGHT_` namespace stays excluded. The other `ANSIBLE_*` keys
    in `base` (cache plugin, retry files, warnings) are executor-only noise and are dropped
    (DEF-013).

    Keep the allow-list in `core/child_env.py`; both backends must agree on it.
    """
    env = inherited_environment(get_settings().env_passthrough or ())
    for key in KEEP_KEYS:
        if key in (base or {}):
            env[key] = str(base[key])
    env.update({str(k): str(v) for k, v in (envvars or {}).items()})
    return guard_injection(env, "ansible backend")


# ---------------------------------------------------------------- credential-on-disk guard
#
# ansible-runner writes envvars / extravars / ad-hoc command lines in **plaintext** to
#   <pdd>/env/envvars
#   <pdd>/artifacts/<uuid>/command
#   <pdd>/artifacts/<uuid>/stdout
# For a run bound to credentials those files hold the secret plaintext. Mode 0600 only stops
# other local users, not packaged logs / artifact uploads / a stray cp.
#
# Approach: hand ansible **only** placeholders and let ansible resolve them before the
# command runs, so on-disk files only ever hold placeholders while the in-process
# environment holds the real values.
#   env      → `{{ lookup('env', 'CLEARFLIGHT_CRED_REF_xxx') }}`
#   extravars→ `{{ lookup('env', 'CLEARFLIGHT_CRED_REF_xxx') }}` (resolved on the ansible side)
#   literals in module_args → `$(printenv CLEARFLIGHT_CRED_REF_xxx)` (resolved by the shell)
#
# Side effect: if a step uses an injected value as a number/boolean (e.g. `retries: "{{ count }}"`)
# ansible needs to infer the type and the string form may raise a type error. Credential values
# are mostly strings, an acceptable trade-off; disable with `credential_guard: false` when
# native types are really required.

_GUARD_PREFIX = "CLEARFLIGHT_CRED_REF_"  # env var prefix referenced by placeholders


def _guard_on(ctx: ExecContext) -> bool:
    return bool(getattr(ctx, "credential_guard", True)) and bool(getattr(ctx, "secrets", None))


def _ref_name(idx: int) -> str:
    return f"{_GUARD_PREFIX}{idx}"


def _ref_expr_by_name(ref: str) -> str:
    """Placeholder for the ansible side (a jinja2 expression position)."""
    return "{{ lookup('env', '" + ref + "') }}"


def _protect_value(value: Any, ordered: List[Tuple[str, str]]) -> Any:
    """Recursively replace secrets.

    The original type must be preserved: the early implementation used `str(val)` for
    everything, flattening registered dicts/lists into a Python repr string, so that
    `{{ ver.next_version }}` in a downstream playbook resolved to nothing (and it only
    surfaced with credentials bound and redaction on, which made it hard to reproduce).
    """
    if isinstance(value, str):
        text = value
        for ref, sec in ordered:
            text = text.replace(sec, _ref_expr_by_name(ref))
        return text
    if isinstance(value, dict):
        return {k: _protect_value(v, ordered) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_protect_value(v, ordered) for v in value]
    return value


def _protect(ctx: ExecContext, payload: Dict[str, Any]) -> Dict[str, Any]:
    """Swap plaintext in payload for jinja2 lookup placeholders and hang ref -> plaintext on ctx.

    Used where ansible resolves templates itself: envvars and extravars.
    """
    if not _guard_on(ctx):
        return payload
    secrets = sorted({s for s in (getattr(ctx, "secrets", None) or []) if s}, key=len, reverse=True)
    refs = _ensure_refs(ctx, secrets)
    # Replace long values first so a short value does not leave the long one behind
    ordered = sorted(refs.items(), key=lambda kv: -len(kv[1]))
    return {key: _protect_value(val, ordered) for key, val in payload.items()}


def _ensure_refs(ctx: ExecContext, secrets: List[str]) -> Dict[str, str]:
    """Ensure ctx.credential_refs covers the given plaintext and return the ref -> plaintext map."""
    refs: Dict[str, str] = dict(getattr(ctx, "credential_refs", None) or {})
    known = set(refs.values())
    for sec in secrets:
        if sec in known:
            continue
        refs[_ref_name(len(refs) + 1)] = sec
        known.add(sec)
    ctx.credential_refs = refs  # type: ignore[attr-defined]
    return refs


def _extract(events: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Extract the module result from the event stream."""
    res: Dict[str, Any] = {}
    for ev in events:
        name = str(ev.get("event", ""))
        if name not in ("runner_on_ok", "runner_on_failed", "runner_on_unreachable", "runner_on_skipped"):
            continue
        data = ev.get("event_data") or {}
        candidate = data.get("res") or {}
        if isinstance(candidate, dict) and candidate:
            res = candidate
            res["_ansible_event"] = name
            res["_ansible_task"] = data.get("task_action") or data.get("task")
    return res


def _run(pdd: str, ctx: ExecContext, **kwargs: Any):
    events: List[Dict[str, Any]] = []

    def handler(ev: Dict[str, Any]) -> None:
        events.append(ev)
        # Log per event to stay as close to real time as possible
        data = ev.get("event_data") or {}
        name = str(ev.get("event", ""))
        if name in ("runner_on_ok", "runner_on_failed", "runner_on_skipped", "runner_on_unreachable"):
            r = data.get("res") or {}
            for line in str(r.get("stdout", "") or "").splitlines():
                ctx.log(line, "stdout")
            for line in str(r.get("stderr", "") or "").splitlines():
                ctx.log(line, "stderr")
        elif name == "runner_on_start":
            ctx.log(f"ansible started: {data.get('host', 'localhost')}", "meta")

    kwargs.setdefault("event_handler", handler)
    kwargs.setdefault("quiet", True)
    # Important: stop ansible-runner from writing envvars / extravars to <pdd>/env/* in
    # plaintext. These variables still reach the ansible child via self.env / -e.
    kwargs.setdefault("suppress_env_files", True)

    # ---- credential injection -------------------------------------------------
    # ansible resolves templates in `-a` / playbooks but **not** the values of environment
    # variables, so:
    #   extravars  → values become `{{ lookup('env', 'CLEARFLIGHT_CRED_REF_n') }}`, ansible resolves them
    #   env / module args → the values are already rendered plaintext and cannot take another
    #                    template layer, so they go straight to the child process and the
    #                    on-disk copies are wiped after the run
    # Either way plaintext only lives in the ansible child memory and in transient copies
    # under <pdd>/artifacts.
    if _guard_on(ctx):
        ctx.env = {**(ctx.env or {})}
        if "extravars" in kwargs:
            kwargs["extravars"] = _protect(ctx, kwargs["extravars"])
    # ref -> plaintext goes only into the child env (extravars lookups resolve through it)
    ctx.env = {**(ctx.env or {}), **(getattr(ctx, "credential_refs", None) or {})}
    if "envvars" not in kwargs:
        kwargs["envvars"] = _envvars(ctx)
    # Custom modules and playbooks need the module search path; it travels as `-M` on the
    # runner command line, never as an environment variable (ENV01b).
    _module_path_cmdline(pdd, ctx, **kwargs)
    # Privilege drop: inventory become (su, root -> low-privilege without password) makes
    # ansible tasks run as the run user; when CD needs root, use become: true + sudo explicitly.
    run_user = getattr(ctx, "run_user", "") or ""
    if run_user:
        # Prefer the service's own interpreter: it is the version the modules are written
        # against and it carries their dependencies. Fall back to a system python only when the
        # run user cannot execute it (a venv under a 0700 home) -- otherwise "whatever
        # /usr/bin/python3 happens to be" is how a 3.9 code base meets a 3.6 binary, and
        # `from __future__ import annotations` fails before the module starts.
        py = sys.executable
        problem = toolchain.check_executable(py, run_user)
        if problem:
            py = next((p for p in ("/usr/bin/python3", "/usr/local/bin/python3", "/usr/bin/python")
                       if os.path.exists(p)), sys.executable)
            # Not silent: the fallback is how a 3.9 code base meets a 3.6 binary and fails with
            # "future feature annotations is not defined", which looks like a module bug.
            _log.warning("run user %s cannot execute the service interpreter %s (%s); "
                         "falling back to %s -- modules needing Python 3.7+ may fail there. %s",
                         run_user, sys.executable, problem, py,
                         toolchain.interpreter_hint(sys.executable, run_user))
        kwargs.setdefault(
            "inventory",
            f"[local]\nlocalhost ansible_connection=local "
            f"ansible_python_interpreter={py} "
            f"ansible_become=true ansible_become_method=su ansible_become_user={run_user}\n",
        )
    else:
        kwargs.setdefault(
            "inventory",
            f"[local]\nlocalhost ansible_connection=local ansible_python_interpreter={sys.executable}\n",
        )
    kwargs.setdefault("host_pattern", "localhost")
    kwargs.setdefault("cancel_callback", (lambda: ctx.cancel.is_set()) if ctx.cancel else None)

    timeout = kwargs.pop("timeout", None)
    try:
        runner = _start(pdd, kwargs, timeout)
    except TypeError:
        # `timeout` is not a keyword on older ansible-runner; retry without it rather than
        # lose the run.
        runner = _start(pdd, kwargs, None)
    finally:
        # ansible-runner dumps the child env into artifacts/*/command; both the plaintext and
        # CLEARFLIGHT_CRED_REF_* are memory-only mechanisms, so on disk means leaked -> wipe right away
        _scrub_pdd(pdd, getattr(ctx, "secrets", None) or [])
    if str(getattr(runner, "status", "")) == "successful":
        _ensure_result_event(runner, events)
    return runner, events


def _has_result_event(events: List[Dict[str, Any]]) -> bool:
    """True when at least one task finished -- whatever the outcome."""
    return any(str(ev.get("event", "")) in (
        "runner_on_ok", "runner_on_failed", "runner_on_unreachable", "runner_on_skipped")
        for ev in events)


def _ensure_result_event(runner, events: List[Dict[str, Any]]) -> None:
    """A successful ansible run without a task event has no result -- that is an error.

    DEF-012: the callback plugin never loaded, or the event writer had no directory. The old
    behaviour handed an empty result to `_finish`, which flagged `_no_result`, which made the
    engine re-run the step on the local backend -- silently executing it twice, on the one path
    whose environment nobody checked. Fail instead.
    """
    if _has_result_event(events):
        return
    raise RuntimeError(
        "ansible reported success but produced no task event (no runner_on_*). The runner "
        "callback is not wired up, so the step has no result; refusing to re-run it on the "
        "fallback path")


def _start(pdd: str, kwargs: Dict[str, Any], timeout: Optional[float]):
    """Start ansible-runner with the child environment replaced, then run it to completion.

    `ansible_runner.run()` is `init_runner()` + `Runner.run()`, and `init_runner` is where
    `config.env` gets seeded from `os.environ.copy()`. Splitting the two gives exactly one
    chance to replace it -- after `prepare()`, before anything is spawned. Reimplementing
    `run()` would be the alternative, and it carries the artifact rotation, the streamer and
    the timeout handling with it.
    """
    import ansible_runner

    # `init_runner` is not re-exported at package level, and there is no `run()`-plus-hook
    # form: the package-level entry point builds the config and starts it in one call.
    try:
        from ansible_runner.interface import init_runner
    except Exception:  # pragma: no cover - defensive, the module has existed since 2.x
        init_runner = getattr(ansible_runner, "init_runner", None)
    if init_runner is None:  # pragma: no cover - see the message
        raise RuntimeError(
            "ansible-runner does not expose init_runner(); the step environment can only be "
            "sanitised through it. Upgrade ansible-runner, or run with backend: local")
    runner = init_runner(private_data_dir=pdd, timeout=timeout, **kwargs)
    # Rebuild from what prepare() left behind, not from os.environ: the ansible callback
    # configuration only exists in config.env at this point (DEF-012).
    runner.config.env = _child_env(runner.config.env, kwargs.get("envvars") or {})
    runner.run()
    return runner


def _scrub_text(text: str, secrets: List[str]) -> Tuple[str, bool]:
    """Replace every secret occurrence. An explicit loop, not a generator expression.

    The generator form (`any(s in part for s in secrets)` followed by `part.replace(s, MASK)`)
    leaks `s` out of scope: the loop variable of a generator expression is local to it. Whenever
    a credential really did appear in the command line, the scrub raised `NameError: name 's'
    is not defined` -- inside the `finally` of the runner call, so it could also replace the real
    step result with a traceback (2.9.3 review 🔴3).
    """
    changed = False
    for secret in secrets:
        if secret and secret in text:
            text = text.replace(secret, MASK)
            changed = True
    return text, changed


def _scrub_pdd(pdd: str, secrets: List[str]) -> None:
    """Wipe credential traces written under <pdd>.

    Three places ansible-runner writes plaintext to, not two:

    - `env/envvars|extravars|passwords` -- deleted outright
    - `artifacts/**/command` -- the ad-hoc argv and its env
    - `artifacts/**/stdout|stderr` -- the module's own output. The header comment has always said
      this one can hold plaintext, but only the first two were scrubbed, so a `debug: var=...`
      step with a credential left it on disk (measured: `stdout_still_contains_secret=True`).

    `env/cmdline` goes with them: it holds the `-M` module path we wrote. Not a secret, but
    executor configuration does not belong on disk after the run either.

    Never raises: this runs in the `finally` of the runner call, where an exception would mask
    the step result. Failures are logged instead.
    """
    try:
        _scrub_pdd_inner(pdd, secrets)
    except Exception as exc:  # noqa: BLE001 - must not mask the real step result
        _log.warning("credential scrub of %s failed: %r -- inspect it manually", pdd, exc)


def _scrub_pdd_inner(pdd: str, secrets: List[str]) -> None:
    base = Path(pdd)
    if not base.is_dir():
        return
    for name in ("envvars", "extravars", "passwords", "cmdline"):
        p = base / "env" / name
        if p.is_file():
            try:
                p.unlink()
            except OSError:
                pass
    secrets = [s for s in secrets if s]
    arts = base / "artifacts"
    if not arts.is_dir():
        return

    for f in list(arts.rglob("command")):
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        changed = False
        env = data.get("env")
        if isinstance(env, dict):
            for key in list(env):
                if key.startswith(_GUARD_PREFIX):
                    env.pop(key, None)
                    changed = True
                    continue
                if secrets:
                    value, did = _scrub_text(str(env[key]), secrets)
                    if did:
                        env[key] = value
                        changed = True
        cmd = data.get("command")
        if isinstance(cmd, list):
            for i, part in enumerate(cmd):
                if isinstance(part, str) and secrets:
                    masked, did = _scrub_text(part, secrets)
                    if did:
                        cmd[i] = masked
                        changed = True
        if changed:
            try:
                f.write_text(json.dumps(data), encoding="utf-8")
            except OSError as exc:
                _log.warning("cannot rewrite %s after masking: %r", f, exc)

    if not secrets:
        return
    for f in list(arts.rglob("stdout")) + list(arts.rglob("stderr")):
        try:
            text = f.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        masked, changed = _scrub_text(text, secrets)
        if not changed:
            continue
        try:
            f.write_text(masked, encoding="utf-8")
        except OSError as exc:
            _log.warning("cannot rewrite %s after masking: %r", f, exc)


def _finish(runner, events: List[Dict[str, Any]], started: float, ctx: ExecContext) -> ModuleResult:
    res = _extract(events)
    duration = int((time.time() - started) * 1000)
    status = str(getattr(runner, "status", "") or "")
    rc = getattr(runner, "rc", None)
    if rc is None:
        rc = 0 if status == "successful" else 1
    if not res:
        # No events (runner error/timeout): fall back to process output and flag the need to degrade
        out = ""
        try:
            out = runner.stdout.read() if getattr(runner, "stdout", None) else ""
        except Exception as exc:
            _log.debug("cannot read runner stdout for the fallback result: %s", exc)
            out = ""
        return ModuleResult(
            rc=rc,
            stdout=str(out)[-get_settings().max_output_bytes:],
            failed=status != "successful",
            backend="ansible",
            duration_ms=duration,
            msg=(f"No module result captured (status={status}, rc={rc}), "
                 f"consider falling back to the built-in executor"),
            data={"_no_result": True, "status": status},
        )

    failed = bool(res.get("failed")) or status in ("failed", "timeout", "canceled")
    # Under some callbacks res only carries stdout_lines / stderr_lines
    stdout = str(res.get("stdout", "") or "")
    if not stdout and res.get("stdout_lines"):
        stdout = "\n".join(str(x) for x in res["stdout_lines"])
    stderr = str(res.get("stderr", "") or "")
    if not stderr and res.get("stderr_lines"):
        stderr = "\n".join(str(x) for x in res["stderr_lines"])
    msg = str(res.get("msg", "") or "")
    if status == "timeout":
        failed, msg = True, msg or "ansible execution timed out"
    if status == "canceled":
        failed, msg = True, msg or "Execution canceled"

    # `invocation` is ansible echoing the module arguments back, secrets included. It is not
    # part of the module's result, nothing reads it, and `data` is persisted as the register
    # value -- so both backends drop it (see backend_local._run_module_file).
    data = {k: v for k, v in res.items()
            if k not in ("stdout", "stderr", "msg", "invocation")}
    return ModuleResult(
        rc=int(res.get("rc", rc) or 0),
        stdout=stdout,
        stderr=stderr,
        changed=bool(res.get("changed", False)),
        failed=failed,
        msg=msg,
        data=data,
        backend="ansible",
        duration_ms=duration,
    )


def _adhoc(module: str, args: Any, ctx: ExecContext, timeout: Optional[int] = None) -> ModuleResult:
    import ansible_runner  # noqa: F401  (available() already verified it)

    tag = f"{ctx.stage or 'stage'}-{ctx.step or 'step'}-{int(time.time()*1000)}"
    tag = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in tag)
    pdd = _prepare_pdd(ctx, tag)
    args_dict = args if isinstance(args, dict) else templating.parse_kv(str(args))
    _inject_chdir(module, args_dict, ctx)
    if any(isinstance(v, (dict, list)) for v in args_dict.values()):
        # Nested args are ambiguous as `k=v` (the shell eats quotes/commas), so pass the
        # whole thing as JSON — ad-hoc supports `-a '<JSON of the entire args>'`
        module_args = json.dumps(args_dict, ensure_ascii=False)
    else:
        module_args = templating.to_module_args(args_dict, module=str(module))
    started = time.time()
    runner, events = _run(
        pdd,
        ctx,
        module=str(module),
        module_args=module_args,
        timeout=timeout or (ctx.timeout or None),
    )
    return _finish(runner, events, started, ctx)


# ---------------------------------------------------------------- public API


def execute(module: str, args: Any, ctx: ExecContext) -> ModuleResult:
    """Execute one ad-hoc module through ansible-runner."""
    try:
        return _adhoc(module, args, ctx)
    except Exception as exc:
        return ModuleResult(
            failed=True, rc=1, backend="ansible",
            msg=f"ansible execution error: {exc}",
            data={"_exception": traceback.format_exc(limit=3)},
        )


def run_playbook(path: str, ctx: ExecContext) -> ModuleResult:
    """Execute a playbook yaml through ansible-runner."""
    from pathlib import Path

    p = Path(path).expanduser()
    if not p.is_absolute():
        p = Path(ctx.workspace) / p
    if not p.exists():
        return ModuleResult(failed=True, rc=1, msg=f"Playbook not found: {p}")

    tag = f"pb-{ctx.step or 'playbook'}-{int(time.time()*1000)}"
    pdd = _prepare_pdd(ctx, tag)
    # Copy the playbook into the project dir so ansible-runner can reference it relatively
    project = Path(pdd) / "project"
    project.mkdir(parents=True, exist_ok=True)
    target = project / p.name
    shutil.copyfile(p, target)

    started = time.time()
    extravars = _json_safe(ctx.variables)
    # Playbook extravars land in plaintext at <pdd>/env/extravars, so use jinja2 lookups too.
    # _protect works recursively and keeps dict/list structure (or downstream loses {{ ver.x }})
    extravars = _protect(ctx, extravars)
    try:
        runner, events = _run(
            pdd, ctx, playbook=p.name, timeout=ctx.timeout or None, extravars=extravars,
            envvars={**_envvars(ctx), **(getattr(ctx, "credential_refs", {}) or {})},
        )
    except Exception as exc:
        return ModuleResult(failed=True, rc=1, backend="ansible",
                            msg=f"ansible playbook execution error: {exc}")

    res = _finish(runner, events, started, ctx)
    res.data["playbook"] = str(p)
    return res
