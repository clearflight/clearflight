"""Built-in module executor (used when ansible is missing or we degrade).

Implements the ansible module semantics most common in CI, with a return structure that
matches ansible's module result (rc / stdout / stderr / changed / failed / ...), so the
engine above needs no per-backend branching.
"""
from __future__ import annotations

import fnmatch
import hashlib
import json
import logging
import os
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import yaml

from . import templating
from .core import toolchain
from .core.child_env import PASSTHROUGH_ENV as _PASSTHROUGH_ENV
from .core.child_env import RESERVED_PREFIX as _RESERVED_PREFIX
from .core.child_env import guard_injection
from .core.config import get_settings
from .core.regex_guard import MAX_LINE_LEN, UnsafeRegexError, check_regex_safe
from .core.security import PathPolicy, SecurityError

_log = logging.getLogger("clearflight.backend.local")

# ---------------------------------------------------------------- result types


@dataclass
class ModuleResult:
    """Result of one module execution."""

    rc: int = 0
    stdout: str = ""
    stderr: str = ""
    changed: bool = False
    failed: bool = False
    skipped: bool = False
    msg: str = ""
    data: Dict[str, Any] = field(default_factory=dict)
    backend: str = "local"
    duration_ms: int = 0

    def to_dict(self) -> Dict[str, Any]:
        out = dict(self.data)
        out.update(
            {
                "rc": self.rc,
                "stdout": self.stdout,
                "stderr": self.stderr,
                "changed": self.changed,
                "failed": self.failed,
                "msg": self.msg,
            }
        )
        return out


@dataclass
class ExecContext:
    """Execution context."""

    run_id: str
    workspace: str
    env: Dict[str, str] = field(default_factory=dict)
    timeout: int = 0
    cancel: Optional[threading.Event] = None
    on_line: Optional[Callable[[str, str], None]] = None  # (stream, line)
    stage: Optional[str] = None
    step: Optional[str] = None
    variables: Dict[str, Any] = field(default_factory=dict)
    # Credential plaintext used by this execution (only the ansible backend uses it for
    # inject/resolve placeholders; never leaks out)
    secrets: List[str] = field(default_factory=list)
    credential_guard: bool = True
    # Filled in by backend_ansible: placeholder -> plaintext, injected into the ansible process env
    credential_refs: Dict[str, str] = field(default_factory=dict)
    # Privilege drop: when set the child runs as that user/group (local backend uses subprocess user=/group=)
    run_user: str = ""
    run_group: str = ""
    # Per-application identity: numeric ids override the name lookup above and pin the
    # supplementary group list to `run_groups` (the shared runtime group only). Passing a
    # name would inherit whatever /etc/group says for that account; an explicit list keeps
    # the step out of docker/libvirt/disk even if someone adds the account there by hand.
    run_uid: Optional[int] = None
    run_gid: Optional[int] = None
    run_groups: Optional[List[int]] = None
    # Per-step context bundle for modules that declare `x-clearflight-context` (af/script_context.py).
    # Opaque to the backends: they only refresh it before each task launch.
    context_bundle: Any = None

    def demote_kwargs(self) -> Dict[str, Any]:
        """Privilege-drop kwargs (non-empty only when the drop is enabled), reused by subprocess.Popen/run."""
        kw: Dict[str, Any] = {}
        if self.run_uid is not None:
            kw["user"] = int(self.run_uid)
            kw["group"] = int(self.run_gid if self.run_gid is not None else self.run_uid)
            kw["extra_groups"] = [int(g) for g in (self.run_groups or [])]
            return kw
        if self.run_user:
            kw["user"] = self.run_user
            if self.run_group:
                kw["group"] = self.run_group
            # `user=` changes the uid only: the child keeps the *parent's* supplementary
            # groups. A runner that was added to `docker` (or `libvirt`, `disk`) therefore
            # still hit "permission denied" on the socket, because the service process has
            # no reason to be in that group. Rebuild the group list from the account
            # database, the same thing `su -` and `sudo` do.
            try:
                import pwd

                entry = pwd.getpwnam(self.run_user)
                kw.setdefault("group", entry.pw_gid)
                kw["extra_groups"] = os.getgrouplist(self.run_user, entry.pw_gid)
            except Exception as exc:      # unknown user / no group database: leave the old behaviour
                _log.debug("cannot resolve groups for run user %r: %s", self.run_user, exc)
        return kw

    def log(self, line: str, stream: str = "stdout") -> None:
        if self.on_line:
            try:
                self.on_line(stream, line)
            except Exception as exc:
                # Runs for every line, so no warning here (it would flood the logs)
                _log.debug("Log callback failed: %r", exc)


# ---------------------------------------------------------------- process execution


# ---------------------------------------------------------------- child process env

#: The step environment policy (allow-list + the reserved `CLEARFLIGHT_*` namespace) is
#: shared with the ansible backend — see `core/child_env.py` for the reasoning and the list.

