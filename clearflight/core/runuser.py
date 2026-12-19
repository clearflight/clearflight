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
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

try:                        # POSIX only: Windows has no account database to read
    import grp
    import pwd
except ImportError:         # pragma: no cover - exercised on Windows
    grp = None  # type: ignore assignment
    pwd = None  # type: ignore assignment

from . import hostenv
from .config import Settings, get_settings
from .logging import get_logger

_log = get_logger("clearflight.runuser")

SUDOERS_DIR = "/etc/sudoers.d"

#: Reserved UID range for per-application accounts. Kept in sync with migration 0012
#: (2,000,000-2,999,999): clear of system accounts/users and inside signed 32-bit limits.
APP_UID_MIN = 2_000_000
APP_UID_MAX = 2_999_999


@dataclass(frozen=True)
class RunIdentity:
    """The identity a step executes as.

    `user` stays the account name because Ansible's `su` and tool preflight (`runuser -u`)
    speak names; `uid`/`gid`/`groups` are what subprocess uses so a per-app account cannot
    inherit the service's supplementary groups (docker, libvirt, disk, ...).
    """

    user: str
    uid: int
    gid: int
    groups: Tuple[int, ...] = ()
    group: str = ""
    app_id: str = ""

    @property
    def is_app(self) -> bool:
        return bool(self.app_id)


def app_user_name(app_id: str) -> str:
    """Local account name for an application: `cf-<app_id>` (max 18 chars)."""
    return f"cf-{app_id}"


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



# ---------------------------------------------------------------- per-application identity


def runtime_group(settings: Optional[Settings] = None) -> Tuple[str, int]:
    """The shared runtime group (the legacy `clearflight-runner` group by default).

    Every per-app UID is a supplementary member of this group only, so it can traverse
    `/var/lib/clearflight` and read `/opt/clearflight` (modules, venv, code) without gaining
    the legacy runner's docker/sudo memberships.

    Raises RuntimeError when the group cannot be resolved: callers are about to drop a step
    and must fail closed rather than silently run with another identity.
    """
    settings = settings or get_settings()
    if pwd is None or grp is None:
        raise RuntimeError("no account database on this platform")
    user = settings.effective_run_user
    if not settings.run_group:
        try:
            pw = pwd.getpwnam(user)
        except KeyError:
            if hostenv.is_root():
                ensure_run_user(settings)
                pw = pwd.getpwnam(user)
            else:
                raise RuntimeError(f"runtime user {user!r} does not exist") from None
        try:
            return grp.getgrgid(pw.pw_gid).gr_name, pw.pw_gid
        except KeyError:
            raise RuntimeError(f"runtime user {user!r} has no group") from None
    name = settings.run_group.strip()
    try:
        return name, grp.getgrnam(name).gr_gid
    except KeyError:
        raise RuntimeError(f"runtime group {name!r} does not exist") from None


def _run_privileged(argv: List[str], what: str) -> None:
    if not hostenv.is_root():
        raise RuntimeError(f"cannot {what}: the service is not running as root")
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(f"cannot {what}: {exc}") from exc
    if proc.returncode != 0:
        raise RuntimeError(f"cannot {what}: {(proc.stderr or proc.stdout or '').strip()}"
                           or f"{argv[0]} exited {proc.returncode}")


