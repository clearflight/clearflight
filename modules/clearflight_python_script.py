#!/usr/bin/python3
# -*- coding: utf-8 -*-
"""clearflight custom module: clearflight_python_script

Run a Python script from a **git repository** as a first-class step of a workflow.

Why this module exists: `shell` is a great lowest common denominator and a poor place for real
logic. A release-number parser, a changelog generator, a smoke test that needs three API calls
and one retry -- all of that is a hundred lines of quoting in shell and twenty lines of Python.
This module is the Python equivalent of a Jenkins Groovy job: the script is a *participant* in
the run, not a black box.

What the script can see (all through `import clearflight`, provided by the platform):

    clearflight.vars / clearflight.params        # workflow vars + the parameters chosen at launch
    clearflight.steps["checkout"]       # result of an earlier step (rc, stdout, outputs, ...)
    clearflight.input("reason")         # value submitted to a manual-input gate
    clearflight.credential("registry")  # only credentials the step declares in `credentials:`
    clearflight.set_output(...)         # publish a value as ctx.steps.<name>.outputs.<key>
    clearflight.log(...) / clearflight.fail(...) # structured log line / fail the step with a readable message

Threat model (read this before using it): the script is arbitrary third-party code, so the
question is not "is it safe" but "what can it reach when it is wrong or hostile". Four layers,
each of which stands on its own:

1. **One reviewed repository + host allowlist** -- the repository URL is configured centrally
   (``modules.python_script.repo`` in config.yaml / ``CLEARFLIGHT_PY_SCRIPT_REPO``) and a workflow
   only names ``ref`` + ``script``: users add their own scripts to that repository through its
   normal review process and cannot point a step at an unreviewed repository. The URL must still
   be ``http(s)`` and its host must be in ``CLEARFLIGHT_PY_SCRIPT_ALLOWED_HOSTS``; an empty list
   means "nothing is allowed" (secure default). ``file://`` only when listed.
2. **Commit pinning** -- a full sha is required unless ``allow_unpinned: true``; after fetching,
   HEAD is compared with the requested sha, so a server that cannot serve it fails the step
   instead of quietly running the branch tip. The resolved sha is returned for replay.
3. **System protection** (``protect_system: true``, default) -- the script runs in a mount
   namespace where ``/`` is mounted read-only and only the workspace (plus a private ``/tmp``)
   is writable. That is what stops ``pip install``, a rewrite of ``sitecustomize.py`` or an edit
   of ``/etc/ld.so.preload``: the Python installation it runs on cannot be modified.
4. **Process policy** -- the network and subprocesses are **open by default**, because that is what
   this module is for: an administrator writing the custom behaviour a pipeline needs (call an
   internal API, run the tool the vendor only ships as a binary, post a result). ``ctypes`` stays
   off. ``allow_network: false`` / ``allow_subprocess: false`` close either one, and closing is a
   hard guarantee -- the step fails when the host cannot provide the namespace rather than running
   with more access than asked for. Resource ceilings are always on:
   ``RLIMIT_CPU/AS/FSIZE/NOFILE`` and ``RLIMIT_CORE=0``. Every switch that departs from the default
   is recorded in ``security_warnings`` so a reviewer sees it in the run record.

   With subprocesses enabled the boundary is the kernel, not the audit hook: children inherit the
   mount namespace (system read-only), the rlimits and the demoted uid, but the hook only sees the
   Python process that starts them. A child that calls ``setsid`` also leaves the timeout's process
   group, so keep commands bounded.

   None of this widens what the script can *take*: the service environment never reaches it
   (``CLEARFLIGHT_DB_URL`` and friends are not inherited), credentials exist only for the ones the
   step declares, and the system stays read-only under ``protect_system``.

Credentials: the module receives the step's bound credentials from the engine, hands them to the
script through a 0600 file that the SDK reads and unlinks before the first line of user code, and
never puts them in argv, in the environment or in ``context.json``. Values are registered with
the run's redaction table, so a script that prints one gets ``********`` in the log.

Residual risk: this is process + namespace isolation, not a VM. A kernel bug, or a step that
turns on ``allow_native``, can still reach the host. Run the service as a non-root user, keep the
allowlist narrow, and restrict who may use the module through the release policy
(``forbid_module``). See README.md for how to run Python scripts from a git repository.
"""
from __future__ import annotations

import json
import os
import re
import resource
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

DOCUMENTATION = """
module: clearflight_python_script
short_description: Run a Python script from a git repository as a programmable workflow step
description:
  - Clones only the requested ref of the centrally configured script repository (shallow, no
    submodules, no hooks) - the repository URL lives in config.yaml
    (modules.python_script.repo), not in the workflow, so all script code goes through one
    reviewed repository - then runs one Python file from it in a separate process with resource
    limits, a read-only system, and network and subprocess access (each switchable off per step).
  - The script can read the run context through C(import clearflight) - variables, launch parameters,
    earlier step results, manual-input values - and the credentials the step declares, and can
    publish outputs for later steps. Unlike C(shell), the script is part of the workflow rather
    than a black box.
  - Fetching and executing use different environments, so the git token is never visible to the
    script. Credential values reach the script through a 0600 file that is unlinked before its
    first line runs, never through argv or the environment.
  - Returns the resolved commit sha, the script path and its sha256 so the run record identifies
    exactly which code executed.
x-clearflight-context: true
options:
  ref:
    description: Full commit sha (40 or 64 hex, recommended), tag or branch name. Tags and
      branches require allow_unpinned=true because they can move.
    type: str
    required: true
  script:
    description: Path of the Python file inside the repository, e.g. scripts/report.py
    type: str
    required: true
  args:
    description: Arguments passed to the script (a list, or a shell-like string)
    type: raw
    default: []
  context:
    description:
      - Whether to run the script through the platform launcher that provides C(import clearflight).
      - C(auto) uses the context when the step was given one and runs the file directly
        otherwise; C(require) fails when there is no context (useful to catch a workflow copied
        to an installation that does not provide it); C(off) runs the file directly and never
        provides C(import clearflight).
      - Quote the value when it is C(off) -- YAML 1.1 reads an unquoted C(off) (and C(no)) as
        the boolean false before this module ever sees it. The module maps that boolean back, but
        C("off") in quotes states the intent instead of relying on the mapping.
    type: str
    default: auto
  token:
    description: Access token for a private repository. Prefer token_env so the value does not
      end up in the workflow file.
    type: str
    default: ""
  token_env:
    description: Name of the environment variable holding the token (takes precedence over token)
    type: str
    default: ""
  token_user:
    description: Username used in the HTTP basic auth header; GitLab wants oauth2, GitHub accepts
      any name
    type: str
    default: oauth2
  allow_unpinned:
    description: Allow a tag or branch as ref (it can move between runs)
    type: bool
    default: false
  protect_system:
    description:
      - Mount the system read-only for this process (default), so the script cannot modify the
        Python installation, site-packages, /etc or any other system path. Only the workspace and
        a private /tmp stay writable.
      - Requires unshare(1) and mount privileges. When the host cannot provide a mount namespace
        the step fails instead of silently running with a writable system; set this to false to
        accept that risk on such a host.
      - The privileges that matter belong to the account this module process runs as, which the
        execution backend chooses (with ansible, inventory `remote_user` or ansible-runner's
        `run_user`), not to the account that started the API. The failure message reports the
        identity it actually had, so the fix is applied to the right account.
    type: bool
    default: true
  allow_network:
    description:
      - Let the script use the network. It is on by default, because the module exists so that an
        administrator can write custom behaviour (call an API, pull data, post a result), and a
        script that cannot reach anything cannot do that.
      - Set it to false to put the script in an empty network namespace. That is a hard guarantee.
        It requires unshare(1), and the step fails if the kernel cannot create the namespace
        rather than running with more access than requested.
    type: bool
    default: true
  allow_subprocess:
    description:
      - Let the script start processes through `subprocess`. It is on by default, for the same
        reason the network is - custom behaviour usually means running a tool that only ships
        as a binary.
      - Direct `os` process APIs (`os.system`, `os.popen`, `os.exec*`, `os.spawn*`, `os.fork*`,
        `os.posix_spawn*`) are always refused, even when this is true; use `subprocess` if a
        child process is really needed.
      - Set it to false to refuse every spawn at the call site (the Python audit hook). Children
        inherit the read-only system, the rlimits and the demoted user either way, so this switch
        decides whether the script may start a process, not what that process can reach.
    type: bool
    default: true
  allow_native:
    description: Let the script load native code through ctypes. Off by default - ctypes is the
      documented way around the Python-level guard, so enabling it moves the whole boundary onto
      the mount namespace and rlimits.
    type: bool
    default: false
  writable_paths:
    description: Extra directories the script may write to, relative to the workspace (or absolute
      paths inside it). The workspace itself is always writable; anything outside it is refused -
      use the workspace, that is where artifacts are collected from.
    type: list
    default: []
  run_as:
    description: Run the script as this user. The module process itself must be root to switch
      identity -- with the ansible backend that is the account ansible connects as, not the
      account that started the API service.
    type: str
    default: ""
  env:
    description: Extra environment variables for the script (the only variables it sees, besides
      PATH/HOME/LANG/TZ)
    type: dict
    default: {}
  workdir:
    description: Working directory for the script. Empty or "workspace" means the run workspace
      root (so files written by the script are collected as artifacts as usual); "repo" means the
      read-only checkout, for scripts that resolve data files relative to their own repository.
      Any other value is a path relative to the workspace and may not escape it.
    type: str
    default: ""
  timeout:
    description: Seconds before the process group is killed (SIGTERM, then SIGKILL)
    type: int
    default: 300
  python:
    description: Interpreter used to run the script
    type: str
    default: ""
  max_memory_mb:
    description: RLIMIT_AS for the script
    type: int
    default: 512
  max_repo_mb:
    description: Refuse a checkout larger than this
    type: int
    default: 256
  max_output_bytes:
    description: Truncate stdout / stderr at this size. Truncation is marked on stderr and recorded
      in security_warnings -- a log that stops mid-line must not read as a complete one.
    type: int
    default: 1048576
  expected_sha256:
    description: Fail unless the script content hashes to this value
    type: str
    default: ""
  cleanup:
    description: Delete the checkout when the step finishes. Off by default - later steps in the
      same run reuse it and the workspace is cleaned up with the run directory. Leave it on only
      if disk pressure matters more than reuse.
    type: bool
    default: false
author: clearflight
"""