#: Keys the sandbox itself owns. `extra` may carry them because the engine merges workflow
#: `env:` into it, but the value here always wins: HOME=/root undoes the privilege drop for
#: ~/.ssh and ~/.cache, LD_PRELOAD rewrites what the interpreter links against, and a
#: step-supplied host allowlist simply replaced the one an operator configured.
_SANDBOX_ENV = frozenset({
    "HOME", "TMPDIR", "TMP", "TEMP",
    "PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP", "PYTHONNOUSERSITE",
    "LD_PRELOAD", "LD_LIBRARY_PATH", "LD_AUDIT", "LD_DEBUG",
})


def _sandbox_env(extra: Optional[Dict[str, Any]] = None,
                 workdir: Optional[str] = None,
                 demoted: bool = False) -> Dict[str, str]:
    """Build the step child process env: allowlist + explicit passthrough + this run's injections.

    `extra` comes from the engine/module (CLEARFLIGHT_RUN_ID, credential env, `env:` in the workflow)
    and may carry the CLEARFLIGHT_ prefix — the reserved namespace only applies to inherited
    values, not to what this function injects deliberately.
    """
    env = {k: os.environ[k] for k in _PASSTHROUGH_ENV if k in os.environ}
    for key in (get_settings().env_passthrough or ()):
        if key in os.environ:
            env[key] = os.environ[key]
    # Strip every inherited CLEARFLIGHT_* even when CLEARFLIGHT_ENV_PASSTHROUGH names it — that is our own
    # service configuration, not something a step should see.
    for key in [k for k in env if k.startswith(_RESERVED_PREFIX)]:
        env.pop(key, None)
    if demoted:
        # After the drop, HOME still pointing at /root makes ~/.cache and ~/.ssh fail with
        # permission denied. Must override, not setdefault: the host always has HOME set.
        if workdir:
            env["HOME"] = str(workdir)
        # Do not let the child look like root from its env
        env.pop("USER", None)
        env.pop("LOGNAME", None)
    # Policy that custom modules are expected to enforce themselves has to be forwarded: the
    # module is a child process that only ever sees this env, so a setting nobody passes on is a
    # setting it cannot check. These are decisions, not secrets.
    #
    # Order matters and used to be the other way round: `env.update(extra)` came last, so the
    # workflow's `env:` block overwrote the operator's allowlist (`git.example.com` became `*`).
    for key, value in (extra or {}).items():
        name = str(key)
        if name in _SANDBOX_ENV:
            continue
        env[name] = str(value)
    policy = str(getattr(get_settings(), "py_script_allowed_hosts", "") or "")
    if policy:
        env["CLEARFLIGHT_PY_SCRIPT_ALLOWED_HOSTS"] = policy
    repo = str(getattr(get_settings(), "py_script_repo", "") or "")
    if repo:
        env["CLEARFLIGHT_PY_SCRIPT_REPO"] = repo
    # `extra` is merged after the strip, so the reserved namespace has to be checked again:
    # this is the only place that sees the final environment the child will get.
    return guard_injection(env, "local backend")


class TimeoutError_(Exception):
    pass


def _pump(pipe, limit: int, chunks: List[str], stream: str, ctx: ExecContext,
          log_lines: bool = True) -> None:
    """Drain a text pipe into `chunks`, keeping at most `limit` characters.

    Two things this fixes, both measured (2.9.3 review 🟡7):

    * `iter(pipe.readline, "")` reads a whole line *before* the limit is consulted, so a single
      2 MB line without a newline was captured in full (2 000 000 chars against a 1 048 576
      limit) and pushed the same into the run log.
    * the line went to `ctx.log` in full as well, so "cap the captured output" only capped one
      of the two copies.

    `log_lines=False` captures without streaming: custom modules speak the ansible protocol on
    stdout (one JSON result at the end), and that JSON is a transport envelope, not step log.

    `readline(65536)` bounds a single read; the slice bounds the total; past the limit we keep
    reading and discarding, because closing the pipe would leave the child blocked in `write`
    and surface as a timeout instead of a truncation.
    """
    kept = 0
    truncated = False
    replaced = False
    try:
        while True:
            line = pipe.readline(65536)
            if not line:
                break
            room = limit - kept
            if room > 0:
                piece = line[:room]
                chunks.append(piece)
                kept += len(piece)
                if log_lines:
                    ctx.log(piece.rstrip("\n"), stream)
                truncated = truncated or len(piece) < len(line)
                replaced = replaced or "\ufffd" in piece
            elif not truncated:
                truncated = True
    except Exception:
        pass
    finally:
        try:
            pipe.close()
        except Exception:
            pass
        if truncated:
            ctx.log(f"[clearflight] {stream} truncated at {limit} bytes", "stderr")
        if replaced:
            ctx.log(f"[clearflight] {stream} contained bytes that are not valid UTF-8; "
                    "they were replaced with U+FFFD", "stderr")


