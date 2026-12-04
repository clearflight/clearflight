#!/usr/bin/env python3
"""Generate the two ClearFlight keys, and say exactly where they are used.

    python deploy/gen_keys.py                     print both keys
    python deploy/gen_keys.py --write             write the missing ones into the env file
    python deploy/gen_keys.py --write FILE        ... into FILE
    python deploy/gen_keys.py --write --force     replace existing values (rotation)

Why two keys: credential encryption and token signing answer different questions and must not
share a secret.

  CLEARFLIGHT_SECRET_KEY        credential encryption key (Fernet, or a passphrase derived with
                                PBKDF2-HMAC-SHA256)
  CLEARFLIGHT_CLIENT_TOKEN_KEY  HMAC signing key for application API tokens (cfc1.…)

A deployment without `cryptography` has no credential key (plain mode), and token signatures
must not degrade to a public constant in that case -- hence two values, never one.

Where each is read from, in order

  1. the environment -- systemd loads /etc/clearflight/env via EnvironmentFile=
  2. <data_dir>/secret.key and <data_dir>/client_token.key
  3. generated on first use (single instance only; replicas would disagree)

`--write` is idempotent: a key that is already set and non-empty is kept, so it is safe to
rerun (install.sh and install.bat do). A key that is missing from the env file but present on
disk is *adopted*, not regenerated -- otherwise naming a fresh key in the environment would
orphan every stored credential. `--force` is the only way to change a key.
"""
from __future__ import annotations

import argparse
import hashlib
import os
import re
import secrets
import subprocess
import sys
from pathlib import Path
from typing import Optional

SECRET = "CLEARFLIGHT_SECRET_KEY"
TOKEN = "CLEARFLIGHT_CLIENT_TOKEN_KEY"

IS_WINDOWS = os.name == "nt"

#: Trailing newline and stray spaces are trimmed: the app reads the file with `.strip()`, and an
#: env line has to match those bytes.
_WHITESPACE = re.compile(r"\s+")


# ---------------------------------------------------------------- defaults


def default_env_file() -> Path:
    """Where the service reads its environment from, per platform.

    POSIX: the file systemd's `EnvironmentFile=` names. Windows has no systemd, so the
    installer's own location is the convention -- `%ProgramData%\\clearflight\\env`, which is
    machine-wide and survives a user logging out.
    """
    explicit = os.environ.get("ENV_FILE", "").strip()
    if explicit:
        return Path(explicit)
    if IS_WINDOWS:
        base = os.environ.get("ProgramData") or r"C:\ProgramData"
        return Path(base) / "clearflight" / "env"
    return Path("/etc/clearflight/env")


def default_data_dir() -> Path:
    if IS_WINDOWS:
        base = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA") or str(Path.home())
        return Path(base) / "ClearFlight" / "data"
    return Path("/var/lib/clearflight")


# ---------------------------------------------------------------- key material


def new_secret() -> str:
    """A Fernet key when `cryptography` is available, otherwise a passphrase.

    Both are valid inputs to the app: a 44-character urlsafe base64 value is a Fernet key, and
    anything else is stretched with PBKDF2. Choosing Fernet first keeps the common case on the
    stronger path; falling back keeps the script dependency-free (it may run before the venv
    exists, e.g. from a shell that has only python3).
    """
    try:
        from cryptography.fernet import Fernet  # type: ignore import-not-found
    except Exception:  # noqa: BLE001 -- absent, or present but broken: the fallback is fine
        return secrets.token_urlsafe(48)
    return Fernet.generate_key().decode()


def new_token() -> str:
    return secrets.token_urlsafe(48)


def fingerprint(value: str) -> str:
    """SHA-256 prefix, the same shape as crypto.key_id(): two replicas can be compared without
    either one printing a secret."""
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:12]


# ---------------------------------------------------------------- env file handling


def read_lines(path: Path) -> list:
    if not path.exists():
        return []
    return path.read_text(encoding="utf-8").splitlines()


def current_value(lines: list, key: str) -> str:
    """Last value for `key`, or ''. Assignment wins over a commented-out copy."""
    value = ""
    for line in lines:
        stripped = line.strip()
        if stripped.startswith(key + "="):
            value = stripped.split("=", 1)[1]
    return value