EXAMPLES = """
# The repository URL is set once in config.yaml (modules.python_script.repo) and is deliberately
# not an option here. Every step below names only ref + script inside that reviewed repository.

# A script that behaves like a job: reads the run, uses a credential, publishes a result
- name: build image tag
  module: clearflight_python_script
  credentials: [registry]
  args:
    ref: 4f2a9c1e8b7d6a5f4e3d2c1b0a9f8e7d6c5b4a39
    script: scripts/tag.py
  # scripts/tag.py:
  #   import clearflight
  #   sha = clearflight.steps["checkout"]["commit"][:7]
  #   tag = f"{clearflight.var('image')}:{sha}"
  #   clearflight.credential("registry", "password")     # use it, never print it
  #   clearflight.set_output("tag", tag)                 # -> {{ step_name.outputs.tag }}
  #   clearflight.log(f"tagged {tag}")

# Pinned commit, offline, arguments from the workflow vars
- name: build report
  module: clearflight_python_script
  args:
    ref: 4f2a9c1e8b7d6a5f4e3d2c1b0a9f8e7d6c5b4a39
    script: scripts/report.py
    args: ["--since", "{{ git_tag }}", "--out", report.json]

# Private repository: the token comes from a credential via the step env, never from the YAML
- name: deploy check
  module: clearflight_python_script
  args:
    ref: v1.4.0
    allow_unpinned: true
    script: scripts/deploy_check.py
    token_env: GIT_TOKEN
  env:
    GIT_TOKEN: "{{ cred.git_tools.token }}"

# The network is available by default; this script calls an API and writes an artifact
- name: sync
  module: clearflight_python_script
  args:
    ref: 9b8c7d6e5f4a3b2c1d0e9f8a7b6c5d4e3f2a1b0c
    script: scripts/sync.py
    workdir: workspace
  artifacts: ["out/*.json"]

# A step that must not be able to reach anything closes it explicitly
- name: offline checksum
  module: clearflight_python_script
  args:
    ref: 9b8c7d6e5f4a3b2c1d0e9f8a7b6c5d4e3f2a1b0c
    script: scripts/checksum.py
    allow_network: false
    allow_subprocess: false

# Running the vendor's CLI: the child inherits the read-only system, the rlimits and the user
- name: sign
  module: clearflight_python_script
  args:
    ref: 9b8c7d6e5f4a3b2c1d0e9f8a7b6c5d4e3f2a1b0c
    script: scripts/sign.py
  # sign.py: subprocess.run(["vendor/sign", "--in", "artifact.tar"], check=True)
"""

RETURN = """
commit:
  description: The commit actually checked out (full sha)
  type: str
  returned: success
repo:
  description: Repository URL with any userinfo removed
  type: str
  returned: always
ref:
  description: The ref that was requested
  type: str
  returned: always
script:
  description: Path of the executed file inside the repository
  type: str
  returned: success
sha256:
  description: sha256 of the executed file (pins the exact content)
  type: str
  returned: success
rc:
  description: Exit code of the script
  type: int
  returned: success
stdout:
  description: Captured stdout (truncated at max_output_bytes)
  type: str
  returned: always
stderr:
  description: Captured stderr (truncated at max_output_bytes)
  type: str
  returned: always
outputs:
  description: Values the script published with clearflight.set_output(), visible to later steps as
    ctx.steps.<step>.outputs.<key>
  type: dict
  returned: success
artifacts:
  description: Files the script registered with clearflight.artifact()
  type: list
  returned: success
context:
  description: Whether the run context (`import clearflight`) was provided
  type: bool
  returned: success
sandbox:
  description: What was actually enforced - system_protected, network_isolated, subprocess_allowed,
    native_allowed
  type: dict
  returned: success
network_isolated:
  description: Whether the script ran in an empty network namespace
  type: bool
  returned: success
pinned:
  description: Whether the ref was an immutable commit sha
  type: bool
  returned: always
duration_ms:
  description: Wall clock duration
  type: int
  returned: always
security_warnings:
  description: Security-relevant observations (unpinned ref, shared network, subprocess allowed, ...)
  type: list
  returned: always
"""

# ---------------------------------------------------------------------------
# Compatibility shim: use the official AnsibleModule when ansible is available,
# otherwise a minimal stand-in. Do not modify this block.
# ---------------------------------------------------------------------------
try:
    from ansible.module_utils.basic import AnsibleModule
except ImportError:  # pragma: no cover - only used when ansible is absent

    def _load_args() -> dict:
        raw = os.environ.get("ANSIBLE_MODULE_ARGS", "")
        if not raw and not sys.stdin.isatty():
            raw = sys.stdin.read()
        if not raw:
            return {}
        try:
            data = json.loads(raw)
        except ValueError:
            return {}
        if isinstance(data, dict):
            return data.get("ANSIBLE_MODULE_ARGS") or data
        return {}

    class AnsibleModule:  # type: ignore[no-redef]
        """Minimal AnsibleModule: read args from stdin/env, emit JSON on stdout."""

        def __init__(self, argument_spec=None, supports_check_mode=False, **_kw):
            args = _load_args()
            self.check_mode = bool(args.get("_ansible_check_mode", False))
            self.params = {}
            for key, opt in (argument_spec or {}).items():
                opt = opt or {}
                if key not in args or args[key] is None:
                    if opt.get("required"):
                        self._emit(failed=True, msg=f"Missing required argument: {key}")
                    self.params[key] = opt.get("default")
                    continue
                val = args[key]
                if "choices" in opt and val not in opt["choices"]:
                    self._emit(failed=True, msg=f"{key} must be one of {opt['choices']}, got {val!r}")
                self.params[key] = val

        def _emit(self, **kw):
            kw.setdefault("changed", False)
            print(json.dumps(kw, ensure_ascii=False))
            raise SystemExit(1 if kw.get("failed") else 0)

        def exit_json(self, **kw):
            self._emit(failed=False, **kw)

        def fail_json(self, **kw):
            self._emit(failed=True, **kw)


# ---------------------------------------------------------------------------
# Policy: which repositories may be fetched at all
# ---------------------------------------------------------------------------

#: Environment variable read by the module. The service injects it from
#: `modules.python_script.allowed_hosts` (config.yaml) or `CLEARFLIGHT_PY_SCRIPT_ALLOWED_HOSTS`.
ALLOWED_HOSTS_ENV = "CLEARFLIGHT_PY_SCRIPT_ALLOWED_HOSTS"

#: The single reviewed repository every step fetches from. Injected from
#: `modules.python_script.repo` (config.yaml) or `CLEARFLIGHT_PY_SCRIPT_REPO`; never a step option.
REPO_ENV = "CLEARFLIGHT_PY_SCRIPT_REPO"

#: Git only ever speaks http(s) from here; `file` is added explicitly when allowed.
_BASE_PROTOCOLS = "https:http"

#: A *full* sha only. An abbreviated sha is ambiguous (two objects can share eight hex digits)
#: and the fetch path cannot resolve it reliably, so it is refused rather than guessed at.
_COMMIT_RE = re.compile(r"^(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})$")
_SHORT_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,39}$")
_MAX_SCRIPT_BYTES = 1024 * 1024


class Denied(Exception):
    """A policy check rejected the request (message is shown to the user as-is)."""


def _allowed_hosts() -> List[str]:
    """Host allowlist from the environment (comma or whitespace separated).

    An empty value means **nothing is allowed**. That is deliberate: a module that fetches and
    executes arbitrary code should not be usable by accident on a fresh install.
    """
    raw = os.environ.get(ALLOWED_HOSTS_ENV, "") or ""
    return [h.strip().lower() for h in re.split(r"[,\s]+", raw) if h.strip()]


def _host_allowed(host: str, allowlist: List[str]) -> bool:
    for pattern in allowlist:
        if pattern == "*":
            return True
        if pattern.startswith("*."):
            # `*.corp.com` matches a.corp.com and a.b.corp.com, but not corp.com itself
            if host.endswith(pattern[1:]) and host != pattern[2:]:
                return True
        elif host == pattern:
            return True
    return False