def _stream(cmd: List[str] | str, ctx: ExecContext, shell: bool = False,
            cwd: Optional[str] = None) -> tuple[int, str, str]:
    """Run a command, stream line by line, and return (rc, stdout, stderr)."""
    workdir = cwd or ctx.workspace
    Path(workdir).mkdir(parents=True, exist_ok=True)
    env = _sandbox_env(ctx.env, workdir=str(workdir), demoted=bool(ctx.run_user))

    proc = subprocess.Popen(
        cmd,
        cwd=str(workdir),
        env=env,
        shell=shell,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        # A command printing one non-UTF-8 byte (a localized tool, a binary checksum) used to
        # raise UnicodeDecodeError inside `_pump`, which swallowed it and stopped reading: the
        # rest of the log vanished while the step still reported success. Replace the byte and
        # keep the stream; `_pump` logs a warning when it happens.
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
        start_new_session=True,
        **ctx.demote_kwargs(),
    )

    out_chunks: List[str] = []
    err_chunks: List[str] = []
    limit = get_settings().max_output_bytes

    t_out = threading.Thread(target=_pump, args=(proc.stdout, limit, out_chunks, "stdout", ctx),
                             daemon=True)
    t_err = threading.Thread(target=_pump, args=(proc.stderr, limit, err_chunks, "stderr", ctx),
                             daemon=True)
    t_out.start()
    t_err.start()

    deadline = time.time() + ctx.timeout if ctx.timeout and ctx.timeout > 0 else None
    while proc.poll() is None:
        if ctx.cancel is not None and ctx.cancel.is_set():
            _kill(proc)
            raise TimeoutError_("Run was canceled")
        if deadline and time.time() > deadline:
            _kill(proc)
            raise TimeoutError_(f"Execution timed out (>{ctx.timeout}s)")
        time.sleep(0.1)

    t_out.join(timeout=5)
    t_err.join(timeout=5)
    return proc.returncode, "".join(out_chunks), "".join(err_chunks)


def _kill(proc: subprocess.Popen) -> None:
    try:
        os.killpg(os.getpgid(proc.pid), 9)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


# ---------------------------------------------------------------- module implementations


def _norm_args(args: Any) -> Dict[str, Any]:
    if args is None:
        return {}
    if isinstance(args, dict):
        return dict(args)
    return templating.parse_kv(str(args))


def _get(a: Dict[str, Any], *keys, default=None):
    for k in keys:
        if k in a and a[k] is not None:
            return a[k]
    return default


def _cmd_module(module: str, args: Dict[str, Any], ctx: ExecContext) -> ModuleResult:
    import shlex

    a = _norm_args(args)
    cmd = _get(a, "cmd", "_raw_params", "command", default="")
    if isinstance(cmd, list):
        argv, shell = list(cmd), False
    elif module in ("shell", "raw") or _get(a, "executable"):
        argv, shell = str(cmd), True
    else:
        # The command module does no shell interpretation; split into argv
        argv, shell = shlex.split(str(cmd)), False
    chdir = _get(a, "chdir")
    creates = _get(a, "creates")
    removes = _get(a, "removes")

    start = time.time()
    if creates and Path(_abs(creates, ctx)).exists():
        return ModuleResult(
            rc=0, skipped=True, msg="skipped, since %s exists" % creates,
            data={"cmd": cmd, "skipped": True}, duration_ms=0,
        )
    if removes and not Path(_abs(removes, ctx)).exists():
        return ModuleResult(
            rc=0, skipped=True, msg="skipped, since %s does not exist" % removes,
            data={"cmd": cmd, "skipped": True}, duration_ms=0,
        )

    cwd = str(_abs(chdir, ctx)) if chdir else None
    rc, out, err = _stream(argv, ctx, shell=shell, cwd=cwd)
    duration = int((time.time() - start) * 1000)
    return ModuleResult(
        rc=rc,
        stdout=out,
        stderr=err,
        changed=True,
        failed=rc != 0,
        duration_ms=duration,
        data={
            "cmd": cmd,
            "stdout_lines": out.splitlines(),
            "stderr_lines": err.splitlines(),
            "delta": f"{duration/1000:.4f}s",
            "chdir": cwd or ctx.workspace,
        },
    )


def _copy_module(args: Dict[str, Any], ctx: ExecContext) -> ModuleResult:
    a = _norm_args(args)
    dest = Path(_abs(_get(a, "dest", "path", default=""), ctx))
    content = _get(a, "content")
    src = _get(a, "src")
    mode = _get(a, "mode")
    data: Dict[str, Any] = {"dest": str(dest)}

    if content is None and src:
        src_path = Path(_abs(src, ctx))
        if not src_path.exists():
            return ModuleResult(failed=True, rc=1, msg=f"src not found: {src}", data=data)
        content = src_path.read_text(encoding="utf-8")
    if content is None:
        return ModuleResult(failed=True, rc=1, msg="copy requires content or src", data=data)

    dest.parent.mkdir(parents=True, exist_ok=True)
    existed = dest.exists() and dest.read_text(encoding="utf-8", errors="replace") == content
    if not existed:
        dest.write_text(content, encoding="utf-8")
    if mode:
        os.chmod(dest, int(str(mode), 8))
    return ModuleResult(
        changed=not existed,
        data={**data, "size": dest.stat().st_size, "mode": mode or "0644"},
        msg=f"copied -> {dest}",
    )