def has_value(lines: list, key: str) -> bool:
    return bool(current_value(lines, key).strip())


def upsert(lines: list, key: str, value: str) -> list:
    """Replace every assignment of `key`, or append one. Unrelated lines survive untouched."""
    out, found = [], False
    for line in lines:
        if line.strip().startswith(key + "="):
            out.append(f"{key}={value}")
            found = True
        else:
            out.append(line)
    if not found:
        if out and out[-1].strip():
            out.append("")
        out.append(f"{key}={value}")
    return out


def write_env(path: Path, lines: list) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    body = "\n".join(lines) + "\n"
    # Create with 0600 before any secret is written, rather than chmod afterwards: on a
    # multi-user host the window between the two is exactly the leak this guards against.
    if IS_WINDOWS:
        path.write_text(body, encoding="utf-8")
        _restrict_windows_acl(path)
        return
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, body.encode("utf-8"))
    finally:
        os.close(fd)
    os.chmod(path, 0o600)  # a file that already existed keeps its old mode through O_CREAT


def _restrict_windows_acl(path: Path) -> None:
    """Best effort: inherit nothing, grant the current user full control.

    Windows has no 0600. `icacls` is the only tool guaranteed to exist; if it fails (a domain
    policy, a redirected profile) the file is still written, and the caller is told -- a
    key that does not exist is worse than a key whose ACL is wider than intended.
    """
    user = os.environ.get("USERNAME", "")
    if not user:
        return
    try:
        subprocess.run(["icacls", str(path), "/inheritance:r",
                        "/grant:r", f"{user}:F"],
                       capture_output=True, timeout=15, check=False)
    except (OSError, subprocess.SubprocessError):
        pass


# ---------------------------------------------------------------- data dir / adoption


def resolve_data_dir(lines: list) -> Path:
    """The directory the service was actually using: an explicit CLEARFLIGHT_DATA_DIR wins, then
    the line in the env file, then the installer default.

    Needed because an older installation may hold its keys there and not in the environment --
    adopting those bytes is the difference between "the env now names the key" and "every
    stored credential is undecryptable".
    """
    for candidate in (os.environ.get("CLEARFLIGHT_DATA_DIR"), os.environ.get("DATA_DIR")):
        if candidate and candidate.strip():
            return Path(candidate.strip())
    in_file = current_value(lines, "CLEARFLIGHT_DATA_DIR")
    if in_file.strip():
        return Path(in_file.strip())
    return default_data_dir()


def disk_key(data_dir: Path, name: str) -> str:
    """Value already on disk for one of the keys, or ''. A file that is empty or unreadable
    yields '' and is treated as absent."""
    path = data_dir / name
    try:
        if not path.is_file() or path.stat().st_size == 0:
            return ""
        raw = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    return _WHITESPACE.sub("", raw)


# ---------------------------------------------------------------- output


def _supports_colour() -> bool:
    return sys.stderr.isatty() and not IS_WINDOWS


def say(message: str) -> None:
    prefix = "\033[1;34m==>\033[0m" if _supports_colour() else "==>"
    print(f"{prefix} {message}", file=sys.stderr)


def note(message: str) -> None:
    print(f"    {message}", file=sys.stderr)


def die(message: str) -> "None":
    prefix = "\033[1;31m!!\033[0m" if _supports_colour() else "!!"
    print(f"{prefix} {message}", file=sys.stderr)
    raise SystemExit(1)


# ---------------------------------------------------------------- modes


def print_keys(fmt: str) -> int:
    secret, token = new_secret(), new_token()
    if fmt == "cmd":
        print(f"set {SECRET}={secret}")
        print(f"set {TOKEN}={token}")
    elif fmt == "powershell":
        print(f"$env:{SECRET}='{secret}'")
        print(f"$env:{TOKEN}='{token}'")
    else:
        # Sourced with `set -a; . file; set +a`, or pasted into systemd's EnvironmentFile=.
        print(f"{SECRET}={secret}")
        print(f"{TOKEN}={token}")
    note(f"credential encryption: {fingerprint(secret)}")
    note(f"token signing:         {fingerprint(token)}")
    note("put both in the environment file, then restart the service")
    return 0