def ensure_app_user(app_id: str, uid: int, settings: Optional[Settings] = None
                    ) -> Tuple[str, int, int]:
    """Create (idempotently) the local account for one application and return its identity.

    The account gets its own primary group (gid == uid) and is added only to the shared
    runtime group. It has no login shell and no writable home; failure raises RuntimeError so
    the run fails closed instead of falling back to another tenant's UID or root.
    """
    settings = settings or get_settings()
    if pwd is None or grp is None:
        raise RuntimeError("per-application UID isolation requires POSIX accounts")
    uid = int(uid)
    lo = int(getattr(settings, "app_uid_min", APP_UID_MIN))
    hi = int(getattr(settings, "app_uid_max", APP_UID_MAX))
    if not (lo <= uid <= hi):
        raise RuntimeError(f"application UID {uid} is outside the reserved range {lo}-{hi}")
    name = app_user_name(app_id)
    runtime_name, runtime_gid = runtime_group(settings)

    try:
        pw = pwd.getpwnam(name)
    except KeyError:
        # The numeric UID must not already belong to another account (a hand-made user in
        # the reserved range) and the group name must be ours.
        try:
            other = pwd.getpwuid(uid)
        except KeyError:
            other = None
        if other is not None and other.pw_name != name:
            raise RuntimeError(f"UID {uid} for application {app_id} is already used by "
                               f"account {other.pw_name!r}") from None
        try:
            gr = grp.getgrgid(uid)
        except KeyError:
            gr = None
        if gr is not None and gr.gr_name != name:
            raise RuntimeError(f"GID {uid} for application {app_id} is already used by "
                               f"group {gr.gr_name!r}") from None
        if gr is None:
            if shutil.which("groupadd") is None:
                raise RuntimeError("cannot create application group: groupadd not found")
            try:
                _run_privileged(["groupadd", "-g", str(uid), name], f"create group {name}")
            except RuntimeError:
                # Another process/instance may have created it between the lookup and here.
                try:
                    existing_group = grp.getgrgid(uid)
                except KeyError:
                    raise
                if existing_group.gr_name != name:
                    raise
        if shutil.which("useradd") is None:
            raise RuntimeError("cannot create application account: useradd not found")
        shell = "/usr/sbin/nologin" if os.path.exists("/usr/sbin/nologin") else "/bin/false"
        home = str(Path(settings.data_dir) / "app-home" / name)
        try:
            _run_privileged(
                ["useradd", "-M", "-u", str(uid), "-g", name, "-G", runtime_name,
                 "-d", home, "-s", shell, name],
                f"create application account {name}",
            )
        except RuntimeError:
            # Same cross-process race: accept the account only if it is ours.
            try:
                existing = pwd.getpwnam(name)
            except KeyError:
                raise
            if existing.pw_uid != uid:
                raise
        pw = pwd.getpwnam(name)
    else:
        if pw.pw_uid != uid:
            raise RuntimeError(f"account {name} exists with uid {pw.pw_uid}, expected {uid}")

    # An existing account may have been created before this check (or stripped by hand):
    # make sure the runtime group membership is present for `runuser` / Ansible `su`.
    try:
        members = set(grp.getgrnam(runtime_name).gr_mem)
    except KeyError:
        members = set()
    if name not in members:
        if shutil.which("usermod") is None:
            raise RuntimeError(f"cannot add {name} to runtime group {runtime_name}: usermod not found")
        _run_privileged(["usermod", "-aG", runtime_name, name],
                        f"add {name} to runtime group {runtime_name}")

    # Private home directory: keeps tools that insist on a passwd home writable, while being
    # inaccessible to every other application (0700). HOME for steps is still the workspace.
    try:
        parent = Path(settings.data_dir) / "app-home"
        parent.mkdir(parents=True, exist_ok=True)
        os.chmod(parent, 0o750)
        if hostenv.is_root():
            try:
                os.chown(parent, 0, runtime_gid)
            except OSError:
                pass
        home = parent / name
        home.mkdir(mode=0o700, exist_ok=True)
        os.chmod(home, 0o700)
        if hostenv.is_root():
            os.chown(home, uid, pw.pw_gid)
    except OSError:
        # HOME is the workspace; a missing passwd home must not fail the step.
        _log.debug("could not prepare app home for %s", name, exc_info=True)

    return name, pw.pw_uid, pw.pw_gid


def _managed_app_account(pw: "pwd.struct_passwd", settings: Settings) -> bool:
    """Whether a local account looks like one we created for an application.

    Guards stale-account cleanup: only `cf-*` names inside the configured UID range whose
    primary group is their own same-named group are considered ours. Anything else (a
    hand-made account that happens to start with `cf-`, or an unrelated service user) is
    left alone.
    """
    name = pw.pw_name
    if not name.startswith("cf-"):
        return False
    lo = int(getattr(settings, "app_uid_min", APP_UID_MIN))
    hi = int(getattr(settings, "app_uid_max", APP_UID_MAX))
    if not (lo <= pw.pw_uid <= hi):
        return False
    if pw.pw_gid != pw.pw_uid:
        return False
    try:
        return grp.getgrgid(pw.pw_gid).gr_name == name
    except KeyError:
        return False


def _delete_managed_account(pw: "pwd.struct_passwd", settings: Settings) -> None:
    """Delete one application account, its group and its private home.

    `userdel` refuses while a process of that account is still running; we deliberately do
    not pass `-f` so a live step cannot have its identity pulled out from under it. The
    caller logs the error and the next reconcile retries.
    """
    name = pw.pw_name
    if shutil.which("userdel") is None:
        raise RuntimeError("cannot delete account: userdel not found")
    proc = subprocess.run(["userdel", name], capture_output=True, text=True, timeout=60)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip() or f"exit {proc.returncode}"
        raise RuntimeError(f"cannot delete account {name}: {detail}")
    try:
        if grp.getgrgid(pw.pw_gid).gr_name == name and shutil.which("groupdel"):
            subprocess.run(["groupdel", name], capture_output=True, text=True, timeout=60)
    except KeyError:
        pass
    shutil.rmtree(Path(settings.data_dir) / "app-home" / name, ignore_errors=True)