def _template_module(args: Dict[str, Any], ctx: ExecContext) -> ModuleResult:
    a = _norm_args(args)
    dest = Path(_abs(_get(a, "dest", "path", default=""), ctx))
    src = _get(a, "src")
    content = _get(a, "content")
    if content is None and src:
        src_path = Path(_abs(src, ctx))
        if not src_path.exists():
            return ModuleResult(failed=True, rc=1, msg=f"src not found: {src}")
        content = src_path.read_text(encoding="utf-8")
    if content is None:
        return ModuleResult(failed=True, rc=1, msg="template requires content or src")
    rendered = templating.ENV.from_string(str(content)).render(**ctx.variables)
    dest.parent.mkdir(parents=True, exist_ok=True)
    changed = not dest.exists() or dest.read_text(encoding="utf-8", errors="replace") != rendered
    if changed:
        dest.write_text(rendered, encoding="utf-8")
    return ModuleResult(changed=changed, data={"dest": str(dest)}, msg=f"templated -> {dest}")


def _file_module(args: Dict[str, Any], ctx: ExecContext) -> ModuleResult:
    a = _norm_args(args)
    path = Path(_abs(_get(a, "path", "dest", default=""), ctx))
    state = str(_get(a, "state", default="file"))
    mode = _get(a, "mode")
    changed = False
    if state == "absent":
        if path.is_dir():
            shutil.rmtree(path)
            changed = True
        elif path.exists():
            path.unlink()
            changed = True
    elif state == "directory":
        if not path.is_dir():
            path.mkdir(parents=True, exist_ok=True)
            changed = True
    elif state == "touch":
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
            changed = True
        else:
            path.touch()
    elif not path.exists():
        return ModuleResult(failed=True, rc=1, msg=f"file not found: {path}")
    if mode and path.exists():
        os.chmod(path, int(str(mode), 8))
    return ModuleResult(changed=changed, data={"path": str(path), "state": state})


def _stat_module(args: Dict[str, Any], ctx: ExecContext) -> ModuleResult:
    a = _norm_args(args)
    path = Path(_abs(_get(a, "path", default=""), ctx))
    st = path.stat() if path.exists() else None
    res = {
        "stat": {
            "exists": path.exists(),
            "isdir": path.is_dir() if path.exists() else False,
            "isfile": path.is_file() if path.exists() else False,
            "size": st.st_size if st else 0,
            "mode": oct(st.st_mode & 0o777) if st else None,
            "mtime": st.st_mtime if st else None,
            "checksum": _sha1(path) if path.is_file() else "",
        }
    }
    failed = bool(_get(a, "fail_if_missing", default=False)) and not path.exists()
    return ModuleResult(failed=failed, rc=1 if failed else 0, data=res)


def _find_module(args: Dict[str, Any], ctx: ExecContext) -> ModuleResult:
    a = _norm_args(args)
    paths = _get(a, "paths", "path", default=[ctx.workspace])
    if isinstance(paths, str):
        paths = [paths]
    patterns = _get(a, "patterns", "pattern", default=["*"])
    if isinstance(patterns, str):
        patterns = [patterns]
    recurse = bool(_get(a, "recurse", default=True))
    files: List[str] = []
    for p in paths:
        base = Path(_abs(p, ctx))
        if not base.exists():
            continue
        it = base.rglob("*") if recurse else base.glob("*")
        for f in it:
            if not f.is_file():
                continue
            if any(fnmatch.fnmatch(f.name, pat) for pat in patterns):
                files.append(str(f))
    return ModuleResult(data={"files": sorted(files), "matched": len(files)})


def _git_module(args: Dict[str, Any], ctx: ExecContext) -> ModuleResult:
    a = _norm_args(args)
    repo = _get(a, "repo", default="")
    dest = Path(_abs(_get(a, "dest", "path", default=""), ctx))
    version = _get(a, "version", default="HEAD")
    if not repo:
        return ModuleResult(failed=True, rc=1, msg="git requires the repo argument")
    if shutil.which("git") is None:
        return ModuleResult(failed=True, rc=1, msg="git command is unavailable")
    dest.parent.mkdir(parents=True, exist_ok=True)
    if (dest / ".git").exists():
        rc, out, err = _stream(["git", "-C", str(dest), "fetch", "--all"], ctx)
        change_before = _git_rev(dest)
        rc2, out2, err2 = _stream(["git", "-C", str(dest), "checkout", str(version)], ctx)
        changed = change_before != _git_rev(dest)
        return ModuleResult(
            rc=rc2, stdout=out + out2, stderr=err + err2, failed=rc2 != 0, changed=changed,
            data={"after": _git_rev(dest), "dest": str(dest)}, msg="updated",
        )
    rc, out, err = _stream(["git", "clone", str(repo), str(dest)], ctx)
    if rc == 0 and version not in ("HEAD", "", None):
        _stream(["git", "-C", str(dest), "checkout", str(version)], ctx)
    return ModuleResult(
        rc=rc, stdout=out, stderr=err, failed=rc != 0, changed=rc == 0,
        data={"after": _git_rev(dest), "dest": str(dest)}, msg="cloned" if rc == 0 else "clone failed",
    )


