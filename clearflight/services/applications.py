"""Application (application/tenant) service: register, query, and derive isolated
directories per app."""
from __future__ import annotations

import re
from typing import Any, Dict, List, Optional
from urllib.parse import urlsplit

from ..core.config import Settings, get_settings
from ..core.logging import get_logger
from ..repositories import Repositories, get_repositories
from .errors import BadRequest, Conflict, NotFound

_log = get_logger("clearflight.services.applications")

# The application ID is user-supplied: 6-15 digits, globally unique
APP_ID_RE = re.compile(r"^\d{6,15}$")

# git ref names disallow these characters (a simplified check-ref-format); besides, a name
# starting with '-' would be taken by git as a command line option and must be blocked at the
# entry point
_BRANCH_BAD_CHARS = " \t\n~^:?*[\\"

#: Hosts that need a particular username for token auth: GitHub rejects a PAT under an
#: arbitrary account name, GitLab wants "oauth2". Anything else falls back to "git".
_TOKEN_USERNAMES = (("github", "x-access-token"), ("gitlab", "oauth2"))


def _token_username(repo: str) -> str:
    host = (urlsplit(repo).hostname or "").lower()
    for needle, user in _TOKEN_USERNAMES:
        if needle in host:
            return user
    return "git"


def _auto_credential_name(repo: str) -> str:
    """`scm-github-com`: derived from the host so the Credentials page says what the token
    is for, without asking the user to invent a name while filling in the register form."""
    host = (urlsplit(repo).hostname or "").lower()
    slug = re.sub(r"[^a-z0-9]+", "-", host).strip("-")[:52]
    return f"scm-{slug}" if slug else "scm-token"


def _normalize_source(repos, app_id: str, repo: str, branch: str, subdir: str,
                      credential: str) -> tuple[str, str, str, str]:
    """Validate and normalize the workflow source config; raise BadRequest when invalid."""
    from .workflow_source import validate_repo_url

    repo = (repo or "").strip()
    branch = (branch or "").strip() or "main"
    subdir = (subdir or "").strip().strip("/")
    credential = (credential or "").strip()

    if repo:
        try:
            repo = validate_repo_url(repo)
        except ValueError as exc:
            raise BadRequest(str(exc)) from exc
        if any(c in branch for c in _BRANCH_BAD_CHARS) or branch.startswith("-"):
            raise BadRequest(f"Invalid branch name: {branch}")
        if subdir:
            if subdir.startswith("/") or ".." in subdir.split("/"):
                raise BadRequest(f"Invalid subdirectory: {subdir}")
        if credential:
            from .credentials import CredentialService

            try:
                CredentialService(repos, application_id=app_id).verify([credential])
            except Exception as exc:
                raise BadRequest(f"Credential unavailable: {exc}") from exc
    else:
        # Clearing the source: reset the other fields too, so we never keep a half state of
        # "no repository but a branch"
        branch, subdir, credential = "main", "", ""
    return repo, branch, subdir, credential