def reconcile_app_users(repos: Any, settings: Optional[Settings] = None,
                        remove_stale: bool = True) -> Dict[str, Any]:
    """Converge this host's application accounts to the database mapping.

    Every instance runs this at startup and periodically so a fresh node does not wait for
    an application's first run to create its account, and stale `cf-*` accounts left on a
    node by an application deleted on another node are cleaned up. The database is the
    source of truth:

    * missing accounts are created from `applications.runner_uid`;
    * an account with the right name but a different UID (application deleted, then
      recreated under the same id with a new UID) is removed and recreated with the DB UID;
    * local managed accounts whose application no longer exists are deleted, so a recreated
      application can be created cleanly and `/etc/passwd` stays tidy.

    Idempotent and best-effort per account: one failure is recorded in `failed` and logged
    without aborting the rest. Failures are also fail-closed at run time because
    `ensure_app_user` is still called before every step. Skips cleanly (with `skipped`
    reason) when privilege drop/isolation is off, the process is not root, or the platform
    has no POSIX account database.
    """
    settings = settings or get_settings()
    summary: Dict[str, Any] = {"ensured": 0, "created": 0, "fixed": 0, "removed": 0,
                               "failed": {}, "skipped": ""}
    if not settings.demote_enabled or not settings.app_uid_isolation:
        summary["skipped"] = "disabled"
        return summary
    if pwd is None or grp is None:
        summary["skipped"] = "platform has no POSIX accounts"
        return summary
    if not hostenv.is_root():
        summary["skipped"] = "not running as root"
        return summary
    try:
        ensure_run_user(settings)
        runtime_group(settings)
    except Exception as exc:  # noqa: BLE001 - reported through failed map
        summary["failed"]["runtime"] = str(exc)
        _log.warning("UID reconcile: runtime identity unavailable: %s", exc)
        return summary
    try:
        apps = repos.applications.list(limit=100000)
    except Exception as exc:  # noqa: BLE001 - DB unavailable; startup continues
        summary["skipped"] = f"applications unavailable: {exc}"
        return summary

    expected: Dict[str, int] = {}
    for app in apps:
        app_id = str(app.get("id") or "")
        if not app_id:
            continue
        name = app_user_name(app_id)
        try:
            uid = app.get("runner_uid")
            if uid is None:
                uid = repos.applications.ensure_runner_uid(app_id)
            uid = int(uid)
            expected[name] = uid
            existing = None
            try:
                existing = pwd.getpwnam(name)
            except KeyError:
                pass
            if existing is not None and existing.pw_uid != uid:
                if not _managed_app_account(existing, settings):
                    raise RuntimeError(
                        f"account {name} exists with uid {existing.pw_uid}, expected {uid}"
                        " (not a managed application account; refusing to replace it)")
                _delete_managed_account(existing, settings)
                summary["fixed"] += 1
                existing = None
            ensure_app_user(app_id, uid, settings)
            summary["ensured"] += 1
            if existing is None:
                summary["created"] += 1
        except Exception as exc:  # noqa: BLE001 - one bad app must not stop the others
            summary["failed"][name] = str(exc)
            _log.warning("UID reconcile failed for application %s: %s", app_id, exc)

    if remove_stale:
        for pw in pwd.getpwall():
            name = pw.pw_name
            if name in expected or not _managed_app_account(pw, settings):
                continue
            try:
                _delete_managed_account(pw, settings)
                summary["removed"] += 1
            except Exception as exc:  # noqa: BLE001
                summary["failed"][name] = str(exc)
                _log.warning("UID reconcile could not remove stale account %s: %s",
                             name, exc)

    if summary["failed"]:
        _log.warning("Application UID reconcile finished with failures: %s",
                     summary["failed"])
    elif summary["created"] or summary["fixed"] or summary["removed"]:
        _log.info("Application UID reconcile: ensured=%s created=%s fixed=%s removed=%s",
                  summary["ensured"], summary["created"], summary["fixed"],
                  summary["removed"])
    return summary


def remove_app_user(app_id: str, uid: Optional[int] = None,
                    settings: Optional[Settings] = None) -> None:
    """Best-effort removal of an application's local account (used on app deletion/tests).

    UIDs are never reused, so skipping a deletion is safe; this only keeps `/etc/passwd`
    tidy. Never raises: callers are cleanup paths.
    """
    settings = settings or get_settings()
    if pwd is None or grp is None or not hostenv.is_root():
        return
    name = app_user_name(app_id)
    try:
        pw = pwd.getpwnam(name)
    except KeyError:
        return
    if uid is not None and pw.pw_uid != uid:
        return
    if shutil.which("userdel"):
        subprocess.run(["userdel", name], capture_output=True, timeout=60)
    try:
        if grp.getgrgid(pw.pw_gid).gr_name == name and shutil.which("groupdel"):
            subprocess.run(["groupdel", name], capture_output=True, timeout=60)
    except KeyError:
        pass
    shutil.rmtree(Path(settings.data_dir) / "app-home" / name, ignore_errors=True)