def _git_rev(dest: Path) -> str:
    try:
        return subprocess.run(
            ["git", "-C", str(dest), "rev-parse", "HEAD"],
            capture_output=True, text=True, timeout=10,
        ).stdout.strip()
    except Exception:
        return ""


def _uri_module(args: Dict[str, Any], ctx: ExecContext) -> ModuleResult:
    a = _norm_args(args)
    url = _get(a, "url", default="")
    method = str(_get(a, "method", default="GET")).upper()
    timeout = int(_get(a, "timeout", default=30))
    expected = _get(a, "status_code", default=[200])
    if isinstance(expected, int):
        expected = [expected]
    body = _get(a, "body")
    headers = _get(a, "headers", default={}) or {}
    if not url:
        return ModuleResult(failed=True, rc=1, msg="uri requires the url argument")

    data = None
    if body is not None:
        data = json.dumps(body).encode() if isinstance(body, (dict, list)) else str(body).encode()
        headers.setdefault("Content-Type", "application/json")

    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    start = time.time()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            content = resp.read().decode("utf-8", errors="replace")
            status = resp.status
            resp_headers = dict(resp.headers.items())
    except urllib.error.HTTPError as exc:
        content = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
        status = exc.code
        resp_headers = dict(exc.headers.items()) if exc.headers else {}
    except Exception as exc:
        return ModuleResult(failed=True, rc=1, msg=f"Request failed: {exc}", data={"url": url})

    ok = status in [int(x) for x in expected]
    result = {
        "status": status,
        "url": url,
        "content": content,
        "json": _safe_json(content),
        "elapsed": round(time.time() - start, 3),
        "headers": resp_headers,
    }
    return ModuleResult(
        failed=not ok, rc=0 if ok else 1, data=result,
        msg="" if ok else f"Expected status {expected}, got {status}",
    )


def _set_fact_module(args: Dict[str, Any], ctx: ExecContext) -> ModuleResult:
    a = _norm_args(args)
    facts = {k: v for k, v in a.items() if k not in ("cacheable",)}
    return ModuleResult(data={"ansible_facts": facts})


def _debug_module(args: Dict[str, Any], ctx: ExecContext) -> ModuleResult:
    a = _norm_args(args)
    msg = _get(a, "msg")
    var = _get(a, "var")
    if var is not None:
        msg = ctx.variables.get(str(var), f"Variable is undefined: {var}")
    text = json.dumps(msg, ensure_ascii=False, default=str) if not isinstance(msg, str) else msg
    # Skip ctx.log: the engine writes the step log, avoiding duplicates
    return ModuleResult(stdout=text, data={"msg": msg})


def _fail_module(args: Dict[str, Any], ctx: ExecContext) -> ModuleResult:
    a = _norm_args(args)
    return ModuleResult(failed=True, rc=1, msg=str(_get(a, "msg", default="failed as requested")))


def _assert_module(args: Dict[str, Any], ctx: ExecContext) -> ModuleResult:
    a = _norm_args(args)
    conds = _get(a, "that", default=[])
    if isinstance(conds, str):
        conds = [conds]
    for c in conds:
        try:
            ok = bool(templating.ENV.compile_expression(str(c))(**ctx.variables))
        except Exception as exc:
            return ModuleResult(failed=True, rc=1, msg=f"Invalid assert expression `{c}`: {exc}")
        if not ok:
            fail_msg = _get(a, "fail_msg", default=f"Assertion failed: {c}")
            return ModuleResult(failed=True, rc=1, msg=str(fail_msg))
    return ModuleResult(msg=str(_get(a, "success_msg", default="Assertion passed")))


