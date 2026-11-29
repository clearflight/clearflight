"""git source sync for workflows: check the repository out into the app directory and record
the rev.

## Why "manual sync + pinned rev"

Which yml a workflow run uses must be **the version explicitly chosen at that moment**, not
"whatever happens to be on the server disk right now". Therefore:

- sync is an **explicit action** (once automatically at registration, then whenever "sync" is
  clicked), and never a sneaky pull before a run;
- after syncing, the `rev` (commit sha) is stored in applications, and a run copies that rev
  into runs, so comparing the two tells you exactly which commit was executed;
- a failed sync must **keep the error and clear the rev**, never lying with "the previous
  content + a new rev".

## Credentials

Reuse the existing scm credentials (username / password / ssh_key_data) and obtain plaintext
via CredentialService.resolve() -- the only plaintext exit in the whole project, and it is
registered with redact for log masking. The plaintext only goes into the git subprocess
environment and a 0600 temporary file: never into the database, never into logs.

- http(s): write a GIT_ASKPASS script that reads the username/password from environment
  variables, and set GIT_TERMINAL_PROMPT=0 (with credentials configured, stop hanging on the
  interactive prompt).
- ssh: GIT_SSH_COMMAND points at the private key, with IdentitiesOnly=yes (keep ssh-agent out
  of it).
"""
from __future__ import annotations

import shutil
import subprocess
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional

from ..core.config import Settings, get_settings
from ..core.logging import get_logger
from ..repositories import Repositories, get_repositories
from .errors import BadRequest, NotFound
from .git_credentials import GitCredentialEnv, hide_command
from .workflow_source import repo_dir, validate_repo_url

_log = get_logger("clearflight.sync")

# One lock per app: concurrent clones of the same repository step on each other (.git/lock)
_LOCKS: Dict[str, threading.Lock] = {}
_LOCKS_GUARD = threading.Lock()

_MAX_ERROR_LEN = 500


def _app_lock(app_id: str) -> threading.Lock:
    with _LOCKS_GUARD:
        lock = _LOCKS.get(app_id)
        if lock is None:
            lock = threading.Lock()
            _LOCKS[app_id] = lock
        return lock


class WorkflowSyncService:
    def __init__(self, repos: Optional[Repositories] = None,
                 settings: Optional[Settings] = None):
        self.repos = repos or get_repositories()
        self.settings = settings or get_settings()

    # ---------------------------------------------------------------- sync

    def sync(self, app_id: str, actor: str = "", request_id: str = "") -> Dict[str, Any]:
        app = self.repos.applications.get(app_id)
        if not app:
            raise NotFound(f"Application not found: {app_id}")
        repo = (app.get("workflow_repo") or "").strip()
        if not repo:
            raise BadRequest("This application has no workflow repository configured, "
                             "nothing to sync")
        try:
            url = validate_repo_url(repo)
        except ValueError as exc:
            raise BadRequest(str(exc)) from exc

        branch = (app.get("workflow_branch") or "").strip() or "main"
        dest = repo_dir(self.settings, app_id)

        with _app_lock(app_id):
            try:
                rev = self._checkout(url, branch, dest, app)
            except Exception as exc:      # every failure lands in sync_error; no escaping
                msg = str(exc) or exc.__class__.__name__
                self.repos.applications.update_sync_state(app_id, error=_truncate(msg))
                _log.warning("Workflow sync failed for app %s: %s", app_id, msg)
                self.repos.audit.record(
                    action="workflow.sync", actor=actor, request_id=request_id,
                    target_type="application", target_id=app_id, application_id=app_id,
                    details={"repo": repo, "branch": branch, "ok": False, "error": _truncate(msg)})
                return {"application_id": app_id, "ok": False, "rev": "", "error": msg}

            self.repos.applications.update_sync_state(app_id, rev=rev)

        _log.info("Workflow sync finished for app %s rev=%s", app_id, rev[:12])
        self.repos.audit.record(
            action="workflow.sync", actor=actor, request_id=request_id,
            target_type="application", target_id=app_id, application_id=app_id,
            details={"repo": repo, "branch": branch, "ok": True, "rev": rev[:12]})
        return {"application_id": app_id, "ok": True, "rev": rev, "error": ""}

    # ---------------------------------------------------------------- git

    def _checkout(self, url: str, branch: str, dest: Path,
                  app: Dict[str, Any]) -> str:
        if shutil.which("git") is None:
            raise BadRequest("Git is not installed on the server, cannot sync the workflow "
                             "repository")

        with GitCredentialEnv(
                self.repos, (app.get("scm_credential") or "").strip(),
                (app.get("id") or "")) as (env, _configured):
            dest.parent.mkdir(parents=True, exist_ok=True)
            if (dest / ".git").exists():
                # The repository URL is editable, so a plain `fetch` would keep pulling the
                # *old* remote: changing the address silently did nothing after the first
                # clone, and "save and sync" reported success for a repository it never
                # touched. Point origin at the configured URL every time.
                self._run(["git", "-C", str(dest), "remote", "set-url", "origin", url], env)
                self._run(["git", "-C", str(dest), "fetch", "--all", "--prune"], env)
                self._run(["git", "-C", str(dest), "checkout", branch], env)
                # The local branch may lag behind the remote (someone force pushed, or local
                # changes were left behind)
                self._run(["git", "-C", str(dest), "reset", "--hard",
                           f"origin/{branch}"], env)
            else:
                # The directory exists but is not a git repository (files placed by hand
                # earlier): do not lose data, refuse instead
                if dest.exists() and any(dest.iterdir()):
                    raise BadRequest(
                        f"Directory already exists and is not empty, and it is not a git "
                        f"repository: {dest} (clean it up and retry)")
                self._run(["git", "clone", "--branch", branch, url, str(dest)], env)
            return _rev(dest, env)

    def _run(self, cmd: List[str], env: Dict[str, str]) -> str:
        timeout = int(self.settings.workflow_sync_timeout or 300)
        try:
            proc = subprocess.run(
                cmd, capture_output=True, text=True, timeout=timeout, env=env,
                # Forbid git from reading an interactive terminal; with credentials missing
                # an error beats hanging
                stdin=subprocess.DEVNULL,
            )
        except subprocess.TimeoutExpired as exc:
            raise BadRequest(
                f"git operation timed out ({timeout}s): {' '.join(hide_command(cmd))}") from exc
        except OSError as exc:
            raise BadRequest(f"git execution failed: {exc}") from exc
        if proc.returncode != 0:
            detail = _truncate(proc.stderr.strip() or proc.stdout.strip())
            raise BadRequest(f"git failed: {' '.join(hide_command(cmd))}\n{detail}")
        return proc.stdout


def _rev(dest: Path, env: Dict[str, str]) -> str:
    timeout = 10
    try:
        proc = subprocess.run(
            ["git", "-C", str(dest), "rev-parse", "HEAD"],
            capture_output=True, text=True, timeout=timeout, env=env,
        )
    except Exception:
        return ""
    return proc.stdout.strip() if proc.returncode == 0 else ""


def _truncate(text: str) -> str:
    text = (text or "").strip()
    if len(text) <= _MAX_ERROR_LEN:
        return text
    return text[:_MAX_ERROR_LEN] + "… (truncated)"
