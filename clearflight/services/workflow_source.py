"""Workflow source resolution: local directory or git repository checkout.

## Why an extra layer

`Settings.for_application()` is a **pure function** (it does not read the database and may be
called at any time); it can only assemble a fixed directory from the app_id. But "this app's
workflow comes from a git repository" is a **database fact** -- stored in the applications
table, and it changes. Stuffing database reads into `for_application` would make the config
layer depend on the repository layer and turn it from a pure function into one with side
effects (it could raise, it could be slow) -- too high a price.

So this thin layer does the resolving: `app_settings()` first takes the derived result of
`for_application()`, then overrides `workflow_dirs` with the git checkout directory according
to the stored config.

## Directory conventions

- The git checkout lives in `data_dir/apps/<app_id>/workflow_repo` (separate from the local
  `workflows/`, so "files placed by hand earlier" and "files from the repository" do not mix
  and lose their provenance).
- When `workflow_subdir` is set, one more subdirectory level is appended.
- **With a repo configured, only the repo counts**: even if the checkout has not happened yet
  (the directory does not exist) we do not fall back to the local directory. That way "empty
  list + an explicit sync error on the page" is far easier to diagnose than "a batch of files
  of unknown origin quietly mixed in".
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Dict, Optional

from ..core.config import Settings
from ..core.logging import get_logger

_log = get_logger("clearflight.workflows")

# Directory name of the git checkout (relative to the app directory)
WORKFLOW_REPO_DIRNAME = "workflow_repo"

_REPO_RE = re.compile(r"^(?:https?|git|ssh)://|^(?:[\w.@-]+@)[\w.:-]+:")
# The git ext:: transport can execute arbitrary commands through `git clone`; it must be
# blocked at the door
_DANGEROUS_RE = re.compile(r"^\s*ext::", re.IGNORECASE)

SOURCE_LOCAL = "local"
SOURCE_GIT = "git"


def repo_dir(base: Settings, app_id: str) -> Path:
    """Root directory of this app's git checkout (without subdir)."""
    return base.app_dir(app_id) / WORKFLOW_REPO_DIRNAME


def looks_like_repo_url(url: str) -> bool:
    """Rough check: an http(s)/git/ssh URL, or the scp form user@host:path."""
    return bool(_REPO_RE.match((url or "").strip()))


def validate_repo_url(url: str) -> str:
    """Validate a git repository URL and return the cleaned URL; raise ValueError when
    invalid.

    This only blocks "obviously not a repository URL / obviously dangerous"; whether it can
    actually be cloned is up to git.
    """
    url = (url or "").strip()
    if not url:
        raise ValueError("Workflow repository URL cannot be empty")
    if _DANGEROUS_RE.match(url):
        raise ValueError("Unsupported repository protocol (ext:: can execute arbitrary "
                         "commands, rejected)")
    if url.startswith("-"):
        # A leading - would be taken by git as an option (--upload-pack=... and the like)
        raise ValueError("Repository URL cannot start with '-'")
    if not looks_like_repo_url(url) and not url.startswith("/"):
        raise ValueError(
            "Repository URL must be http(s)://, git://, ssh://, user@host:path or an "
            "absolute local path")
    return url


def source_kind(app: Optional[Dict[str, Any]]) -> str:
    """Where this app's workflow comes from: 'git' or 'local'."""
    if app and (app.get("workflow_repo") or "").strip():
        return SOURCE_GIT
    return SOURCE_LOCAL


def source_dir(base: Settings, app_id: str,
               app: Optional[Dict[str, Any]]) -> Optional[Path]:
    """Workflow directory for a git source; return None for a local source (meaning the
    derived result is kept)."""
    if source_kind(app) != SOURCE_GIT:
        return None
    d = repo_dir(base, app_id)
    sub = (app.get("workflow_subdir") or "").strip().strip("/")
    if sub:
        # subdir was already validated to contain no '..' before being stored; check again
        # here to rule out path traversal
        if sub.startswith("..") or "/../" in sub or sub == "..":
            return d
        d = d / sub
    return d


def app_settings(base: Settings, app_id: str, repos: Any = None) -> Settings:
    """Derive the config of the given app; point workflow_dirs at the checkout directory
    when a git source is configured.

    Any database failure (not initialized, missing table, default application) falls back to
    the result of `for_application()` -- source resolution is an enhancement and must not
    take down the whole request when it errors.
    """
    s = base.for_application(app_id)
    if not app_id or app_id == "default":
        return s
    app = _lookup(repos, app_id)
    if not app:
        return s
    d = source_dir(base, app_id, app)
    if d is None:
        return s
    # A new instance may have the database (with a pinned rev) but a fresh local disk. Restore
    # the checkout lazily on the first lookup instead of making the user sync by hand. Only a
    # missing checkout is restored, and at the recorded rev; an existing checkout is never
    # pulled here.
    try:
        if ((app.get("workflow_rev") or "").strip()
                and not (repo_dir(base, app_id) / ".git").exists()):
            from .workflow_sync import WorkflowSyncService

            WorkflowSyncService(repos, base).ensure_checkout(app_id)
    except Exception as exc:      # restore is best-effort; listing still reports not found
        _log.warning("Workflow checkout restore for app %s failed: %s", app_id, exc)
    s.workflow_dirs = [d]
    return s


def app_row(app_id: str, repos: Any = None) -> Optional[Dict[str, Any]]:
    """Fetch the application row; None when unavailable (database not initialized / app
    does not exist)."""
    return _lookup(repos, app_id)


def current_rev(app_id: str, repos: Any = None) -> str:
    """The workflow rev this app has currently synced; '' for a local source."""
    row = app_row(app_id, repos)
    if not row or source_kind(row) != SOURCE_GIT:
        return ""
    return (row.get("workflow_rev") or "").strip()


def _lookup(repos: Any, app_id: str) -> Optional[Dict[str, Any]]:
    try:
        if repos is None:
            from ..repositories import get_repositories

            repos = get_repositories()
        return repos.applications.get(app_id)
    except Exception:      # database unavailable / app missing -- treat as local source
        return None
