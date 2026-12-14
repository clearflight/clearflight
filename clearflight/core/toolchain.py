"""`tools:` declared in a workflow -> absolute paths a step can run.

Why a declaration instead of "just use PATH":

A step's shell is not a login shell. Distro alternatives, sdkman's `.bashrc` export, nvm's
`$HOME/.nvm` and whatever `$JAVA_HOME` the operator has in their terminal are all invisible
there, and the child `HOME` is the run workspace rather than the account's home. What is left
is the service process's own PATH -- and "which node is on it today" is not something a
pipeline should have to guess.

Declaring a tool therefore does two things, and the second one is the reason the first alone
is not enough:

1. `{{ tools.npm }}` renders to the absolute path, so the command line names exactly one
   binary;
2. the tool's directory is placed in front of every step's PATH. `npm ci` starts `node` from
   a `#!/usr/bin/env node` shebang and `mvn` looks for `java` on PATH; without this, a
   correctly resolved `npm` still dies with `sh: 1: node: not found`.

Resolution is deliberately strict: a declared tool that does not exist, or that the demoted
step user cannot execute, fails the run during preflight. "Declared" is a promise, and the
cheapest place to discover a broken promise is before the first step, not in stage four.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from . import hostenv

#: A tool name becomes `{{ tools.<name> }}`. Lowercase and underscore only: Jinja parses
#: `tools.my-tool` as a subtraction, so a dashed name would only work as `tools['my-tool']` --
#: a trap nobody discovers until their first run fails.
TOOL_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}$")

#: Names a tool may not take. These are environment keys the platform owns, or template
#: namespaces that already exist. A tool called `path` would silently shadow the real PATH in
#: a way that reads as "the sandbox ignores my declaration".
RESERVED_NAMES = frozenset({
    "path", "home", "tmpdir", "tmp", "temp", "shell", "user", "logname",
    "pythonpath", "pythonhome", "pythonstartup", "ld_preload", "ld_library_path",
    "ctx", "inputs", "artifacts", "vars", "cred", "tools",
    "run_id", "workspace", "component", "application_id",
})

#: Where `probe()` looks first, in order. `/opt/clearflight-tools/bin` is the directory
#: install.sh fills with the package-managed JDK / Maven, so it wins over a stale system copy.
SEARCH_DIRS = ("/opt/clearflight-tools/bin", "/usr/local/bin", "/usr/bin", "/bin")

#: Build tooling worth listing for someone about to write a `tools:` block. Deliberately a
#: short list: dumping every binary under /usr/bin answers a different question.
PROBED: Tuple[Tuple[str, Tuple[str, ...]], ...] = (
    ("java", ("-version",)),
    ("mvn", ("-v",)),
    ("gradle", ("-v",)),
    ("node", ("-v",)),
    ("npm", ("-v",)),
    ("pnpm", ("-v",)),
    ("yarn", ("-v",)),
    ("python3", ("-V",)),
    ("go", ("version",)),
    ("docker", ("--version",)),
    ("git", ("--version",)),
    ("make", ("--version",)),
)

#: `probe()` result cache: the answer only changes when an operator installs something, and a
#: page that runs twelve `--version` commands on every refresh is not worth the freshness.
_CACHE: Dict[str, Any] = {}
_CACHE_TTL = 60.0


# ---------------------------------------------------------------- declaration (load time)


def validate_declaration(name: str, value: Any) -> Optional[str]:
    """Check one `tools:` entry as written in the YAML; '' when it is acceptable.

    Shape only. Whether the file exists is checked again after rendering, because a value may
    be `{{ node_home }}/bin/npm` and cannot be judged before the variable table exists.
    """
    if not TOOL_NAME_RE.match(str(name)):
        return (f"tools.{name}: a tool name must match ^[a-z][a-z0-9_]{{0,31}}$ "
                f"(lowercase letters, digits and underscore; it becomes {{{{ tools.{name} }}}})")
    if str(name) in RESERVED_NAMES:
        return (f"tools.{name}: `{name}` is reserved (it names an environment variable or a "
                f"template namespace); choose another name")
    if not isinstance(value, str):
        return f"tools.{name}: must be a path string, got {type(value).__name__}"
    raw = value.strip()
    if not raw:
        return f"tools.{name}: is empty"
    if "{{" in raw:
        # Rendered at run time; `check_path_shape` runs again on the result.
        return None
    return check_path_shape(raw, what=f"tools.{name}")


def check_path_shape(path: str, what: str = "path") -> Optional[str]:
    """Shape of a path that is supposed to be an absolute executable location."""
    if "\x00" in path:
        return f"{what} contains a NUL byte"
    if len(path) > 4096:
        return f"{what} is longer than 4096 characters"
    if path.startswith("~"):
        return (f"{what} must not start with `~`: a step's HOME is the run workspace, so `~` "
                f"does not point at the account's home. Write the absolute path instead")
    if re.match(r"^[A-Za-z]:[\\/]", path):
        return f"{what} looks like a Windows path; the runner is Linux"
    if not path.startswith("/"):
        return (f"{what} must be an absolute path (got {path!r}); a relative path would be "
                f"resolved against the step's working directory, which is the run workspace")
    if ".." in path.split("/"):
        return f"{what} must not contain `..`"
    return None


# ---------------------------------------------------------------- execution (run time)


def check_executable(path: str, run_user: str = "") -> str:
    """'' when a demoted step could execute `path`; otherwise why it could not.

    Permission is judged as the **step** user, not as this process. The service usually runs as
    root, and `os.access(path, X_OK)` answers True for a 0700 directory root can traverse --
    which is exactly the sdkman case: preflight passes, the step then fails with "Permission
    denied", or for Maven with "JAVA_HOME is not defined correctly" and no mention of
    permissions. `runuser -u <step user> -- test -x` asks the kernel the same question the step
    will ask.
    """
    if os.path.islink(path) and not os.path.exists(path):
        return "is a broken symlink"
    if not os.path.exists(path):
        return "does not exist"
    if os.path.isdir(path):
        return "is a directory, not an executable"
    if not os.path.isfile(path):
        return "is not a regular file"
    if run_user and hostenv.can_demote() and shutil.which("runuser"):
        try:
            proc = subprocess.run(["runuser", "-u", run_user, "--", "test", "-x", path],
                                  capture_output=True, timeout=10)
        except (OSError, subprocess.SubprocessError):
            proc = None
        if proc is not None:
            if proc.returncode == 0:
                return ""
            return (f"is not executable by {run_user} (check the file mode and every directory "
                    f"on the path: a 0700 home or /opt entry hides it from the step user)")
    if not os.access(path, os.X_OK):
        return "is not executable"
    return ""


def interpreter_hint(interp: str, run_user: str) -> str:
    """An actionable sentence for a step user that cannot reach `interp`.

    A venv lives under the app dir (0750 root:<run gid>), so the usual failure is not the
    interpreter's own mode but a directory above it. Both backends hit this -- the ansible one
    falls back to a system python, the local one raises -- so the wording lives here.
    """
    root = os.path.dirname(os.path.dirname(interp))
    gid: Any = "<run gid>"
    try:
        import pwd

        gid = pwd.getpwnam(run_user).pw_gid
    except Exception:                    # Windows, no account database, unknown user
        pass
    if root and os.path.isfile(os.path.join(root, "pyvenv.cfg")):
        return (f"grant it to {run_user}: chown -R root:{gid} {root} && "
                f"chmod -R u=rwX,g=rX,o= {root}")
    return (f"grant {run_user} execute access to {interp} and read+traverse access to every "
            f"directory above it")


def tool_dirs(tools: Dict[str, str]) -> List[str]:
    """Directories to put in front of PATH, de-duplicated, in declaration order."""
    dirs: List[str] = []
    for path in (tools or {}).values():
        directory = os.path.dirname(str(path))
        if directory and directory not in dirs:
            dirs.append(directory)
    return dirs


def prepend_path(base: str, dirs: Iterable[str]) -> str:
    """`dirs` first, then `base`, without duplicates.

    A step that sets its own `PATH` replaces the inherited one (`backend_local._sandbox_env`
    assigns, it does not append). Putting the tool directories back in front keeps the
    declaration meaningful even then -- otherwise `PATH: /opt/foo/bin` silently uninstalls
    every tool the workflow declared.
    """
    parts: List[str] = []
    for directory in list(dirs) + [p for p in str(base or "").split(os.pathsep) if p]:
        if directory and directory not in parts:
            parts.append(directory)
    return os.pathsep.join(parts)


# ---------------------------------------------------------------- discovery (operator)


def candidates(name: str) -> List[str]:
    """Every place `name` can be found, stable toolchain directory first.

    More than one answer matters because the first hit is not necessarily the one a step can
    execute: on a host where the operator installed Node through `nvm`, `/usr/bin/npm` may be a
    shim while the real one lives under a 0700 `$HOME`. Listing them lets `probe()` pick the
    first that the step user may actually run instead of advertising a path preflight rejects.
    """
    found: List[str] = []
    for directory in (SEARCH_DIRS if hostenv.IS_POSIX else ()):
        candidate = os.path.join(directory, name)
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK) and candidate not in found:
            found.append(candidate)
    # `shutil.which` honours PATHEXT on Windows, where `npm` is `npm.cmd` -- the fixed
    # /opt, /usr/local, /usr/bin list above is a POSIX convention and would find nothing.
    on_path = shutil.which(name)
    if on_path and on_path not in found:
        found.append(on_path)
    return found


def which(name: str) -> str:
    """Absolute path of `name`, preferring the stable toolchain directory."""
    found = candidates(name)
    return found[0] if found else ""


def _version(path: str, args: Sequence[str]) -> str:
    """First non-empty line of `<tool> <args>`, or '' when it cannot be asked."""
    try:
        proc = subprocess.run([path, *args], capture_output=True, text=True, timeout=2,
                              env={"PATH": os.environ.get("PATH", ""), "HOME": "/tmp",
                                   "LANG": "C"})
    except (OSError, subprocess.SubprocessError):
        return ""
    # `java -version` writes to stderr, `node -v` to stdout; both are answers.
    for line in ((proc.stdout or "") + (proc.stderr or "")).splitlines():
        line = line.strip()
        # `gradle -v` opens with a rule of dashes; a line made only of decoration is not a
        # version, and returning it would make the probe look broken for one of the tools it
        # exists to advertise.
        if line and set(line) - set("-=*_ "):
            return line[:120]
    return ""


def probe(with_versions: bool = False, run_user: str = "") -> List[Dict[str, Any]]:
    """Tools an operator can name in `tools:`, with the absolute path the step would get.

    Answers the actual question ("what do I write in the YAML?") without making the operator
    guess between /usr/bin, /usr/local/bin and a version-manager directory. Cached for a
    minute: installing a tool and refreshing the page is not a workflow.

    When `run_user` is given, each entry is also judged as that user, and the first candidate
    that user may execute wins. Without it the list can advertise a path that preflight will
    refuse -- `/root/.nvm/.../npm` is visible to root and hidden from `clearflight-runner` by a
    0700 home, which is a `command not found` the author cannot explain from the YAML alone.
    """
    key = ("versions" if with_versions else "paths", run_user)
    now = time.time()
    if _CACHE.get("key") == key and now - _CACHE.get("at", 0.0) < _CACHE_TTL:
        return _CACHE["value"]

    found: List[Tuple[str, str, Tuple[str, ...], str]] = []
    for name, args in PROBED:
        options = candidates(name)
        if not options:
            continue
        path, reason = options[0], ""
        if run_user:
            for option in options:
                if not check_executable(option, run_user):
                    path = option
                    break
            else:
                reason = check_executable(options[0], run_user)
        found.append((name, path, args, reason))

    versions: Dict[str, str] = {}
    if with_versions and found:
        with ThreadPoolExecutor(max_workers=8) as pool:
            lines = pool.map(lambda item: _version(item[1], item[2]), found)
            versions = {name: line for (name, _p, _a, _r), line in zip(found, lines)}

    value = [{"name": name, "path": path, "version": versions.get(name, ""),
              "runnable": not reason, "reason": reason}
             for name, path, _args, reason in found]
    _CACHE.update({"key": key, "at": now, "value": value})
    return value


def search_dirs() -> List[Dict[str, Any]]:
    """The directories `probe()` checks, and whether each exists on this host."""
    return [{"path": d, "exists": os.path.isdir(d)}
            for d in (SEARCH_DIRS if hostenv.IS_POSIX else ())]