def _lineinfile_module(args: Dict[str, Any], ctx: ExecContext) -> ModuleResult:
    a = _norm_args(args)
    path = Path(_abs(_get(a, "path", "dest", default=""), ctx))
    line = _get(a, "line", default="")
    regexp = _get(a, "regexp")
    create = bool(_get(a, "create", default=False))
    if not path.exists():
        if not create:
            return ModuleResult(failed=True, rc=1, msg=f"File not found: {path}")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(line + "\n", encoding="utf-8")
        return ModuleResult(changed=True, data={"path": str(path)}, msg="created")
    text = path.read_text(encoding="utf-8")
    lines = text.splitlines()
    if line in lines:
        return ModuleResult(changed=False, data={"path": str(path)})
    if regexp:
        import re

        # A `lineinfile` regexp comes from workflow YAML (application members can write
        # it) and searches arbitrary file lines, so it needs the same structural guard as
        # policy rules -- not just a syntax check (R-01).
        try:
            check_regex_safe(regexp)
        except UnsafeRegexError as exc:
            return ModuleResult(failed=True, rc=1, msg=f"unsafe regexp: {exc}")
        except re.error as exc:
            return ModuleResult(failed=True, rc=1,
                                msg=f"invalid regexp: {exc}")
        pat = re.compile(regexp)
        for i, l in enumerate(lines):
            if pat.search(l[:MAX_LINE_LEN]):
                lines[i] = line
                path.write_text("\n".join(lines) + "\n", encoding="utf-8")
                return ModuleResult(changed=True, data={"path": str(path)})
    lines.append(line)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return ModuleResult(changed=True, data={"path": str(path)})


def _safe_json(text: str) -> Any:
    try:
        return json.loads(text)
    except Exception:
        return None


def _sha1(path: Path) -> str:
    h = hashlib.sha1()
    try:
        h.update(path.read_bytes())
    except Exception:
        return ""
    return h.hexdigest()


def _abs(path: Any, ctx: ExecContext) -> Path:
    """Resolve a module file path and check it against the allowlist.

    Relative paths anchor to the current run workspace; absolute paths and `..` segments
    are only accepted when they stay inside safe_roots or the workspace. A violation
    raises SecurityError, which execute() turns into a failed result instead of a crash.
    """
    p = Path(str(path)).expanduser()
    ws = Path(ctx.workspace).resolve()
    target = (p if p.is_absolute() else ws / p).resolve()
    allowed = [ws, *PathPolicy(get_settings()).roots()]
    for root in allowed:
        if target == root or root in target.parents:
            return target
    raise SecurityError(
        f"Path traversal: {target} (allowed roots: {', '.join(str(r) for r in allowed)})"
    )


MODULES: Dict[str, Callable[[Dict[str, Any], ExecContext], ModuleResult]] = {
    "command": lambda a, c: _cmd_module("command", a, c),
    "shell": lambda a, c: _cmd_module("shell", a, c),
    "raw": lambda a, c: _cmd_module("raw", a, c),
    "script": lambda a, c: _cmd_module("shell", a, c),
    "copy": _copy_module,
    "template": _template_module,
    "file": _file_module,
    "stat": _stat_module,
    "find": _find_module,
    "git": _git_module,
    "uri": _uri_module,
    "set_fact": _set_fact_module,
    "debug": _debug_module,
    "fail": _fail_module,
    "assert": _assert_module,
    "asserted": _assert_module,
    "lineinfile": _lineinfile_module,
}

SUPPORTED_MODULES = sorted(MODULES.keys())


# ---------------------------------------------------------------- custom modules
#
# The built-in executor also runs custom modules under modules/, following the ansible
# protocol: args are fed as {"ANSIBLE_MODULE_ARGS": {...}} on **stdin**, the module prints
# one JSON to stdout, and we parse it into ModuleResult. The same module file therefore
# works on machines without ansible installed.


def _parse_module_json(text: str) -> Optional[Dict[str, Any]]:
    """Extract the result JSON from module stdout (ansible allows warning lines before it)."""
    s = (text or "").strip()
    if not s:
        return None
    i = s.find("{")
    if i < 0:
        return None
    try:
        return json.loads(s[i:])
    except ValueError:
        pass
    for line in s.splitlines():
        line = line.strip()
        if line.startswith("{") and line.endswith("}"):
            try:
                return json.loads(line)
            except ValueError:
                continue
    return None


def _module_argv(path: str, interpreter: str) -> List[str]:
    """Build the argv: prefer the shebang interpreter, then the exec bit, then sys.executable."""
    p = Path(path)
    if interpreter and Path(interpreter).exists():
        return [interpreter, str(p)]
    if os.access(str(p), os.X_OK):
        return [str(p)]
    return [sys.executable, str(p)]