def _configured_repo() -> str:
    """The centrally configured script repository URL.

    Deliberately not a module option: workflows only name `ref` + `script`, so a step cannot
    point at an unreviewed repository. The service injects the value from config.yaml.
    """
    raw = (os.environ.get(REPO_ENV) or "").strip()
    if not raw:
        raise Denied(
            "no script repository is configured: set modules.python_script.repo in config.yaml "
            f"(or {REPO_ENV}) to the reviewed scripts repository; workflows only pass ref and "
            "script")
    return raw


def _parse_repo(raw: str) -> Tuple[str, str, str]:
    """Validate the URL and return (normalised url, scheme, host).

    Rejecting rather than sanitising: a git URL is passed to `git remote add`, so anything that
    could be read as an option (`-u...`), any embedded credential, and any non-http scheme is a
    hard error with a message that says what to do instead.
    """
    url = (raw or "").strip()
    if not url:
        raise Denied("repo is required")
    if url.startswith("-"):
        raise Denied("repo must be a URL, not a path or an option (leading '-' is rejected)")
    if any(c.isspace() or ord(c) < 32 for c in url):
        raise Denied("repo contains whitespace or control characters")

    m = re.match(r"^([A-Za-z][A-Za-z0-9+.-]*)://", url)
    if not m:
        raise Denied("repo must be an absolute URL such as https://git.example.com/team/tool.git")
    scheme = m.group(1).lower()
    if scheme not in ("http", "https", "file"):
        raise Denied(f"unsupported URL scheme {scheme!r}; only http(s) is allowed "
                     f"(git://, ssh://, ext:: are rejected on purpose)")

    rest = url[m.end():]
    if "@" in rest.split("/")[0]:
        raise Denied("repo must not embed credentials (user:token@host); pass token_env instead "
                     "- a URL ends up in logs and in the workflow file")
    host = rest.split("/")[0].split(":")[0].lower()

    allowlist = _allowed_hosts()
    if not allowlist:
        # Checked before the scheme so an unconfigured instance gets one clear message instead of
        # "file:// is disabled" (which reads like a working default).
        raise Denied(
            f"no repository host is allowed: set {ALLOWED_HOSTS_ENV} (or "
            "modules.python_script.allowed_hosts in config.yaml) to the git hosts this "
            f"installation trusts, for example {ALLOWED_HOSTS_ENV}=git.example.com")

    if scheme == "file":
        # Local paths bypass every network control, so they are opt-in by name
        if "file" not in allowlist:
            raise Denied("file:// repositories are disabled; add the literal token `file` to "
                         f"{ALLOWED_HOSTS_ENV} only on a test instance")
        if not rest:
            raise Denied("file:// must point at a repository path")
        return url, scheme, "file"

    if not _host_allowed(host, allowlist):
        raise Denied(f"repository host {host!r} is not in {ALLOWED_HOSTS_ENV} "
                     f"(allowed: {', '.join(allowlist)})")
    return url, scheme, host


def _is_commit(ref: str) -> bool:
    return bool(_COMMIT_RE.match(ref or ""))


def _check_ref(ref: str, allow_unpinned: bool) -> Tuple[str, List[str]]:
    """Return (ref, warnings). Only a full commit sha counts as pinned."""
    value = (ref or "").strip()
    if not value:
        raise Denied("ref is required (a commit sha is strongly preferred)")
    if value.startswith("-") or any(c.isspace() or ord(c) < 32 for c in value):
        raise Denied("ref contains characters git would read as an option")
    if _is_commit(value):
        return value, []
    if _SHORT_SHA_RE.match(value):
        raise Denied(f"ref {value!r} is an abbreviated sha; pass the full 40-character sha. A "
                     f"short sha is ambiguous and cannot be fetched reliably, so it would leave "
                     f"the step guessing which commit it ran")
    if not allow_unpinned:
        raise Denied(
            f"ref {value!r} is not a commit sha. Branches and tags move, so a scheduled run "
            "would execute different code than the one before it. Pin a full commit sha, or set "
            "allow_unpinned: true if you accept that trade-off")
    return value, [f"ref {value!r} is a tag or branch and can move; pin a commit sha to make "
                   f"this step reproducible"]


def _redact_url(url: str) -> str:
    """Drop query/fragment and any userinfo before the URL reaches results or logs."""
    base = re.sub(r"^([A-Za-z][A-Za-z0-9+.-]*://)[^/]*@", r"\1", url)
    return base.split("?", 1)[0].split("#", 1)[0]


# ---------------------------------------------------------------------------
# Git
# ---------------------------------------------------------------------------

#: Applied to every git invocation: no user/system config, no hooks, no fsmonitor, no prompts.
#: `protocol.file.allow` stays off unless the file:// scheme was explicitly allowlisted, so a
#: submodule or an `insteadOf` entry cannot turn a remote fetch into a local file read.
_GIT_CONFIG = [
    "-c", "core.hooksPath=/dev/null",
    "-c", "core.fsmonitor=false",
    "-c", "core.symlinks=true",
    "-c", "submodule.recurse=false",
    "-c", "advice.detachedHead=false",
]


def _git_config(scheme: str) -> List[str]:
    return [*_GIT_CONFIG,
            "-c", f"protocol.file.allow={'always' if scheme == 'file' else 'never'}"]


def _git_env(protocols: str, home: Path, token: str = "", token_user: str = "") -> Dict[str, str]:
    """Minimal environment for git.

    `GIT_ALLOW_PROTOCOL` makes git itself refuse anything outside the allowlist, which covers
    redirects and `insteadOf` tricks. The token travels as a config entry in the environment:
    it never appears in argv (`ps`), in the remote URL, or in `.git/config`.
    """
    env = {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "HOME": str(home),
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_ALLOW_PROTOCOL": protocols,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_ASKPASS": "/bin/false",
        "LC_ALL": "C",
        "TMPDIR": str(home),
    }
    if token:
        import base64

        cred = base64.b64encode(f"{token_user or 'oauth2'}:{token}".encode()).decode()
        env.update({
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "http.extraHeader",
            "GIT_CONFIG_VALUE_0": f"Authorization: Basic {cred}",
        })
    return env


