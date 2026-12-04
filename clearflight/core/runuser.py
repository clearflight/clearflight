"""Run user bootstrap: create the low-privilege run user automatically; root and sudo
privilege escalation are forbidden by default.

As a lightweight CI tool, step subprocesses are forced to drop to a low-privilege user;
running arbitrary commands as root and sudo/su escalation are both blocked (by default we
do not write sudoers, and we clean up legacy auto-written entries).
"""
from __future__ import annotations

import os
import shutil
import subprocess
from typing import Optional, Tuple

try:                        # POSIX only: Windows has no account database to read
    import pwd
except ImportError:         # pragma: no cover - exercised on Windows
    pwd = None  # type: ignore assignment

from . import hostenv
from .config import Settings, get_settings
from .logging import get_logger

_log = get_logger("clearflight.runuser")

SUDOERS_DIR = "/etc/sudoers.d"


def ensure_run_user(settings: Optional[Settings] = None) -> Tuple[Optional[int], Optional[int]]:
    """Ensure the demoted user exists and return (uid, gid); (None, None) when privilege
    drop is disabled.

    Idempotent: if the user exists, return its uid/gid without recreating it and without
    overwriting existing sudoers.
    """
    settings = settings or get_settings()
    if hostenv.IS_WINDOWS or pwd is None:
        # Not a degraded path: there is no second identity to switch to, and pretending
        # otherwise would fail at the first step with an opaque OSError.
        _log.info("Windows: privilege drop is not available, steps run as the service account")
        return None, None
    if not settings.demote_enabled:
        return None, None

    name = settings.effective_run_user
    if (settings.run_user or "").strip() in ("", "root"):
        _log.warning("Running as root is forbidden, forcing privilege drop to %s "
                     "(CLEARFLIGHT_RUN_USER=%r is ignored)",
                     name, settings.run_user)
    # User already exists -> return directly
    try:
        pw = pwd.getpwnam(name)
        _sync_sudo(name, settings)
        return pw.pw_uid, pw.pw_gid
    except KeyError:
        pass

    # Belt and suspenders: a non-root process cannot create system users (already ruled
    # out by demote_enabled, kept for clarity)
    if not hostenv.is_root():
        _log.warning("Started as non-root, cannot create run user %s, "
                     "privilege drop disabled", name)
        return None, None

    if shutil.which("useradd") is None:
        _log.warning("useradd not found, cannot create run user %s, privilege drop disabled", name)
        return None, None

    try:
        subprocess.run(
            ["useradd", "-r", "-m", "-d", f"/var/lib/{name}",
             "-s", "/bin/sh", name],
            check=True, capture_output=True, text=True,
        )
    except subprocess.CalledProcessError as exc:
        _log.warning("Failed to create run user %s: %s, privilege drop disabled",
                     name, (exc.stderr or "").strip() or exc)
        return None, None

    pw = pwd.getpwnam(name)
    _sync_sudo(name, settings)
    _log.info("Created run user %s (uid=%s gid=%s)", name, pw.pw_uid, pw.pw_gid)
    return pw.pw_uid, pw.pw_gid


def _sync_sudo(name: str, settings: Settings) -> None:
    """Write or remove /etc/sudoers.d/<name> according to the config.

    - configure_sudo=true  -> write NOPASSWD (do not overwrite if present, so manual
      tightening is preserved)
    - configure_sudo=false -> remove the template entry written by earlier versions
      (sudo escalation fully forbidden)
    """
    if not hostenv.is_root():
        return
    path = os.path.join(SUDOERS_DIR, name)
    template = f"{name} ALL=(ALL) NOPASSWD: ALL"
    if settings.configure_sudo:
        if os.path.exists(path):
            return
        try:
            os.makedirs(SUDOERS_DIR, exist_ok=True)
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o440)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(template + "\n")
            os.chmod(path, 0o440)
            _log.info("Wrote sudoers NOPASSWD for run user %s (%s)", name, path)
        except OSError as exc:
            _log.warning("Failed to write sudoers: %s", exc)
        return
    # sudo forbidden: remove only the template entry we wrote, leave manual ops config alone
    try:
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as fh:
                if template in fh.read():
                    os.remove(path)
                    _log.info("Removed sudoers for run user %s "
                              "(sudo escalation forbidden): %s", name, path)
    except OSError as exc:
        _log.warning("Failed to remove sudoers (please clean up %s manually): %s", path, exc)