def _run_module_file(path: str, args: Dict[str, Any], ctx: ExecContext,
                     interpreter: str = "") -> ModuleResult:
    """Execute a module file (ansible protocol: args on stdin, JSON on stdout)."""
    argv = _module_argv(path, interpreter)
    # Judge the interpreter as the *step* user: the service runs as root, so `os.access` says
    # yes to a venv under a 0750 app dir, and the failure then surfaces only at exec time as a
    # bare "[Errno 13] Permission denied: '/opt/clearflight/.venv/bin/python'".
    if ctx.run_user:
        problem = toolchain.check_executable(argv[0], ctx.run_user)
        if problem:
            return ModuleResult(
                failed=True, rc=126, backend="local",
                msg=(f"Cannot execute module {path}: its interpreter {argv[0]} {problem}. "
                     f"Custom modules run as {ctx.run_user} after the privilege drop; "
                     f"{toolchain.interpreter_hint(argv[0], ctx.run_user)}."))
    workdir = str(ctx.workspace or ".")
    Path(workdir).mkdir(parents=True, exist_ok=True)
    env = _sandbox_env(ctx.env, workdir=workdir, demoted=bool(ctx.run_user))
    env.update({k: str(v) for k, v in (getattr(ctx, "credential_refs", None) or {}).items()})
    env["CLEARFLIGHT_RUN_ID"] = ctx.run_id
    payload = json.dumps({"ANSIBLE_MODULE_ARGS": args}, ensure_ascii=False, default=str)
    # Some modules read env vars only, so feed both channels
    env["ANSIBLE_MODULE_ARGS"] = payload

    if ctx.cancel is not None and ctx.cancel.is_set():
        return ModuleResult(failed=True, rc=1, msg="Run was canceled", backend="local")
    try:
        proc = subprocess.Popen(
            argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace", bufsize=1, cwd=workdir, env=env,
            start_new_session=True,
            **ctx.demote_kwargs(),
        )
    except OSError as exc:
        return ModuleResult(failed=True, rc=127, backend="local",
                            msg=f"Cannot execute module {path}: {exc}")

    # Same bounded reader as `_stream`. `subprocess.run(capture_output=True)` had no byte limit
    # at all: a module printing 2 MB in one line came back as 2 MB (2.9.3 review 🟡7).
    limit = get_settings().max_output_bytes
    out_chunks: List[str] = []
    err_chunks: List[str] = []
    threads = [
        # stdout is the module protocol (one JSON object), not step output: streaming it into
        # the run log printed the whole result envelope -- invocation, arguments, nested
        # stdout -- as unrelated log lines. The step log gets the parsed `stdout` field below.
        threading.Thread(target=_pump, args=(proc.stdout, limit, out_chunks, "stdout", ctx, False),
                         daemon=True),
        threading.Thread(target=_pump, args=(proc.stderr, limit, err_chunks, "stderr", ctx),
                         daemon=True),
    ]
    for t in threads:
        t.start()

    def _feed():
        # In a thread: a module that ignores stdin leaves the pipe full, and a synchronous write
        # would block this process with the child already running.
        try:
            proc.stdin.write(payload)
            proc.stdin.close()
        except (BrokenPipeError, ValueError, OSError):
            pass                  # the module closed stdin on its own; the pump still drains

    threading.Thread(target=_feed, daemon=True).start()

    deadline = time.time() + ctx.timeout if ctx.timeout and ctx.timeout > 0 else None
    canceled = False
    timed_out = False
    while proc.poll() is None:
        # A custom module can run for minutes; checking cancel only before the start meant a
        # cancelled run kept it alive until it finished on its own.
        if ctx.cancel is not None and ctx.cancel.is_set():
            canceled = True
            _kill(proc)
            break
        if deadline and time.time() > deadline:
            timed_out = True
            _kill(proc)
            break
        time.sleep(0.1)
    for t in threads:
        t.join(timeout=5)

    out, err = "".join(out_chunks), "".join(err_chunks)
    if canceled:
        return ModuleResult(failed=True, rc=130, stdout=out, stderr=err, backend="local",
                            msg="Run was canceled")
    if timed_out:
        return ModuleResult(failed=True, rc=124, stdout=out, stderr=err, backend="local",
                            msg=f"Execution timed out (>{ctx.timeout}s)")
    proc_rc = proc.poll()
    if proc_rc is None:                                   # SIGKILL did not land yet
        proc_rc = -9

    data = _parse_module_json(out)
    if data is None:
        msg = (err.strip() or out.strip() or f"Module exit code {proc_rc}")
        return ModuleResult(failed=proc_rc != 0, rc=proc_rc,
                            stdout=out, stderr=err, msg=msg, backend="local")

    # `AnsibleModule` echoes its own arguments back under `invocation`, secrets included
    # (`token`, `password`). Nothing reads it, the shim path has no such key, and whatever
    # remains in `data` is persisted as the register value -- so a module that happens to find
    # ansible on its interpreter must not leak an argument list into the run record.
    data.pop("invocation", None)
    msg = str(data.pop("msg", "") or "")
    failed = bool(data.pop("failed", False)) or proc_rc != 0
    changed = bool(data.pop("changed", False))
    rc = data.pop("rc", proc_rc)
    try:
        rc = int(rc)
    except (TypeError, ValueError):
        rc = proc_rc
    # Same split as the ansible backend (`_finish`): these three keys are the step's result
    # streams, not register data, and for clearflight_python_script they carry the script's
    # own output while stdout of the module process is only the JSON envelope.
    stdout = str(data.pop("stdout", "") or "")
    stderr = str(data.pop("stderr", "") or "")
    if failed and not msg:
        msg = stderr.strip() or err.strip() or f"Module exit code {proc_rc}"
    return ModuleResult(rc=rc, stdout=stdout, stderr=stderr, changed=changed, failed=failed,
                        msg=msg, data=data, backend="local")