def _run_git(args: List[str], cwd: Path, env: Dict[str, str], timeout: int,
             label: str, scheme: str = "https") -> Tuple[int, str, str]:
    cmd = ["git", *_git_config(scheme), *args]
    try:
        proc = subprocess.run(cmd, cwd=str(cwd), env=env, capture_output=True, text=True,
                              encoding="utf-8", errors="replace",
                              timeout=timeout, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        raise Denied(f"git {label} timed out (>{timeout}s)")
    except OSError as exc:
        raise Denied(f"cannot run git: {exc}")
    return proc.returncode, proc.stdout or "", proc.stderr or ""


def _slug(url: str, ref: str) -> str:
    import hashlib

    h = hashlib.sha1(f"{url}|{ref}".encode()).hexdigest()[:10]
    tail = re.sub(r"[^A-Za-z0-9_.-]", "_", ref)[:24]
    return f"{h}-{tail}"


def _checkout_size_mb(root: Path) -> float:
    total = 0
    for dirpath, _dirnames, filenames in os.walk(root):
        for name in filenames:
            try:
                total += os.lstat(os.path.join(dirpath, name)).st_size
            except OSError:
                continue
    return total / (1024 * 1024)


def _ensure_checkout(url: str, scheme: str, ref: str, dest: Path, token: str, token_user: str,
                     timeout: int, max_repo_mb: int) -> Tuple[Path, str, bool]:
    """Fetch under an advisory lock: stages run in parallel, and two steps on the same repo@ref
    would otherwise rmtree and re-fetch the same directory at the same time."""
    import fcntl

    dest.parent.mkdir(parents=True, exist_ok=True)
    lock_path = dest.parent / f".{dest.name}.lock"
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        return _checkout_locked(url, scheme, ref, dest, token, token_user, timeout, max_repo_mb)
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _checkout_locked(url: str, scheme: str, ref: str, dest: Path, token: str, token_user: str,
                     timeout: int, max_repo_mb: int) -> Tuple[Path, str, bool]:
    """Shallow-fetch exactly one ref into `dest`. Returns (path, commit, reused)."""
    if (dest / ".git").exists():
        rc, out, _ = _run_git(["rev-parse", "HEAD"], dest,
                              _git_env(_BASE_PROTOCOLS, dest.parent), 30, "rev-parse", scheme)
        found = out.strip() if rc == 0 else ""
        if found and (not _is_commit(ref) or found.lower().startswith(ref.lower())):
            # A previous step in the same run already fetched this exact ref
            return dest, found, True
        # Directory name collided (the ref is truncated in the slug) or the checkout is broken:
        # start over rather than hand back code the caller did not ask for.
        _unlock(dest)
        shutil.rmtree(dest, ignore_errors=True)

    if dest.exists():
        shutil.rmtree(dest, ignore_errors=True)
    dest.mkdir(parents=True, exist_ok=True)

    protocols = _BASE_PROTOCOLS + (":file" if scheme == "file" else "")
    env = _git_env(protocols, dest.parent, token=token, token_user=token_user)

    rc, _, err = _run_git(["init", "-q", "--template="], dest, env, 30, "init", scheme)
    if rc != 0:
        raise Denied(f"git init failed: {err.strip()[:300]}")
    rc, _, err = _run_git(["remote", "add", "origin", url], dest, env, 30, "remote add", scheme)
    if rc != 0:
        raise Denied(f"git remote add failed: {err.strip()[:300]}")

    # --no-tags: do not follow tag refs we did not ask for; --depth 1: history is not the point
    rc, _, err = _run_git(["fetch", "--depth", "1", "--no-tags", "origin", ref], dest, env,
                          timeout, "fetch", scheme)
    if rc != 0 and _is_commit(ref):
        # Some servers refuse to serve an arbitrary sha (uploadpack.allowReachableSHA1InWant).
        # A full fetch still gives a correct checkout, just slower.
        rc2, _, err2 = _run_git(["fetch", "--no-tags", "origin"], dest, env, timeout,
                                "fetch (full)", scheme)
        if rc2 != 0:
            raise Denied(f"git fetch failed: {err2.strip()[:300] or err.strip()[:300]}")
        rc = 0
    elif rc != 0:
        raise Denied(f"git fetch failed for ref {ref!r}: {err.strip()[:300]}")

    # A full sha is checked out by name: after the full-fetch fallback FETCH_HEAD points at the
    # branch tip rather than the requested commit, and checking out the tip would run the wrong
    # code (the sha comparison further down is the backstop, this is the correct path).
    target = ref if _is_commit(ref) else "FETCH_HEAD"
    rc, _, err = _run_git(["checkout", "-q", "--detach", target], dest, env, 60,
                          "checkout", scheme)
    if rc != 0 and target != "FETCH_HEAD":
        rc, _, err = _run_git(["checkout", "-q", "--detach", "FETCH_HEAD"], dest, env, 60,
                              "checkout", scheme)
    if rc != 0:
        raise Denied(f"git checkout failed: {err.strip()[:300]}")

    rc, out, _ = _run_git(["rev-parse", "HEAD"], dest, env, 30, "rev-parse", scheme)
    commit = out.strip() if rc == 0 else ""
    if not _is_commit(commit):
        raise Denied("could not resolve HEAD after checkout")

    # A pinned ref is a promise about *which* code runs. The fallback path above (a full fetch
    # followed by FETCH_HEAD) happily checks out the branch tip when the server cannot serve the
    # requested sha, so without this comparison a typo'd or unknown sha would silently execute
    # whatever HEAD happened to be -- the exact failure this module is supposed to prevent.
    if _is_commit(ref) and commit.lower() != ref.lower():
        raise Denied(f"requested commit {ref} was not fetched: HEAD is {commit}. The repository "
                     f"does not contain that commit (or the server refused to serve it); refusing "
                     f"to run code that does not match the pinned ref")

    size = _checkout_size_mb(dest)
    if size > max_repo_mb:
        shutil.rmtree(dest, ignore_errors=True)
        raise Denied(f"checkout is {size:.0f} MB, over the {max_repo_mb} MB limit "
                     "(raise max_repo_mb only if the repository is known to be that large)")
    return dest, commit, False


def _unlock(root: Path) -> None:
    """Restore directory write permissions so a locked-down checkout can be removed."""
    for dirpath, dirnames, _filenames in os.walk(root):
        for name in dirnames:
            try:
                os.chmod(os.path.join(dirpath, name), 0o755)
            except OSError:
                pass


def _lock_down(root: Path) -> None:
    """Make the checkout read-only so the script cannot rewrite the code it is running."""
    for dirpath, dirnames, filenames in os.walk(root):
        for name in filenames:
            try:
                p = os.path.join(dirpath, name)
                if not os.path.islink(p):
                    os.chmod(p, 0o555)
            except OSError:
                continue
        for name in dirnames:
            try:
                os.chmod(os.path.join(dirpath, name), 0o555)
            except OSError:
                continue
    try:
        os.chmod(root, 0o555)
    except OSError:
        pass


# ---------------------------------------------------------------------------
# Script resolution
# ---------------------------------------------------------------------------


def _resolve_script(root: Path, rel: str) -> Path:
    """Locate the script and refuse anything that escapes the checkout.

    `.resolve()` follows symlinks, which is the point: a repository can contain a symlink to
    `/etc/shadow`, and the naive `root / rel` check would accept it.
    """
    value = (rel or "").strip()
    if not value:
        raise Denied("script is required (path of a .py file inside the repository)")
    if value.startswith("/") or value.startswith("~"):
        raise Denied("script must be a path relative to the repository root")
    if ".." in Path(value).parts:
        raise Denied("script must not contain '..'")
    if not value.lower().endswith(".py"):
        raise Denied("script must be a .py file")

    base = root.resolve()
    target = (base / value).resolve()
    try:
        target.relative_to(base)
    except ValueError:
        raise Denied(f"script {value!r} resolves outside the repository") from None
    if not target.is_file():
        raise Denied(f"script not found in the repository: {value}")
    size = target.stat().st_size
    if size > _MAX_SCRIPT_BYTES:
        raise Denied(f"script is {size} bytes, over the {_MAX_SCRIPT_BYTES} byte limit")
    return target


def _sha256(path: Path) -> str:
    import hashlib

    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


# ---------------------------------------------------------------------------
# Execution
# ---------------------------------------------------------------------------

#: The only inherited variables. Everything else the script sees comes from its `env:` argument.
_PASSTHROUGH = ("PATH", "LANG", "LANGUAGE", "TZ", "LC_ALL", "LC_CTYPE", "SSL_CERT_FILE",
                "SSL_CERT_DIR", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy",
                "https_proxy", "no_proxy")

#: Step `env:` may not set these. They belong to the sandbox, not to the step: letting HOME
#: through put a demoted script back in the service's home directory, and a step could also
#: rewrite the policy it runs under (guard policy, result file, credential file, host allowlist)
#: or reach for the service's own secrets.
#:
#: CLEARFLIGHT_WORKSPACE is here even though it is only informational for the *script*: the
#: workspace is what `_protect_paths()` is measured against, so a step-supplied value moves the
#: write boundary. Informational keys such as CLEARFLIGHT_RUN_ID stay out -- it carries no
#: authority and is re-derived below anyway.
_PROTECTED_ENV = frozenset({
    "HOME", "TMPDIR", "PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP",
    "LD_PRELOAD", "LD_LIBRARY_PATH", "LD_AUDIT",
    "CLEARFLIGHT_WORKSPACE",
    "CLEARFLIGHT_GUARD_POLICY", "CLEARFLIGHT_RESULT_FILE", "CLEARFLIGHT_RESULT_FD",
    "CLEARFLIGHT_CONTEXT_FILE", "CLEARFLIGHT_CONTEXT_DIR", "CLEARFLIGHT_CREDENTIALS_FILE",
    "CLEARFLIGHT_CREDENTIALS_FD", "CLEARFLIGHT_PROTECT_PATHS",
    "CLEARFLIGHT_ARTIFACT_CHANNEL", "CLEARFLIGHT_ARTIFACT_TOKEN",
    "CLEARFLIGHT_PY_SCRIPT_ALLOWED_HOSTS", "CLEARFLIGHT_PY_SCRIPT_REPO",
    "CLEARFLIGHT_SECRET_KEY", "CLEARFLIGHT_AUTH_TOKEN", "CLEARFLIGHT_DATA_DIR",
})

#: Why there is no `--nproc` here (the obvious companion to blocking `os.fork`):
#:
#: RLIMIT_NPROC counts **processes of a real UID across the whole kernel**, not per container, and
#: the kernel does not enforce it for root at all. On an ordinary host that means the limit is
#: either a no-op (root) or a trap: with a busy uid the count is already over the cap, and the
#: sandbox's own `unshare` wrapper dies with "Cannot fork" before the script even starts. Both
#: were observed while adding it. The control that does work is the audit hook refusing
#: `os.fork` / `os.forkpty` in `_clearflight_guard.py`; RLIMIT_CPU still bounds the total damage a
#: forking script can do.

_NETNS_SUPPORTED: Optional[bool] = None
_SYSTEM_NS_SUPPORTED: Optional[bool] = None

#: Runs inside `unshare -m` before the script starts.
#:
#: `$1` is the number of paths that follow, then those paths, then the command. Each path is
#: bind-mounted onto itself and remounted read-only **per mount** (`remount,ro,bind` changes the
#: mount, not the superblock). Remounting `/` itself is deliberately avoided: on overlayfs that
#: either fails outright ("permission denied") or turns the whole superblock read-only, which
#: takes the workspace with it.
#:
#: Paths that are ancestors of the workspace are filtered out in Python (`_protect_paths`), so no
#: path here can make the workspace, the checkout or the temp dir read-only.
_MOUNT_WRAPPER = """\
set -e
N="$1"; shift
i=0
while [ "$i" -lt "$N" ]; do
    d="$1"; shift
    if [ -e "$d" ] && [ ! -L "$d" ]; then
        mount --bind "$d" "$d" || { echo "clearflight-sandbox: cannot bind-mount $d" >&2; exit 96; }
        mount -o remount,ro,bind "$d" || {
            echo "clearflight-sandbox: cannot make $d read-only" >&2; exit 96; }
    fi
    i=$((i + 1))
done
exec "$@"
"""

#: Exit code of the mount wrapper when a path could not be protected. Distinguished from a script
#: failure so the step reports "the sandbox could not be built" instead of "your script failed".
_SANDBOX_EXIT = 96


def _identity_hint() -> str:
    """Who this module process is, in the terms that decide whether `unshare` works.

    The module does not necessarily run as the account that started the service: with the ansible
    backend it runs as ansible's `remote_user` (ansible-runner's `run_user`), so a service started
    as root can still hand it an unprivileged uid with an empty capability set. Naming the identity
    is what turns "give the service root and try again" into a message the operator can act on.
    """
    euid = os.geteuid()
    try:
        import pwd

        name = pwd.getpwuid(euid).pw_name
    except (KeyError, ImportError):
        name = "?"
    caps = ""
    try:
        with open("/proc/self/status", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if line.startswith("CapEff:"):
                    caps = line.split(":", 1)[1].strip()
                    break
    except OSError:
        pass
    return f"uid={euid}({name})" + (f", CapEff={caps}" if caps else "")


def _netns_supported() -> bool:
    """Whether `unshare -n` works here (cached per module process)."""
    global _NETNS_SUPPORTED
    if _NETNS_SUPPORTED is None:
        try:
            proc = subprocess.run(["unshare", "-n", "--", "/bin/true"], capture_output=True,
                                  timeout=15)
            _NETNS_SUPPORTED = proc.returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            _NETNS_SUPPORTED = False
    return bool(_NETNS_SUPPORTED)


def _system_protection_available() -> bool:
    """Whether a read-only mount namespace can actually be built here.

    Probes the real sequence (bind `/` at `/`, then remount it read-only) in a throwaway
    namespace: `unshare -m` succeeding proves nothing about `mount(2)` being permitted, and the
    difference is exactly "the guarantee holds" vs "the step would silently run unprotected".
    """
    global _SYSTEM_NS_SUPPORTED
    if _SYSTEM_NS_SUPPORTED is None:
        try:
            proc = subprocess.run(
                ["unshare", "-m", "--", "sh", "-c",
                 "mount --bind / / && mount -o remount,ro,bind /"],
                capture_output=True, timeout=20)
            _SYSTEM_NS_SUPPORTED = proc.returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            _SYSTEM_NS_SUPPORTED = False
    return bool(_SYSTEM_NS_SUPPORTED)


#: OS directories that hold interpreters, shared libraries and system configuration. Each one is
#: bind-mounted read-only for the step, which is what stops a script from rewriting the Python
#: installation it runs on (`sitecustomize.py`, `pip install`, `.pth` files, `ld.so.preload`).
_SYSTEM_PATHS = ("/usr", "/etc", "/bin", "/sbin", "/lib", "/lib32", "/lib64", "/libx32",
                 "/boot", "/opt", "/srv", "/var/lib")


def _protect_paths(workspace: Path) -> Tuple[List[str], List[str], List[str]]:
    """Which paths to make read-only, which had to be skipped, and which are *inside* the
    workspace.

    A path that contains the workspace cannot be made read-only (the script would lose its own
    working directory), so it is skipped and reported: the operator should know that `/opt` stayed
    writable because the data directory lives there. The Python installation is always added, so
    even in that layout the interpreter and its `site-packages` stay protected.

    The third list is the dangerous direction and the caller refuses it: a protected path *inside*
    the workspace means the workspace was chosen too broadly -- `CLEARFLIGHT_WORKSPACE=/opt/clearflight`
    puts `clearflight/`, `modules/` and `web/` under the run workspace, where this function is
    supposed to keep everything writable. Silently dropping them (the old behaviour) turned the
    "service code is read-only" guarantee into an empty list, with no error anywhere.
    """
    candidates: List[str] = list(_SYSTEM_PATHS)
    candidates += (os.environ.get("CLEARFLIGHT_PROTECT_PATHS") or "").splitlines()
    try:
        import site

        candidates += [sys.base_prefix, sys.prefix, *site.getsitepackages(),
                       site.getusersitepackages()]
    except Exception:  # pragma: no cover - site is always importable in practice
        pass

    ws = str(workspace.resolve())
    keep: List[str] = []
    skipped: List[str] = []
    inside: List[str] = []
    seen: set = set()
    for raw in candidates:
        value = (raw or "").strip()
        if not value:
            continue
        real = os.path.realpath(value)
        if real in seen or not os.path.exists(real):
            continue
        seen.add(real)
        if real == ws or ws.startswith(real + os.sep):
            skipped.append(value)
            continue
        if real.startswith(ws + os.sep):
            inside.append(real)
            continue
        keep.append(value)
    return keep, skipped, inside


def _child_env(workdir: Path, tmpdir: Path, extra: Dict[str, Any]) -> Dict[str, str]:
    env = {k: os.environ[k] for k in _PASSTHROUGH if k in os.environ}
    env.setdefault("PATH", "/usr/local/bin:/usr/bin:/bin")
    # Step `env:` goes in first: the block below is the sandbox's own configuration and has to
    # win. Applied the other way round, a step could set HOME=/root again (undoing demote) or
    # overwrite CLEARFLIGHT_GUARD_POLICY / CLEARFLIGHT_PY_SCRIPT_ALLOWED_HOSTS.
    for key, value in (extra or {}).items():
        name = str(key)
        if name in _PROTECTED_ENV:
            continue
        env[name] = str(value)
    env.update({
        "HOME": str(tmpdir),
        "TMPDIR": str(tmpdir),
        "PYTHONUNBUFFERED": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONNOUSERSITE": "1",
    })
    # A step env may carry injected credential plaintext; the script only gets what was named.
    env.pop("ANSIBLE_MODULE_ARGS", None)
    return env


def _limits(mem_mb: int, cpu_s: int, fsize_mb: int) -> None:
    """Apply rlimits in the child, before exec."""
    def _set(res, soft, hard=None):
        try:
            resource.setrlimit(res, (soft, hard if hard is not None else soft))
        except (ValueError, OSError):
            pass

    _set(resource.RLIMIT_CORE, 0)
    _set(resource.RLIMIT_CPU, cpu_s, cpu_s + 1)
    _set(resource.RLIMIT_AS, mem_mb * 1024 * 1024)
    _set(resource.RLIMIT_FSIZE, fsize_mb * 1024 * 1024)
    _set(resource.RLIMIT_NOFILE, 256)


def _wrappers(netns: bool, mem_mb: int, cpu_s: int, fsize_mb: int,
              run_as: str, protect: bool = False,
              protect_paths: Optional[List[str]] = None) -> Tuple[List[str], bool]:
    """Command prefix that applies the limits, the namespaces and the privilege drop.

    Order matters: `prlimit` first (as root, so a limit can only be lowered), then the mount
    namespace (needs privileges, and must be entered before the drop), then `unshare -n`, then
    `setpriv` (drops them). Doing the namespaces with `unshare` *after* the drop fails with
    EPERM, which is how this was first written.

    `preexec_fn` is avoided on purpose: the service is multi-threaded, and running Python code
    between fork and exec can deadlock on a lock another thread holds. The rlimits fall back to
    a preexec call only when `prlimit` is missing.

    Returns (prefix, whether prlimit applied the limits).
    """
    prefix: List[str] = []
    limited = False
    if shutil.which("prlimit"):
        prefix += ["prlimit",
                   f"--cpu={cpu_s}",
                   f"--as={mem_mb * 1024 * 1024}",
                   f"--fsize={fsize_mb * 1024 * 1024}",
                   "--nofile=256",
                   "--core=0",
                   "--"]
        limited = True
    if protect:
        paths = [str(p) for p in (protect_paths or [])]
        prefix += ["unshare", "-m", "--", "sh", "-c", _MOUNT_WRAPPER, "clearflight-sandbox",
                   str(len(paths)), *paths]
    if netns:
        prefix += ["unshare", "-n", "--"]
    if run_as:
        import pwd

        try:
            pw = pwd.getpwnam(run_as)
        except KeyError:
            raise Denied(f"run_as: no such user {run_as!r}") from None
        prefix += ["setpriv", f"--reuid={pw.pw_uid}", f"--regid={pw.pw_gid}",
                   "--clear-groups", "--"]
    return prefix, limited


#: Cap on what a script may hand back through the result pipe (outputs are small; this only
#: exists so a runaway `set_output` loop cannot make the module process allocate without bound).
_RESULT_CAP = 4 * 1024 * 1024


class _ResultPipe:
    """Child -> module channel for outputs / artifacts / the failure message.

    A file in the shared workspace cannot be kept away from a sibling step: the file name is
    random, the mode is 0600, and both steps run under the same uid -- so a parallel script only
    has to glob `<workspace>/.clearflight-tmp/` and rewrite another step's result before this
    module reads it (2.9.3 review 🔴4, measured). A pipe has no path to find.
    """

    def __init__(self) -> None:
        self.read_fd, self.write_fd = os.pipe()
        self._data = bytearray()
        self._thread = threading.Thread(target=self._reader, daemon=True)
        self._thread.start()

    def _reader(self) -> None:
        try:
            while True:
                chunk = os.read(self.read_fd, 65536)
                if not chunk:
                    break
                room = _RESULT_CAP - len(self._data)
                if room > 0:
                    self._data.extend(chunk[:room])
        except OSError:
            pass
        finally:
            try:
                os.close(self.read_fd)
            except OSError:
                pass

    def close_parent_end(self) -> None:
        """Drop our copy of the write end right after spawn, so the reader sees EOF."""
        try:
            os.close(self.write_fd)
        except OSError:
            pass

    def payload(self) -> Dict[str, Any]:
        self._thread.join(timeout=5)
        try:
            data = json.loads(self._data.decode("utf-8", "replace") or "{}")
        except ValueError:
            return {}
        return data if isinstance(data, dict) else {}


def _credential_pipe(payload: bytes) -> int:
    """Module -> child channel carrying the credential bundle; returns the read end.

    The write end is closed before the child exists, so the child sees the buffered payload
    followed by EOF. Small payloads only: a pipe buffers 64 KiB, so anything bigger would block
    the module before the child even starts (the caller checks the size).
    """
    read_fd, write_fd = os.pipe()
    try:
        with os.fdopen(write_fd, "wb", closefd=False) as fh:
            fh.write(payload)
    finally:
        os.close(write_fd)
    return read_fd


def _context_mode(value: Any) -> str:
    """Map the `context` argument to auto / require / off, boolean spellings included.

    `context: off` is how the documentation writes "no SDK", but YAML 1.1 turns an unquoted `off`
    (and `no`) into a boolean before this module sees it. Rejecting that with `got: false` pointed
    at a value nobody wrote, and the workflow the docs describe could not start at all. The
    accepted spellings are normalised here instead.

    A boolean *true* is still refused: `context: on` has no meaning, and mapping it to `auto`
    would silently do the opposite of "close it", so the message asks for the mode in quotes.
    """
    if value is None:
        return "auto"
    text = str(value).strip().lower()
    if text in ("", "auto"):
        return "auto"
    if text == "require":
        return "require"
    if text in ("off", "false", "no", "0"):
        return "off"
    if text in ("on", "true", "yes", "1"):
        raise Denied(
            f"context must be auto, require or off, but it arrived as a boolean ({value!r}): "
            'YAML reads an unquoted on/yes/off/no as true/false, and "true" is not a mode. '
            'Write the mode in quotes, for example context: "require"')
    raise Denied(f"context must be auto, require or off; got {value!r}")


def _run_child(argv: List[str], workdir: Path, env: Dict[str, str], timeout: int,
               mem_mb: int, run_as: str, limit_output: int,
               netns: bool = False, protect: bool = False,
               protect_paths: Optional[List[str]] = None,
               pass_fds: Tuple[int, ...] = ()
               ) -> Tuple[int, str, str, bool]:
    """Run the script in its own session, streaming into a bounded buffer.

    Returns (rc, stdout, stderr, timed_out). The process group is signalled as a whole, so a
    script that spawns helpers cannot leave them running after the timeout.

    `pass_fds` carries the credential / result channels: a file descriptor is the only handle
    a parallel step cannot enumerate -- a file in the shared workspace can be globbed no matter
    what its name or mode is (2.9.3 review 🔴4).
    """
    tmpdir = Path(env["TMPDIR"])
    tmpdir.mkdir(parents=True, exist_ok=True)
    if run_as:
        # The script runs as another user: it still needs a writable HOME / TMPDIR
        try:
            os.chmod(tmpdir, 0o777)
        except OSError:
            pass

    prefix, limited = _wrappers(netns, mem_mb, timeout + 5, 256, run_as, protect=protect,
                                protect_paths=protect_paths)
    proc = subprocess.Popen(
        [*prefix, *argv], cwd=str(workdir), env=env, stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
        # A script that prints one non-UTF-8 byte (a GBK log line, a protobuf blob, a checksum
        # digest) used to raise UnicodeDecodeError in the reader thread: the `except` below
        # swallowed it, the pipe closed, and *every* line after that byte disappeared -- rc=0,
        # success, empty log, no warning. Replacing the bad byte keeps the rest of the stream.
        errors="replace", bufsize=1,
        start_new_session=True,
        pass_fds=tuple(pass_fds),
        preexec_fn=None if limited else (lambda: _limits(mem_mb, timeout + 5, 256)),
    )

    import threading

    out_chunks: List[str] = []
    err_chunks: List[str] = []
    sizes = [0, 0]
    truncated = [False, False]
    replaced = [False, False]

    def reader(pipe, chunks, idx):
        # Bounded reads, then slice by the remaining budget. `iter(pipe.readline, "")` reads a
        # whole line *before* the limit is consulted, so one `print("x" * 20_000_000)` was captured
        # in full (20x a 1MB limit) and pushed the service's RSS up by the same amount.
        # readline(65536) caps a single read; the slice caps the total.
        try:
            while True:
                line = pipe.readline(65536)
                if not line:
                    break
                room = limit_output - sizes[idx]
                if room > 0:
                    kept = line[:room]
                    chunks.append(kept)
                    sizes[idx] += len(kept)
                    if len(kept) < len(line):
                        truncated[idx] = True
                    if "\ufffd" in kept:
                        # Not proof (a script may print U+FFFD on purpose), but the alternative
                        # is a silent rewrite of its output, and a false alarm here only adds a
                        # warning line that names what happened.
                        replaced[idx] = True
                else:
                    truncated[idx] = True
                # Past the limit we keep draining on purpose: closing the pipe would leave the
                # child blocked in write(), which surfaces as a timeout instead of a truncation.
        except Exception:
            pass
        finally:
            try:
                pipe.close()
            except Exception:
                pass

    threads = [
        threading.Thread(target=reader, args=(proc.stdout, out_chunks, 0), daemon=True),
        threading.Thread(target=reader, args=(proc.stderr, err_chunks, 1), daemon=True),
    ]
    for t in threads:
        t.start()

    deadline = time.time() + timeout if timeout > 0 else None
    timed_out = False
    while proc.poll() is None:
        if deadline and time.time() > deadline:
            timed_out = True
            _terminate(proc)
            break
        time.sleep(0.05)

    for t in threads:
        t.join(timeout=5)
    rc = proc.poll()
    if rc is None:                     # SIGKILL did not land yet
        try:
            rc = proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            rc = -9

    out, err = "".join(out_chunks), "".join(err_chunks)
    notes: List[str] = []
    # A hard cut with no marker reads as a complete log: `max_output_bytes: 2000` ended exactly
    # on a byte boundary and nothing said the tail was missing. Mark it, and say it in the result
    # so the run record carries the warning even when nobody scrolls the log.
    if truncated[0]:
        notes.append(f"stdout was truncated at max_output_bytes={limit_output}; a downstream step "
                     "that reads this step's stdout sees the prefix only")
        err += f"\n[clearflight] stdout truncated at {limit_output} bytes\n"
    if truncated[1]:
        notes.append(f"stderr was truncated at max_output_bytes={limit_output}")
        err += f"\n[clearflight] stderr truncated at {limit_output} bytes\n"
    if replaced[0] or replaced[1]:
        which = " and ".join(n for n, hit in (("stdout", replaced[0]), ("stderr", replaced[1]))
                             if hit)
        notes.append(f"{which} contained bytes that are not valid UTF-8; they were replaced with "
                     "U+FFFD rather than dropping the rest of the stream")
    return int(rc), out, err, timed_out, notes


def _terminate(proc: subprocess.Popen) -> None:
    """SIGTERM the whole group, then SIGKILL whatever is left after a short grace period."""
    try:
        pgid = os.getpgid(proc.pid)
    except OSError:
        pgid = None
    for sig, wait in ((signal.SIGTERM, 3.0), (signal.SIGKILL, 3.0)):
        try:
            if pgid is not None:
                os.killpg(pgid, sig)
            else:
                proc.send_signal(sig)
        except OSError:
            pass
        end = time.time() + wait
        while proc.poll() is None and time.time() < end:
            time.sleep(0.05)
        if proc.poll() is not None:
            return


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------


def main() -> None:
    module = AnsibleModule(
        argument_spec={
            # Kept in the spec only so a workflow still passing it gets our explanatory error
            # instead of Ansible's generic "Unsupported parameters"; empty means the configured repo.
            "repo": {"type": "str", "default": ""},
            "ref": {"type": "str", "required": True},
            "script": {"type": "str", "required": True},
            "args": {"type": "raw", "default": []},
            "token": {"type": "str", "default": "", "no_log": True},
            "token_env": {"type": "str", "default": ""},
            "token_user": {"type": "str", "default": "oauth2"},
            "allow_unpinned": {"type": "bool", "default": False},
            "allow_network": {"type": "bool", "default": True},
            "allow_subprocess": {"type": "bool", "default": True},
            "allow_native": {"type": "bool", "default": False},
            "protect_system": {"type": "bool", "default": True},
            "writable_paths": {"type": "list", "default": []},
            # No `choices`: an unquoted `context: off` arrives here as the boolean false (YAML
            # 1.1), and a choices check rejected it with `got: false` -- a value the author never
            # wrote. _context_mode maps the boolean back instead.
            "context": {"type": "str", "default": "auto"},
            "run_as": {"type": "str", "default": ""},
            "env": {"type": "dict", "default": {}},
            "workdir": {"type": "str", "default": ""},
            "timeout": {"type": "int", "default": 300},
            "python": {"type": "str", "default": ""},
            "max_memory_mb": {"type": "int", "default": 512},
            "max_repo_mb": {"type": "int", "default": 256},
            "max_output_bytes": {"type": "int", "default": 1048576},
            "expected_sha256": {"type": "str", "default": ""},
            "cleanup": {"type": "bool", "default": False},
        },
        supports_check_mode=True,
    )
    p = module.params
    started = time.time()
    result: Dict[str, Any] = {
        "changed": False,
        "repo": "", "ref": str(p.get("ref") or ""), "commit": "", "script": "",
        "sha256": "", "rc": 0, "stdout": "", "stderr": "",
        "outputs": {}, "artifacts": [], "context": False,
        "sandbox": {"system_protected": False, "network_isolated": False,
                    "subprocess_allowed": False, "native_allowed": False},
        "pinned": False, "network_isolated": False, "duration_ms": 0,
        # NOT `warnings`: AnsibleModule.exit_json() treats that keyword as its own deprecated
        # system-warning channel, so our list would be swallowed and replaced by a deprecation
        # notice whenever ansible happens to be installed.
        "security_warnings": [],
    }
    warnings: List[str] = result["security_warnings"]

    checkout: Optional[Path] = None
    creds_copy: Optional[Path] = None
    creds_fd: Optional[int] = None
    result_pipe: Optional[_ResultPipe] = None
    try:
        if str(p.get("repo") or "").strip():
            raise Denied(
                "repo is configured centrally (modules.python_script.repo in config.yaml); "
                "remove the repo argument from this step and pass only ref and script")
        url, scheme, _host = _parse_repo(_configured_repo())
        result["repo"] = _redact_url(url)
        ref, ref_warns = _check_ref(str(p["ref"]), bool(p.get("allow_unpinned")))
        warnings.extend(ref_warns)
        result["pinned"] = _is_commit(ref) and len(ref) >= 40

        if str(p.get("token") or ""):
            warnings.append("`token` is a literal in the workflow file; use token_env with a "
                            "credential so the secret stays out of the repository")
        if module.check_mode:
            module.exit_json(msg=(f"[check] would fetch {result['repo']} @ {ref} and run "
                                  f"{p['script']}"), **result)
            return

        timeout = int(p.get("timeout") or 300)
        if timeout <= 0:
            raise Denied("timeout must be a positive number of seconds")

        workspace = Path(os.environ.get("CLEARFLIGHT_WORKSPACE") or os.getcwd()).resolve()
        deps = workspace / ".clearflight-scripts"
        deps.mkdir(parents=True, exist_ok=True)

        token = str(p.get("token") or "")
        token_env = str(p.get("token_env") or "")
        if token_env:
            token = os.environ.get(token_env, "") or ""
            if not token:
                raise Denied(f"token_env names {token_env!r} but that variable is empty; pass it "
                             "through the step's env: block (for example from a credential)")

        dest = deps / _slug(url, ref)
        checkout, commit, reused = _ensure_checkout(
            url, scheme, ref, dest, token, str(p.get("token_user") or "oauth2"),
            min(timeout, 300), int(p.get("max_repo_mb") or 256))
        result["commit"] = commit
        if not result["pinned"] and commit:
            # The fetcher resolved a mutable ref to a concrete sha: report it so the next run can
            # be pinned to exactly this commit
            warnings.append(f"resolved {ref!r} -> {commit}; put this sha in ref to pin it")

        script_path = _resolve_script(checkout, str(p["script"]))
        rel_script = script_path.relative_to(checkout.resolve()).as_posix()
        digest = _sha256(script_path)
        result["script"] = rel_script
        result["sha256"] = digest
        expected = str(p.get("expected_sha256") or "").strip().lower()
        if expected and expected != digest:
            raise Denied(f"script sha256 is {digest}, expected {expected}")

        raw_args = p.get("args")
        if raw_args in (None, "", []):
            cmd_args: List[str] = []
        elif isinstance(raw_args, (list, tuple)):
            cmd_args = [str(a) for a in raw_args]
        else:
            cmd_args = shlex.split(str(raw_args))

        target = str(p.get("workdir") or "").strip()
        if target in ("", "workspace"):
            # Default: the run workspace. Artifacts are collected from here, and it is writable --
            # a read-only cwd would make half the useful scripts fail on their first temp file.
            workdir = workspace
        elif target in ("repo", "."):
            workdir = checkout
            warnings.append("workdir=repo: the checkout is read-only, so the script cannot write "
                            "files next to itself (use the default workspace workdir instead)")
        else:
            cand = (workspace / target).resolve()
            try:
                cand.relative_to(workspace)
            except ValueError:
                raise Denied("workdir must stay inside the run workspace") from None
            workdir = cand
        workdir.mkdir(parents=True, exist_ok=True)

        # Network is open by default: the point of this module is arbitrary custom behaviour --
        # call an API, pull a report, post a result -- and a script with no route out cannot do
        # any of it. It is still *closable*, and closing is the direction that must not degrade:
        # when the host cannot build a network namespace the step fails instead of quietly
        # running with the network it was told to give up.
        if not p.get("allow_network"):
            if not _netns_supported():
                raise Denied(
                    "allow_network is false, but this process cannot create a network namespace: "
                    f"`unshare -n` failed as {_identity_hint()}. This module runs as the account "
                    "the execution backend connects as (ansible `remote_user` / ansible-runner "
                    "`run_user`), not as the account that started the API -- that account is the "
                    "one that needs the privilege. Either let it create network namespaces (run "
                    "it as root, or grant CAP_SYS_ADMIN, e.g. `--cap-add SYS_ADMIN` in the "
                    "container), or leave allow_network at its default (true) and accept that the "
                    "script can reach the network")
            result["network_isolated"] = True
            warnings.append("allow_network is false: the script runs in an empty network "
                            "namespace, so it cannot call any API")

        # The checkout is read-only *after* resolving the script, so nothing the script does can
        # rewrite the code it is about to run.
        _lock_down(checkout)

        python = str(p.get("python") or "") or sys.executable
        if not Path(python).exists() and not shutil.which(python):
            raise Denied(f"python interpreter not found: {python}")

        run_as = str(p.get("run_as") or "")
        if run_as:
            # Name the user before the privilege check: "root required" was also the answer for a
            # typo, so a misspelt account looked like a permission problem.
            import pwd

            try:
                pwd.getpwnam(run_as)
            except KeyError:
                raise Denied(f"run_as: no such user {run_as!r} on this host") from None
            if os.geteuid() != 0:
                raise Denied(
                    f"run_as requires root, but this module process runs as {_identity_hint()}. "
                    "With the ansible backend that uid comes from the account ansible connects "
                    "as (inventory `remote_user` / ansible-runner `run_user`), not from the "
                    "account that started the API")
            # The service-side artifact channel must be writable by the demoted script too;
            # otherwise `clearflight.artifact_path()` cannot ask for a download.
            channel = (os.environ.get("CLEARFLIGHT_ARTIFACT_CHANNEL") or "").strip()
            if channel and os.path.isdir(channel):
                try:
                    pw = pwd.getpwnam(run_as)
                    os.chown(channel, pw.pw_uid, pw.pw_gid)
                    os.chmod(channel, 0o700)
                except (KeyError, OSError):
                    pass

        tmpdir = workspace / ".clearflight-tmp"
        tmpdir.mkdir(parents=True, exist_ok=True)
        env = _child_env(workdir, tmpdir, dict(p.get("env") or {}))
        env["CLEARFLIGHT_RUN_ID"] = os.environ.get("CLEARFLIGHT_RUN_ID", "")

        # ---------------------------------------------------------- capabilities
        allow_subprocess = bool(p.get("allow_subprocess"))
        allow_native = bool(p.get("allow_native"))
        if not allow_subprocess:
            warnings.append("allow_subprocess is false: the script cannot start any process, "
                            "including a CLI it may need")
        if allow_native:
            warnings.append("allow_native is true: ctypes can bypass the Python-level guard, "
                            "leaving the mount namespace and rlimits as the boundaries")

        writable: List[str] = []
        for extra in p.get("writable_paths") or []:
            cand = (workspace / str(extra)).resolve()
            try:
                cand.relative_to(workspace)
            except ValueError:
                raise Denied(f"writable_paths entry {extra!r} is outside the run workspace"
                             ) from None
            writable.append(str(cand))

        # ---------------------------------------------------------- run context
        context_mode = _context_mode(p.get("context"))
        # An empty variable must not turn into Path("."): that would look for launcher.py in the
        # workspace, which a previous step could have written.
        raw_ctx = (os.environ.get("CLEARFLIGHT_CONTEXT_DIR") or "").strip()
        ctx_dir = Path(raw_ctx) if raw_ctx else None
        launcher = (ctx_dir / "launcher.py") if ctx_dir is not None and ctx_dir.is_dir() else None
        use_context = bool(context_mode != "off" and launcher is not None and launcher.is_file())
        if context_mode == "require" and not use_context:
            raise Denied(
                "context: require was set but this step has no run context. The service writes "
                "one for every step that declares x-clearflight-context; a direct ansible run has none. "
                "Use context: auto (or off) there")
        result["context"] = use_context

        # `allow_subprocess: false` is enforced by the Python audit hook, and the hook is installed
        # by the launcher -- which only runs when a context was injected. Without one the switch
        # would be a comment, so refuse instead of running with more access than the step asked
        # for. (The network switch needs no such check: `allow_network: false` is a namespace, so
        # it holds whether or not the hook is there.)
        if not allow_subprocess and not use_context:
            raise Denied(
                "allow_subprocess is false but this step has no run context, so the audit hook "
                "that enforces it is not installed. Keep context at auto (the default) or "
                "require, or leave allow_subprocess at true")

        # ---------------------------------------------------------- credentials
        # The engine writes this file just before each task and the module removes it as soon as
        # it has been read, so plaintext exists on disk only between two task launches.
        #
        # Handover to the script goes through a pipe, not a file in the workspace: every step of
        # a run shares the workspace, so a `0600` file with a random name is still readable by a
        # *parallel* step of the same run (same uid, and the directory is listable) -- it just
        # has to glob `.clearflight-tmp/` before this step's SDK unlinks it (2.9.3 review 🔴4).
        raw_creds = (os.environ.get("CLEARFLIGHT_CREDENTIALS_FILE") or "").strip()
        creds_src = Path(raw_creds) if raw_creds else None
        if creds_src is not None and creds_src.is_file():
            try:
                creds_data = json.loads(creds_src.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise Denied(f"cannot read the credentials bound to this step: {exc}")
            try:
                creds_src.unlink()
            except OSError:
                pass
            if isinstance(creds_data, dict) and creds_data:
                if use_context:
                    blob = json.dumps(creds_data, ensure_ascii=False, default=str).encode("utf-8")
                    if len(blob) <= 60000:
                        creds_fd = _credential_pipe(blob)
                    else:
                        # A pipe buffers 64 KiB; a bigger bundle would block this process before
                        # the child even exists. Fall back to the (workspace-visible) file and say
                        # so, rather than deadlocking.
                        warnings.append(
                            "the credential bundle is larger than 60 KiB, so it is handed over "
                            "through a file in the run workspace instead of a pipe; other steps "
                            "of this run can read it")
                        creds_copy = tmpdir / f".clearflight-creds-{os.getpid()}-{uuid.uuid4().hex[:8]}.json"
                        fd = os.open(str(creds_copy), os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
                        with os.fdopen(fd, "w", encoding="utf-8") as fh:
                            json.dump(creds_data, fh, ensure_ascii=False, default=str)
                        if run_as:
                            import pwd

                            try:
                                pw = pwd.getpwnam(run_as)
                                os.chown(str(creds_copy), pw.pw_uid, pw.pw_gid)
                            except (KeyError, OSError):
                                pass
                else:
                    warnings.append(
                        "credentials are bound to this step but context is off, so the ClearFlight "
                        "SDK cannot hand them over; only values passed explicitly through env: "
                        "reach the script")

        # ---------------------------------------------------------- argv
        if use_context:
            result_pipe = _ResultPipe()
            env.update({
                "CLEARFLIGHT_CONTEXT_FILE": str(ctx_dir / "context.json"),
                # fd, not path: see _ResultPipe
                "CLEARFLIGHT_RESULT_FD": str(result_pipe.write_fd),
                "CLEARFLIGHT_GUARD_POLICY": json.dumps({
                    # /tmp stays writable: the kernel leaves it alone, so refusing it here would
                    # only break libraries that hard-code it while adding no real protection.
                    "write_roots": [str(workdir), str(tmpdir), "/tmp", *writable],
                    "allow_subprocess": allow_subprocess,
                    "allow_network": bool(p.get("allow_network")),
                    "allow_native": allow_native,
                }, ensure_ascii=False),
            })
            if creds_copy is not None:
                env["CLEARFLIGHT_CREDENTIALS_FILE"] = str(creds_copy)
            elif creds_fd is not None:
                env["CLEARFLIGHT_CREDENTIALS_FD"] = str(creds_fd)
            # The service-side broker that restores artifacts missing from the workspace;
            # the script only sees its per-step channel path and token.
            for key in ("CLEARFLIGHT_ARTIFACT_CHANNEL", "CLEARFLIGHT_ARTIFACT_TOKEN"):
                value = os.environ.get(key)
                if value:
                    env[key] = value
            argv = [python, "-I", "-B", str(launcher), str(script_path), *cmd_args]
        else:
            argv = [python, "-I", "-B", str(script_path), *cmd_args]

        # ---------------------------------------------------------- system protection
        protect = bool(p.get("protect_system", True))
        protect_paths: List[str] = []
        if protect and not _system_protection_available():
            raise Denied(
                "protect_system is true, but this process cannot build a read-only mount "
                "namespace: `unshare -m` plus `mount --bind / / && mount -o remount,ro,bind /` "
                f"failed as {_identity_hint()}. This module runs as the account the execution "
                "backend connects as (ansible `remote_user` / ansible-runner `run_user`), not as "
                "the account that started the API, so giving root to the API changes nothing. "
                "Either let that account create mount namespaces (run it as root, or grant "
                "CAP_SYS_ADMIN, e.g. `--cap-add SYS_ADMIN` in the container), or set "
                "protect_system: false and accept that system files are writable")
        if not protect:
            warnings.append("protect_system is false: the script can write system paths, "
                            "including the Python installation it runs on")
        else:
            protect_paths, skipped, inside = _protect_paths(workspace)
            if inside:
                raise Denied(
                    "the run workspace contains paths that must stay read-only: "
                    + ", ".join(inside)
                    + f" (workspace={workspace}). A workspace that contains the service's own "
                    "code makes that code writable by the script; point CLEARFLIGHT_DATA_DIR at a "
                    "directory that is not an ancestor of the install")
            if skipped:
                warnings.append(
                    "these paths stay writable because the run workspace lives inside them: "
                    + ", ".join(skipped)
                    + " (the Python installation itself is still read-only)")
        result["sandbox"] = {
            "system_protected": protect,
            "read_only_paths": len(protect_paths),
            "network_isolated": bool(result["network_isolated"]),
            "subprocess_allowed": allow_subprocess,
            "native_allowed": allow_native,
        }

        sys.stderr.write(
            f"[clearflight_python_script] {result['repo']}@{commit[:12]} {rel_script} sha256={digest[:12]} "
            f"net={'off' if result['network_isolated'] else 'on'} "
            f"system={'ro' if protect else 'rw'} context={'on' if use_context else 'off'}\n")

        pass_fds: Tuple[int, ...] = tuple(fd for fd in (creds_fd, result_pipe.write_fd
                                                        if result_pipe else None)
                                          if fd is not None)
        rc, out, err, timed_out, io_notes = _run_child(
            argv, workdir, env, timeout, int(p.get("max_memory_mb") or 512), run_as,
            int(p.get("max_output_bytes") or 1048576), netns=result["network_isolated"],
            protect=protect, protect_paths=protect_paths, pass_fds=pass_fds)
        warnings.extend(io_notes)
        # The child owns its copies now; keeping ours open would also keep the result pipe from
        # ever reaching EOF.
        if result_pipe is not None:
            result_pipe.close_parent_end()
        if creds_fd is not None:
            try:
                os.close(creds_fd)
            except OSError:
                pass
            creds_fd = None

        payload: Dict[str, Any] = result_pipe.payload() if result_pipe is not None else {}
        if creds_copy is not None:
            try:
                creds_copy.unlink()
            except OSError:
                pass
        result["outputs"] = payload.get("outputs") or {}
        result["artifacts"] = payload.get("artifacts") or []
        result.update(rc=rc, stdout=out, stderr=err, changed=True,
                      duration_ms=int((time.time() - started) * 1000))

        if rc == _SANDBOX_EXIT:
            raise Denied("could not make the system read-only for this step: "
                         + ((err.strip() or out.strip())[-400:] or "mount failed")
                         + " (set protect_system: false only if you accept a writable system)")
        if timed_out:
            raise Denied(f"script exceeded the {timeout}s timeout and was terminated "
                         f"(partial output above)")
        if rc != 0:
            message = str(payload.get("message") or "").strip()
            tail = (err.strip() or out.strip())[-800:]
            detail = message or tail
            module.fail_json(msg=(message if message else
                                  f"{rel_script} exited with code {rc}"
                                  + (f": {detail}" if detail else "")), **result)
            return

        module.exit_json(
            msg=f"{rel_script} @ {commit[:12]} finished in {result['duration_ms']/1000:.1f}s",
            **result)
    except Denied as exc:
        result["duration_ms"] = int((time.time() - started) * 1000)
        module.fail_json(msg=str(exc), **result)
    except Exception as exc:  # noqa: BLE001 - a module must always answer in JSON
        result["duration_ms"] = int((time.time() - started) * 1000)
        module.fail_json(msg=f"{type(exc).__name__}: {exc}", **result)
    finally:
        # Temporary files that carry state between the child and this module: remove them even
        # when the step fails half-way (the SDK removes the credential copy itself, this is the
        # backstop for the paths where the child never started).
        for path in (creds_copy,):
            if path is not None:
                try:
                    path.unlink()
                except OSError:
                    pass
        if creds_fd is not None:
            try:
                os.close(creds_fd)
            except OSError:
                pass
        if result_pipe is not None:
            # Idempotent: already closed on the normal path, still open if we failed before
            # the child was spawned.
            result_pipe.close_parent_end()
        if checkout is not None and p.get("cleanup"):
            try:
                if checkout.exists():
                    os.chmod(checkout, 0o755)
                    _unlock(checkout)
                    shutil.rmtree(checkout, ignore_errors=True)
                # The advisory lock file lives next to the checkout; leaving it behind would
                # make an otherwise empty cache directory look used
                lock = checkout.parent / f".{checkout.name}.lock"
                if lock.exists():
                    lock.unlink()
            except Exception:
                pass


if __name__ == "__main__":
    main()