class ApplicationService:
    def __init__(self, repos: Optional[Repositories] = None,
                 settings: Optional[Settings] = None):
        self.repos = repos or get_repositories()
        self.settings = settings or get_settings()

    def register(self, app_id: str, name: str, actor: str = "",
                 secret: str = "", workflow_repo: str = "",
                 workflow_branch: str = "", workflow_subdir: str = "",
                 owner_id: str = "",
                 scm_token: str = "", scm_username: str = "") -> Dict[str, Any]:
        app_id = (app_id or "").strip()
        name = (name or "").strip()
        if not APP_ID_RE.match(app_id):
            raise BadRequest("Application ID must be 6-15 digits")
        if not name:
            raise BadRequest("Application name cannot be empty")
        if self.repos.applications.get(app_id):
            raise Conflict(f"Application ID already exists: {app_id}")
        if self.repos.applications.get_by_name(name):
            raise Conflict(f"Application name already exists: {name}")

        token = (scm_token or "").strip()
        if len(token) > 1024:
            raise BadRequest("SCM token is too long (max 1024 characters)")
        if token and not (workflow_repo or "").strip():
            raise BadRequest("An SCM token needs a repository URL")

        repo, branch, subdir, cred = _normalize_source(
            self.repos, app_id, workflow_repo, workflow_branch, workflow_subdir, "")

        # Initialize the app directories (workflows / components)
        base = self.settings.app_dir(app_id)
        (base / "workflows").mkdir(parents=True, exist_ok=True)
        (base / "components").mkdir(parents=True, exist_ok=True)

        self.repos.applications.create(
            app_id, name, secret=secret, created_by=actor or "",
            workflow_repo=repo, workflow_branch=branch,
            workflow_subdir=subdir, scm_credential=cred)
        # The creator automatically becomes the app's admin: there is no "system
        # administrator" role outside an application, so without this nobody could manage
        # its members.
        if owner_id:
            self.repos.members.add(app_id, owner_id, "admin", created_by=actor or "system")
        # A new app needs the two built-in roles admin / developer: the migration only
        # backfilled existing applications, and this creation path does not go through it
        try:
            self.repos.roles.ensure_builtin(app_id)
        except Exception as exc:      # migration not ready: do not block app creation
            _log.warning("Failed to seed built-in roles for new application %s: %s",
                         app_id, exc)

        # With a token given, the credential is created *here* and bound to the app: the
        # register form is the only place a private repo is configured before the app exists,
        # and sending people to the Credentials page mid-registration is how you end up with
        # a registered app whose first sync fails. A failure must not block registration --
        # the app is usable and the token can be re-entered from Workflow source.
        if token:
            cred_name = _auto_credential_name(repo)
            try:
                from .credentials import CredentialService

                svc = CredentialService(self.repos, self.settings, application_id=app_id)
                svc.ensure_seeded()
                svc.create(
                    name=cred_name, type_name="scm",
                    inputs={"username": (scm_username or "").strip()
                            or _token_username(repo),
                            "password": token},
                    description="SCM token given when the application was registered",
                    actor=actor or "system")
                self.repos.applications.update_workflow_source(
                    app_id, repo=repo, branch=branch, subdir=subdir, credential=cred_name)
                cred = cred_name
            except Exception as exc:      # credential encryption off / type missing
                _log.warning("Failed to store the registration SCM token for %s: %s",
                             app_id, exc)

        # With a repository configured, sync once immediately: finishing registration with
        # an empty list makes people think it is broken
        if repo:
            self.sync(app_id, actor=actor)

        # Issue a machine credential along with the app: the first thing CI does is call the
        # Open API with it, and making admins generate one in some corner afterwards adds one
        # more reason to "forget". The plaintext secret only appears in this response; a
        # failure here must not block app creation.
        client: Dict[str, Any] = {}
        try:
            from .clients import ClientService
            client = ClientService(self.repos, self.settings).create(
                app_id, name="default", actor=actor or "system")
        except Exception as exc:      # migration not ready etc.: the app itself still works
            _log.warning("Failed to create the default client for new application %s: %s",
                         app_id, exc)
        return {**self.get(app_id), "client": client or None}

    def update_workflow_source(self, app_id: str, *, actor: str = "", request_id: str = "",
                               workflow_repo: str = "", workflow_branch: str = "",
                               workflow_subdir: str = "",
                               scm_credential: str = "") -> Dict[str, Any]:
        """Configure / change / clear (pass an empty repo) the git source of the workflow."""
        self.get(app_id)     # NotFound when absent
        repo, branch, subdir, cred = _normalize_source(
            self.repos, app_id, workflow_repo, workflow_branch, workflow_subdir,
            scm_credential)
        before = (self.repos.applications.get(app_id) or {}).get("workflow_repo") or ""
        self.repos.applications.update_workflow_source(
            app_id, repo=repo, branch=branch, subdir=subdir, credential=cred)
        self.repos.audit.record(
            action="workflow.source.update", actor=actor, request_id=request_id,
            target_type="application", target_id=app_id, application_id=app_id,
            details={"repo": repo, "branch": branch, "subdir": subdir,
                     "credential": cred, "changed_from": bool(before) != bool(repo)})
        if repo:
            self.sync(app_id, actor=actor, request_id=request_id)
        return self.get(app_id)

    def sync(self, app_id: str, actor: str = "", request_id: str = "") -> Dict[str, Any]:
        """Manual sync: re-fetch the repository with the current config and pin the rev."""
        from .workflow_sync import WorkflowSyncService

        # Syncing changes the visible workflow set, so the component/workflow directory
        # caches must be invalidated
        result = WorkflowSyncService(self.repos, self.settings).sync(
            app_id, actor=actor, request_id=request_id)
        # App row + sync result: the caller can both refresh the UI and judge success directly
        return dict(self.get(app_id), ok=result["ok"], error=result["error"])

    def get(self, app_id: str) -> Dict[str, Any]:
        item = self.repos.applications.get(app_id)
        if not item:
            raise NotFound(f"Application not found: {app_id}")
        return item

    def list(self, limit: int = 200, user_id: str = "") -> List[Dict[str, Any]]:
        """Application list. With a user_id, return only **the applications he belongs to**,
        each with its role.

        An empty `user_id` means the operations channel (token / zero-config anonymous):
        return everything.
        """
        items = self.repos.applications.list(limit=limit)
        if not user_id:
            return items
        roles = {a["application_id"]: a["role"]
                 for a in self.repos.members.list_for_user(user_id)}
        out = []
        for a in items:
            role = roles.get(a["id"])
            if not role:
                continue
            out.append(dict(a, role=role))
        return out

    def role_of(self, app_id: str, user_id: str) -> str:
        return self.repos.members.role_of(app_id, user_id)

    # ---------------------------------------------------------------- delete

    #: The built-in application every installation starts with. Deleting it would leave the
    #: default chat/unknown-tenant path pointing at nothing, so it is never removable.
    BUILTIN_APP = "default"

    def usage(self, app_id: str) -> Dict[str, int]:
        self.get(app_id)
        return self.repos.applications.usage(app_id)

    def delete(self, app_id: str, actor: str = "", force: bool = False,
               request_id: str = "") -> Dict[str, Any]:
        """Delete an application (tenant) and everything scoped to it.

        Accounts got a delete in 2.3.0; applications did not, so a tenant created by mistake
        stayed in the list forever, together with its secret, clients, members and workflow
        directory. This is the missing half.

        Guards, in order:

        * `default` is never deletable -- it is the built-in tenant.
        * An application that still holds runs / releases / schedules / credentials is
          refused with 409, naming the counts: deleting it destroys history that people may
          still be reading. `force=true` is the explicit "yes, I know".
        """
        app = self.get(app_id)
        if app_id == self.BUILTIN_APP:
            raise Conflict("The built-in application cannot be deleted")
        usage = self.repos.applications.usage(app_id)
        # Only *history* blocks: runs, releases, schedules, stored credentials. Clients and
        # memberships are configuration -- every application is born with one client and its
        # creator as admin, so treating them as "still in use" would make a freshly created
        # tenant impossible to delete without `force`, which teaches people to always pass it.
        busy = {k: v for k, v in usage.items()
                if v and k in ("runs", "releases", "schedules", "credentials")}
        if busy and not force:
            parts = ", ".join(f"{v} {k.replace('_', ' ')}" for k, v in sorted(busy.items()))
            raise Conflict(
                f"Application {app['name']} still holds {parts}; deleting it would destroy "
                f"that data (pass force=true to delete anyway)",
                details={"usage": usage})
        # Remember the run ids: their directories hold logs and artifacts, which the SQL
        # rows cannot remove.
        run_ids = [r["id"] for r in
                   self.repos.runs.page(limit=10000, application_id=app_id)["items"]]
        removed = self.repos.applications.purge(app_id)
        self._remove_directories(app_id, run_ids)
        # Per-application UID accounts are local to each host and their UID is never reused;
        # removing the account here only keeps /etc/passwd tidy (best effort, root only).
        try:
            from ..core.runuser import remove_app_user

            remove_app_user(app_id, app.get("runner_uid"), self.settings)
        except Exception as exc:  # noqa: BLE001 - cleanup must not fail the delete
            _log.warning("Could not remove execution account for application %s: %s",
                         app_id, exc)
        self.repos.audit.record(
            action="application.delete", actor=actor, request_id=request_id,
            target_type="application", target_id=app_id, application_id=app_id,
            details={"name": app["name"], "forced": bool(force), "usage": usage,
                     "removed": removed})
        _log.warning("Application %s (%s) deleted by %s (forced=%s): %s",
                     app_id, app["name"], actor or "unknown", bool(force), removed)
        return {"id": app_id, "name": app["name"], "removed": removed, "forced": bool(force)}

    def _remove_directories(self, app_id: str, run_ids: List[str]) -> None:
        """Best effort: the database rows are the source of truth, leftover files are not an
        error (a read-only volume, a locked file), only a warning."""
        import shutil

        try:
            base = self.settings.app_dir(app_id)
            if base.exists():
                shutil.rmtree(base, ignore_errors=True)
        except Exception as exc:
            _log.warning("Could not remove the directory of application %s: %s", app_id, exc)
        for run_id in run_ids or []:
            try:
                run_dir = self.settings.run_dir(run_id)
                if run_dir.exists():
                    shutil.rmtree(run_dir, ignore_errors=True)
            except Exception as exc:
                _log.warning("Could not remove the run directory %s: %s", run_id, exc)

    def set_secret(self, app_id: str, secret: str) -> Dict[str, Any]:
        """Set / rotate / clear (empty string) the application access key."""
        secret = (secret or "").strip()
        if len(secret) > 128:
            raise BadRequest("The application access key is at most 128 characters")
        self.get(app_id)  # NotFound when absent
        self.repos.applications.update_secret(app_id, secret)
        return self.get(app_id)