def _custom_module(name: str, args: Any, ctx: ExecContext) -> Optional[ModuleResult]:
    """Run a custom module under modules/; returns None when the name is not a custom module."""
    from .modules import find, resolve_interpreter

    info = find(name)
    if info is None:
        return None
    return _run_module_file(info.path, _norm_args(args), ctx,
                            interpreter=resolve_interpreter(info))


def can_execute(module: str) -> bool:
    """Whether the built-in executor can run this module (built in or a same-named file under modules/)."""
    from .modules import is_custom

    name = str(module or "").split(".")[-1]
    return name in MODULES or is_custom(name)


# ---------------------------------------------------------------- public API


def execute(module: str, args: Any, ctx: ExecContext) -> ModuleResult:
    """Execute one module execution."""
    name = str(module).split(".")[-1]
    fn = MODULES.get(name)
    start = time.time()
    if fn is None:
        custom = _custom_module(name, args, ctx)
        if custom is not None:
            custom.duration_ms = custom.duration_ms or int((time.time() - start) * 1000)
            custom.backend = "local"
            return custom
        dirs = ", ".join(str(d) for d in get_settings().module_dirs)
        return ModuleResult(
            failed=True, rc=127, duration_ms=0,
            msg=(f"Built-in executor does not support module: {module}"
                 f" (built-in modules: {', '.join(SUPPORTED_MODULES)};"
                 f" put custom modules under: {dirs})"),
        )
    try:
        res = fn(args, ctx)
    except TimeoutError_ as exc:
        res = ModuleResult(failed=True, rc=124, msg=str(exc))
    except Exception as exc:
        res = ModuleResult(failed=True, rc=1, msg=f"{type(exc).__name__}: {exc}")
    res.duration_ms = res.duration_ms or int((time.time() - start) * 1000)
    res.backend = "local"
    return res


def run_playbook(path: str, ctx: ExecContext) -> ModuleResult:
    """Run a (simple) ansible playbook yaml with the built-in executor.

    Supported structure: `[{hosts: ..., tasks: [{name, <module>: args}]}]`.
    """
    p = Path(_abs(path, ctx))
    if not p.exists():
        return ModuleResult(failed=True, rc=1, msg=f"Playbook not found: {p}")
    try:
        doc = yaml.safe_load(p.read_text(encoding="utf-8"))
    except Exception as exc:
        return ModuleResult(failed=True, rc=1, msg=f"Failed to parse playbook: {exc}")

    plays = doc if isinstance(doc, list) else [doc]
    tasks: List[Dict[str, Any]] = []
    play_vars: Dict[str, Any] = {}
    for play in plays:
        if not isinstance(play, dict):
            continue
        for k, v in (play.get("vars") or {}).items():
            play_vars[k] = v
        for t in play.get("tasks", []) or []:
            if isinstance(t, dict):
                tasks.append(t)
        for t in play.get("handlers", []) or []:
            pass  # the built-in executor ignores handlers

    # Play-level vars take part in rendering too (equivalent to play vars + extra vars)
    base_ctx = dict(ctx.variables)
    for k, v in list(play_vars.items()):
        play_vars[k] = templating.render_value(v, {**base_ctx, **play_vars})
    var_ctx = {**base_ctx, **play_vars}

    agg_out: List[str] = []
    agg_err: List[str] = []
    changed = False
    for t in tasks:
        if ctx.cancel is not None and ctx.cancel.is_set():
            return ModuleResult(failed=True, rc=130, msg="Canceled", stdout="\n".join(agg_out))
        tname = t.get("name", "task")
        keys = [k for k in t.keys() if k not in _TASK_RESERVED]
        if not keys:
            continue
        module = keys[0]
        raw_args = t[module]
        args = raw_args if isinstance(raw_args, (dict, str)) else {"_raw_params": raw_args}
        # Render {{ var }} inside the playbook with the current variable context
        args = templating.render_value(args, var_ctx)
        ctx.log(f"TASK [{tname}] {module}", "meta")
        res = execute(module, args, ctx)
        agg_out.append(res.stdout)
        agg_err.append(res.stderr)
        changed = changed or res.changed
        if res.failed and not t.get("ignore_errors"):
            return ModuleResult(
                failed=True, rc=res.rc or 1, changed=changed,
                stdout="\n".join(x for x in agg_out if x),
                stderr="\n".join(x for x in agg_err if x),
                msg=f"Playbook task failed [{tname}]: {res.msg}",
            )
    return ModuleResult(
        changed=changed,
        stdout="\n".join(x for x in agg_out if x),
        stderr="\n".join(x for x in agg_err if x),
        msg=f"Playbook finished, {len(tasks)} tasks",
        data={"tasks": len(tasks), "playbook": str(p)},
    )


_TASK_RESERVED = {
    "name", "when", "register", "ignore_errors", "notify", "tags", "loop", "with_items",
    "become", "vars", "until", "retries", "delay", "delegate_to", "run_once", "block",
    "rescue", "always", "environment", "no_log", "changed_when", "failed_when", "args",
}
