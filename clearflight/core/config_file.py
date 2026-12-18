"""config.yaml: the external file for system-level configuration.

Precedence is fixed at **environment variables > config.yaml > built-in defaults**:

- Environment variables win so containers / PaaS can override temporarily without
  changing files in the image (`docker run -e CLEARFLIGHT_BACKEND=local`), and so
  troubleshooting can switch quickly.
- File missing -> everything uses defaults, behavior identical to before this file
  existed (upgrades change nothing).
- File syntax error -> **fail at startup**, never silently fall back to defaults. A
  config that is wrong yet starts anyway is the hardest class of problem to diagnose.

What does **not** live here: release policy templates and the system administrator
list -- they have a lifecycle (version, audit, optimistic lock), are already
editable in the UI, and putting them in a file would create two sources of truth.
"""

from __future__ import annotations

import logging
import os
import re
import stat
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

import yaml

from . import hostenv

ROOT = Path(__file__).resolve().parent.parent.parent
DEFAULT_NAME = "config.yaml"
SUPPORTED_VERSION = 1

_log = logging.getLogger("clearflight.config")

#: Distinguishes "key does not exist" from "key value is null"
MISSING = object()


class ConfigError(RuntimeError):
    """config.yaml is unusable (syntax error / wrong type / unsupported version)."""


# ---------------------------------------------------------------- known key registry
#
# Every Settings field calls _s()/_i()/_b()/_paths() when constructed, which
# records `yaml path <- environment variable name` along the way. This way the
# "unknown key" check needs no separate list that can drift: adding a field
# registers it automatically.

_known: Set[str] = set()
_env_of: Dict[str, str] = {}
_registry_lock = threading.Lock()


def register(dotted: str, env: str) -> None:
    with _registry_lock:
        _known.add(dotted)
        _env_of[dotted] = env


def known_keys() -> Set[str]:
    return set(_known)


def env_of(dotted: str) -> str:
    return _env_of.get(dotted, "")


# ---------------------------------------------------------------- file reading


@dataclass
class _State:
    path: Path
    mtime_ns: int
    size: int
    data: Dict[str, Any]
    error: str = ""


_lock = threading.Lock()
_state: Optional[_State] = None


def config_path() -> Path:
    """Config file location: `CLEARFLIGHT_CONFIG` if set, otherwise config.yaml at the project root."""
    raw = os.environ.get("CLEARFLIGHT_CONFIG", "").strip()
    if raw:
        return Path(raw).expanduser().resolve()
    return (ROOT / DEFAULT_NAME).resolve()


def base_dir() -> Path:
    """Anchor for relative paths: the directory containing the config file.

    This way moving the whole project elsewhere still resolves `data_dir: ./var`
    to var inside the project.
    """
    return config_path().parent


def resolve_path(value: str) -> Path:
    p = Path(str(value)).expanduser()
    if not p.is_absolute():
        p = base_dir() / p
    return p.resolve()


def _read(path: Path) -> Dict[str, Any]:
    if not path.exists():
        return {}
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigError(f"Unable to read config file {path}: {exc}") from exc
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ConfigError(f"Config file {path} has a syntax error: {exc}") from exc
    if data is None:                       # an empty file is the same as no file
        return {}
    if not isinstance(data, dict):
        raise ConfigError(
            f"Config file {path} must be a mapping at the top level "
            f"(`key: value`), got {type(data).__name__}")
    ver = data.get("version")
    if ver is not None and ver != SUPPORTED_VERSION:
        raise ConfigError(
            f"Config file {path} has unsupported version={ver!r} "
            f"(only {SUPPORTED_VERSION} is supported)")
    _check_keys(data, path)
    return data


#: YAML 1.1 parses these bare words as booleans, which is especially subtle when used as keys
_BOOL_WORDS = {"on": "on", "off": "off", "yes": "yes", "no": "no", "true": "true", "false": "false"}


def _check_keys(node: Any, path: Path, prefix: str = "") -> None:
    """Keys must be strings.

    `notify:\n  on: failure` is read by PyYAML as `{True: 'failure'}`, so the
    "unknown key" check later reports `notify.True` and gives no hint about the
    real problem. We catch it here and tell the user how to fix it.
    """
    if not isinstance(node, dict):
        return
    for key, val in node.items():
        if not isinstance(key, str):
            hint = ""
            if isinstance(key, bool):
                # we cannot recover the word the user wrote (on/yes/true all become
                # True), so list all of them
                hint = (" (YAML parses bare on / off / yes / no / true / false as booleans; "
                        "quote the key name or use another name)")
            raise ConfigError(
                f"Config file {path} key {prefix}{key!r} is not a string{hint}")
        _check_keys(val, path, prefix + key + ".")