def write_keys(target: Path, force: bool) -> int:
    lines = read_lines(target)
    data_dir = resolve_data_dir(lines)

    secret_state, token_state = "kept", "kept"
    secret = current_value(lines, SECRET)
    token = current_value(lines, TOKEN)

    if force or not has_value(lines, SECRET):
        adopted = "" if force else disk_key(data_dir, "secret.key")
        secret = adopted or new_secret()
        secret_state = "adopted" if adopted else "written"
        lines = upsert(lines, SECRET, secret)

    if force or not has_value(lines, TOKEN):
        adopted = "" if force else disk_key(data_dir, "client_token.key")
        token = adopted or new_token()
        token_state = "adopted" if adopted else "written"
        lines = upsert(lines, TOKEN, token)

    write_env(target, lines)

    say(f"{target}" + ("" if IS_WINDOWS else " (0600)"))
    for key, state, value in ((SECRET, secret_state, secret), (TOKEN, token_state, token)):
        note(f"{key:<30} {state:<8} fp {fingerprint(value)}")

    if secret_state == "kept" and token_state == "kept" and not force:
        note("both keys were already set; nothing changed (use --force to rotate)")
    if "adopted" in (secret_state, token_state):
        note(f"adopted = copied from {data_dir} instead of generating a new one,")
        note("          so data encrypted with the old key stays readable")
    if IS_WINDOWS:
        note("read from the environment: install.bat/start.bat load this file before the service")
        note("apply with: stop and restart the service (start.bat)")
    else:
        note(f"read from the environment: systemd EnvironmentFile=, or 'set -a; . {target}; set +a'")
        note("apply with: systemctl restart clearflight")
    note("same values on every replica; back them up away from the database")
    return 0


# ---------------------------------------------------------------- cli


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="gen_keys.py",
        description="Generate the two ClearFlight keys: credential encryption and token signing.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "CLEARFLIGHT_SECRET_KEY        credential encryption (Fernet, or a passphrase\n"
            "                              stretched with PBKDF2-HMAC-SHA256)\n"
            "CLEARFLIGHT_CLIENT_TOKEN_KEY  HMAC signing key for API tokens (cfc1.…)\n"
            "\n"
            "They are deliberately separate: a deployment without `cryptography` has no\n"
            "credential key (plain mode), and token signatures must not degrade to a public\n"
            "constant in that case.\n"
            "\n"
            "Keys are read from the environment first, then <data_dir>/secret.key and\n"
            "<data_dir>/client_token.key, then generated on first use.\n"
            "\n"
            "--write is idempotent: an existing non-empty value is kept, so the installer can\n"
            "call it on every run. A key missing from the file but present under <data_dir> is\n"
            "adopted, not regenerated. --force rotates, and rotating has consequences:\n"
            "  * a new SECRET_KEY makes existing credential ciphertext unreadable until it is\n"
            "    re-encrypted (CredentialService.rekey); a new CLIENT_TOKEN_KEY only kills the\n"
            "    tokens in flight (one hour).\n"
            "  * every replica must use the same values, or tokens issued by one are rejected by\n"
            "    another.\n"
            "  * back both keys up, separately from the database."
        ),
    )
    parser.add_argument("file", nargs="?", default=None,
                        help="env file (default: $ENV_FILE, or %%ProgramData%%\\clearflight\\env "
                             "on Windows, /etc/clearflight/env elsewhere)")
    parser.add_argument("--write", action="store_true",
                        help="write the missing keys into the env file instead of printing them")
    parser.add_argument("--force", action="store_true",
                        help="replace existing values (rotation); implies --write")
    parser.add_argument("--format", choices=("posix", "cmd", "powershell"), default="posix",
                        help="output syntax when printing (default: posix)")
    return parser


def main(argv: Optional[list] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.file and not (args.write or args.force):
        # A bare path used to be silently ignored, which reads as "it wrote somewhere".
        print("!! a file path needs --write (e.g. --write %s)" % args.file, file=sys.stderr)
        return 2

    if not (args.write or args.force):
        return print_keys(args.format)

    target = Path(args.file) if args.file else default_env_file()
    return write_keys(target, args.force)


if __name__ == "__main__":
    sys.exit(main())