def load(force: bool = False) -> Dict[str, Any]:
    """Read and cache the config contents (invalidated by mtime + size)."""
    global _state
    path = config_path()
    try:
        st = path.stat()
        mtime_ns, size = st.st_mtime_ns, st.st_size
    except OSError:
        mtime_ns, size = 0, 0

    with _lock:
        if (not force and _state is not None and _state.path == path
                and _state.mtime_ns == mtime_ns and _state.size == size):
            if _state.error:
                raise ConfigError(_state.error)
            return _state.data
        try:
            data, error = _read(path), ""
        except ConfigError as exc:
            data, error = {}, str(exc)
        _state = _State(path, mtime_ns, size, data, error)
        if error:
            raise ConfigError(error)
        return data


def get(dotted: str, default: Any = MISSING) -> Any:
    node: Any = load()
    for part in dotted.split("."):
        if not isinstance(node, dict) or part not in node:
            return default
        node = node[part]
    return default if node is None else node


def flatten(node: Any, prefix: str = "") -> List[Tuple[str, Any]]:
    """Flatten a nested structure into dotted keys, for unknown-key checks and CLI display."""
    out: List[Tuple[str, Any]] = []
    if isinstance(node, dict):
        for key, val in node.items():
            path = f"{prefix}.{key}" if prefix else str(key)
            if isinstance(val, dict):
                out.extend(flatten(val, path))
            else:
                out.append((path, val))
    return out


def unknown_keys() -> List[str]:
    """Keys present in config.yaml that the code does not recognize."""
    try:
        data = load()
    except ConfigError:
        return []
    known = known_keys()
    return [k for k, _ in flatten(data) if k not in known and k != "version"]


def reset_cache() -> None:
    """Test helper: drop the cache and clear the registry (Settings re-registers
    when constructed again)."""
    global _state, _hardened
    with _lock:
        _state = None
        _hardened = None


# ---------------------------------------------------------------- secrets on disk
#
# config.yaml is read by the service (root) but it lives in a directory the step accounts
# (per-app UIDs in the `clearflight-runner` runtime group) can also read. A `password:` or a connection string with an embedded
# password in a 0644 file is therefore readable by every step -- including a step that only
# runs `cat config.yaml`. The file itself is the right place for non-secret settings; secrets
# belong in the 0600 environment file (`/etc/clearflight/env`). We cannot move a value the user
# already wrote, but we can make sure the file is not world-readable.

#: Leaf names whose *value* is a secret by definition. `url` / `dsn` are checked separately:
#: only a connection string that embeds a password is a secret, a plain host is not.
_SECRET_LEAVES = frozenset({
    "password", "passwd", "secret", "secret_key", "token", "auth_token", "api_key",
})
_DB_URL_LEAVES = frozenset({"url", "dsn", "database_url", "db_url"})
_URL_WITH_PASSWORD = re.compile(r"://[^:/@\s]+:[^@\s]+@")


def _is_secret_value(dotted: str, value: Any) -> bool:
    if not isinstance(value, str) or not value.strip():
        return False
    leaf = dotted.rsplit(".", 1)[-1].lower()
    if leaf in _SECRET_LEAVES:
        return True
    if leaf in _DB_URL_LEAVES:
        return bool(_URL_WITH_PASSWORD.search(value))
    return False


def secret_keys() -> List[str]:
    """Dotted keys in config.yaml that currently hold a literal secret.

    Returns names only, never values -- this is used for warnings and for the harden check,
    both of which may end up in logs.
    """
    try:
        data = load()
    except ConfigError:
        return []
    return sorted(k for k, v in flatten(data) if _is_secret_value(k, v))


def file_mode() -> Optional[int]:
    """Permission bits of the config file, or None when it does not exist."""
    try:
        return stat.S_IMODE(config_path().stat().st_mode)
    except OSError:
        return None


#: (path, mtime, size, mode) of the last harden attempt. Re-running `Settings()` (every
#: `reload_settings()`, every test) must not chmod or warn again; changing the file does
#: reset it, because a new secret may have been added since.
_hardened: Optional[Tuple[str, int, int, int]] = None


def harden_secrets() -> List[str]:
    """Tighten config.yaml to 0600 when it holds a secret and others can read it.

    Returns human-readable problems (empty when there was nothing to do). Never raises:
    a read-only mount or a file owned by someone else is a deployment fact, not a reason to
    refuse to start -- but it is reported, because the sandbox user can read that file.
    """
    global _hardened
    path = config_path()
    try:
        st = path.stat()
    except OSError:
        return []
    mode = stat.S_IMODE(st.st_mode)
    key = (str(path), st.st_mtime_ns, st.st_size, mode)
    if _hardened == key:
        return []
    _hardened = key

    if mode & 0o077 == 0:
        return []
    keys = secret_keys()
    if not keys:
        return []
    if hostenv.IS_WINDOWS:
        # Windows has no group/other bits -- `stat` reports 0o666 for everything -- and file
        # protection is an ACL question that `chmod` cannot answer. Warning on the mode here
        # would fire on every install and tell the operator to run a command that does nothing.
        return []

    shown = ", ".join(keys[:4]) + (" ..." if len(keys) > 4 else "")
    if st.st_uid != hostenv.geteuid():
        return [
            f"{path} contains secret values ({shown}) and is readable by group/other "
            f"(mode {mode:04o}), but it is owned by uid {st.st_uid} while this process runs "
            f"as uid {hostenv.geteuid()}, so it cannot tighten the mode itself. Run "
            f"`chmod 600 {path}` (or move those values to CLEARFLIGHT_* environment variables)."
        ]
    try:
        os.chmod(path, 0o600)
    except OSError as exc:
        return [
            f"{path} contains secret values ({shown}) and is readable by group/other "
            f"(mode {mode:04o}); tightening it to 0600 failed ({exc}). Steps run as "
            f"step accounts (the clearflight-runner runtime group) and can read this file -- move the values to CLEARFLIGHT_* "
            f"environment variables or fix the mount/permissions."
        ]
    _log.info("config file %s contains secret values (%s); mode %04o -> 0600",
              path, shown, mode)
    return []


# ---------------------------------------------------------------- value access


def value(dotted: str, env: str, default: Any) -> Tuple[Any, str]:
    """Return `(value, source)`; source is `env` / `yaml` / `default`."""
    register(dotted, env)
    raw = os.environ.get(env, "")
    if raw is not None and str(raw).strip() != "":
        return raw, "env"
    got = get(dotted)
    if got is not MISSING:
        return got, "yaml"
    return default, "default"


def _bad(dotted: str, env: str, got: Any, expect: str) -> ConfigError:
    return ConfigError(
        f"Setting {dotted} (environment variable {env}) must be {expect}, got {got!r}")


def as_str(dotted: str, env: str, default: str) -> str:
    val, _ = value(dotted, env, default)
    if isinstance(val, (dict, list)):
        raise _bad(dotted, env, val, "a string")
    return str(val)


def as_int(dotted: str, env: str, default: int) -> int:
    val, _ = value(dotted, env, default)
    if isinstance(val, bool):              # yaml true/false is not a number
        raise _bad(dotted, env, val, "an integer")
    try:
        return int(val)
    except (TypeError, ValueError):
        raise _bad(dotted, env, val, "an integer") from None


def as_bool(dotted: str, env: str, default: bool) -> bool:
    val, _ = value(dotted, env, default)
    if isinstance(val, bool):
        return val
    text = str(val).strip().lower()
    if text in ("1", "true", "yes", "on"):
        return True
    if text in ("0", "false", "no", "off"):
        return False
    raise _bad(dotted, env, val, "a boolean (true/false)")


def as_paths(dotted: str, env: str, default: List[Path]) -> List[Path]:
    """Directory list: a YAML list or a comma-separated environment variable, both accepted."""
    val, _ = value(dotted, env, None)
    if val is None:
        return list(default)
    if isinstance(val, str):
        items = [x for x in val.split(",") if x.strip()]
    elif isinstance(val, (list, tuple)):
        items = [str(x) for x in val if str(x).strip()]
    else:
        raise _bad(dotted, env, val, "a list of directories")
    return [resolve_path(x) for x in items]


def as_path(dotted: str, env: str, default: Path) -> Path:
    """A single path. A list in yaml is a type error; report it rather than quietly
    taking the first element."""
    val, _ = value(dotted, env, None)
    if val is None:
        return default
    if isinstance(val, (list, tuple, dict)):
        raise _bad(dotted, env, val, "a path string")
    return resolve_path(str(val))
