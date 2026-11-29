"""Application (application/tenant) routes: list / register / detail / members / access
secret / workflow source.

**This is where "roles belong to applications" is enforced.** Every application-related
route first answers one question: what role does the current user have in this
application? The answer comes from `application_members`, never from any global field.

The `/applications*` prefix is exempt from the middleware membership check (these paths
are inherently cross-application), so this file must guard them itself - one missing
check is one privilege escalation.
"""
from __future__ import annotations

from typing import List

from fastapi import APIRouter, Depends, Query, Request

from ...core.security import Principal
from ...repositories import get_repositories
from ...services.applications import ApplicationService
from ...services.errors import AppError, Forbidden, NotFound
from ...services.users import UserService
from ..deps import (check_app_admin, client_key, current_principal, rate_limit_write,
                    require_actor, require_system_admin)
from ..schemas.applications import (ApplicationCreateIn, ApplicationOut,
                                    ApplicationSecretIn, WorkflowRepoIn,
                                    WorkflowSyncOut, application_out)
from ..schemas.common import Ok
from ..schemas.users import MemberIn, MemberOut, MemberRoleIn

router = APIRouter(prefix="/applications", tags=["applications"])


def _svc() -> ApplicationService:
    return ApplicationService(repos=get_repositories())


def _users() -> UserService:
    return UserService(repos=get_repositories())


def _rid(request: Request) -> str:
    return str(getattr(request.state, "request_id", "") or "")


def _cur(request: Request) -> str:
    """Current application from the request context (header / query resolved value)."""
    return str(getattr(request.state, "application_id", "") or "")


def _require_member(p: Principal, app_id: str) -> None:
    """You can see an application only if you are a member; the operator channel passes.

    Returns 403 rather than 404: to a non-member "application does not exist" and
    "application exists but is not yours" should feel identical, otherwise this could be
    used to enumerate someone else's applications.
    """
    if p.skips_tenant or p.app_roles.get(app_id):
        return
    raise Forbidden("You are not a member of this application, access denied",
                    details={"application_id": app_id})


@router.get("", response_model=List[ApplicationOut], summary="List applications (mine only)")
def list_applications(p: Principal = Depends(current_principal),
                      svc: ApplicationService = Depends(_svc)) -> List[ApplicationOut]:
    if p.source == "client":
        # A machine credential is scoped to the application it was issued for. It carries
        # no `user_id`, and an empty one used to mean "operator channel -> return
        # everything": the token then read every application's id, name, creator and
        # workflow source (same leak class as BB-216-01).
        rows = [dict(r, role="admin") for r in svc.list() if r["id"] in p.app_roles]
    elif p.skips_tenant:
        rows = [dict(r, role="admin") for r in svc.list()]
    else:
        rows = svc.list(user_id=p.user_id)
    return [application_out(it) for it in rows]


@router.post("", response_model=ApplicationOut, status_code=201,
             summary="Register an application (creator becomes its administrator)")
def create_application(
    payload: ApplicationCreateIn,
    request: Request,
    svc: ApplicationService = Depends(_svc),
    actor: str = Depends(require_actor),
    p: Principal = Depends(current_principal),
) -> ApplicationOut:
    """Who may create applications: anyone who is admin of some application.

    There is no system-level administrator role, so this can only be derived from "you
    are admin somewhere". Afterwards you are admin of the new application - otherwise it
    would be born unmanageable.
    """
    rate_limit_write(client_key(request))
    if not p.can_create_app:
        raise Forbidden("You must be an administrator of some application before "
                        "creating a new one")
    try:
        item = svc.register(payload.id, payload.name, actor=actor,
                            secret=payload.secret or "",
                            workflow_repo=payload.workflow_repo or "",
                            workflow_branch=payload.workflow_branch or "",
                            workflow_subdir=payload.workflow_subdir or "",
                            scm_token=payload.scm_token or "",
                            scm_username=payload.scm_username or "",
                            owner_id=p.user_id)
    except AppError:
        raise
    return application_out(dict(item, role="admin"))


@router.delete("/{app_id}", response_model=Ok,
               summary="Delete an application (system admins only)")
def delete_application(app_id: str, request: Request,
                       force: bool = Query(False, description="Delete even with runs/releases"),
                       p: Principal = Depends(require_system_admin),
                       svc: ApplicationService = Depends(_svc)) -> Ok:
    """Delete a tenant, its members, clients, credentials, schedules and history.

    Accounts could be deleted from 2.3.0; applications could not, so a tenant created by
    mistake (a typo in the ID, a test fixture) stayed forever together with its secret,
    clients and workflow directory. The guard is the same idea as for accounts: refuse
    while the application still holds runs / releases / schedules / credentials / clients
    (409, with counts), and require `force=true` to accept losing that history.
    """
    rate_limit_write(client_key(request))
    svc.delete(app_id, actor=p.username, force=force, request_id=_rid(request))
    return Ok(message=f"Deleted application {app_id}")


@router.get("/{app_id}", response_model=ApplicationOut, summary="Application detail")
def get_application(app_id: str,
                    p: Principal = Depends(current_principal),
                    svc: ApplicationService = Depends(_svc)) -> ApplicationOut:
    _require_member(p, app_id)
    item = svc.get(app_id)
    if not item:
        raise NotFound(f"Application not found: {app_id}")
    return application_out(dict(item, role="admin" if p.skips_tenant else p.app_roles.get(app_id, "")))


# ------------------------------------------------------------------ members


@router.get("/{app_id}/members", response_model=List[MemberOut], summary="Application members")
def list_members(app_id: str,
                 p: Principal = Depends(current_principal),
                 users: UserService = Depends(_users)) -> List[MemberOut]:
    """Only an admin of the application may see the member list.

    The list itself is not sensitive, but it exposes "which accounts exist on this
    instance" - one more enumerable surface. Managing members already requires admin, so
    reading the list is tightened the same way: can manage = can see.
    """
    check_app_admin(p, app_id)
    return [MemberOut(**m) for m in users.members(app_id)]


@router.post("/{app_id}/members", response_model=MemberOut, status_code=201,
             summary="Add a member (must be an existing user)")
def add_member(app_id: str, payload: MemberIn, request: Request,
               p: Principal = Depends(current_principal),
               users: UserService = Depends(_users)) -> MemberOut:
    rate_limit_write(client_key(request))
    check_app_admin(p, app_id, _cur(request))
    out = users.add_member(app_id, payload.username, payload.role, actor=p.username)
    member = next((m for m in users.members(app_id) if m["user_id"] == out["id"]), None)
    if not member:
        raise NotFound("Membership not found after write, please refresh and retry")
    return MemberOut(**member)


@router.patch("/{app_id}/members/{user_id}", response_model=MemberOut,
              summary="Update a member's role")
def update_member(app_id: str, user_id: str, payload: MemberRoleIn, request: Request,
                  p: Principal = Depends(current_principal),
                  users: UserService = Depends(_users)) -> MemberOut:
    rate_limit_write(client_key(request))
    check_app_admin(p, app_id, _cur(request))
    users.update_member(app_id, user_id, payload.role, actor=p.username)
    member = next((m for m in users.members(app_id) if m["user_id"] == user_id), None)
    if not member:
        raise NotFound("Member not found")
    return MemberOut(**member)


@router.delete("/{app_id}/members/{user_id}", summary="Remove a member")
def remove_member(app_id: str, user_id: str, request: Request,
                  p: Principal = Depends(current_principal),
                  users: UserService = Depends(_users)) -> dict:
    rate_limit_write(client_key(request))
    check_app_admin(p, app_id, _cur(request))
    users.remove_member(app_id, user_id, actor=p.username, actor_id=p.user_id)
    return {"application_id": app_id, "user_id": user_id, "removed": True}


# ------------------------------------------------------------------ settings


@router.post("/{app_id}/secret", response_model=ApplicationOut,
             summary="Set / rotate / clear the application access secret")
def set_application_secret(
    app_id: str,
    payload: ApplicationSecretIn,
    request: Request,
    svc: ApplicationService = Depends(_svc),
    actor: str = Depends(require_actor),
    p: Principal = Depends(current_principal),
) -> ApplicationOut:
    """Changing the access secret changes this application's entry bar; admin only.

    Operator tokens are the exception (no need to enter the application when upgrading or
    troubleshooting).
    """
    rate_limit_write(client_key(request))
    # The secret is admission control: even zero-config anonymous may only change the
    # secret of the application in the current context, never reset someone else's lock
    # across tenants just because the DB is empty.
    if p.source == "anonymous" and _cur(request) != app_id:
        raise Forbidden("Only the current application's access secret can be managed "
                        "(or use an admin token)")
    check_app_admin(p, app_id, _cur(request))
    item = svc.set_secret(app_id, payload.secret)
    return application_out(dict(item, role="admin" if p.skips_tenant else p.app_roles.get(app_id, "")))


@router.post("/{app_id}/workflow-repo", response_model=ApplicationOut,
             summary="Configure the git source of workflows")
def set_workflow_repo(
    app_id: str,
    payload: WorkflowRepoIn,
    request: Request,
    svc: ApplicationService = Depends(_svc),
    actor: str = Depends(require_actor),
    p: Principal = Depends(current_principal),
) -> ApplicationOut:
    """Configuring a repository triggers **an immediate sync**; a failed sync still
    returns 200 with the error in workflow_sync_error (registration should not fail
    wholesale because the repository cannot be cloned)."""
    rate_limit_write(client_key(request))
    check_app_admin(p, app_id, _cur(request))
    item = svc.update_workflow_source(
        app_id, actor=actor, request_id=_rid(request),
        workflow_repo=payload.repo or "", workflow_branch=payload.branch or "",
        workflow_subdir=payload.subdir or "",
        scm_credential=payload.credential or "")
    return application_out(dict(item, role="admin" if p.skips_tenant else p.app_roles.get(app_id, "")))


@router.post("/{app_id}/workflow-sync", response_model=WorkflowSyncOut,
             summary="Sync the workflow repository (re-fetch and pin the rev)")
def sync_workflow_repo(
    app_id: str,
    request: Request,
    svc: ApplicationService = Depends(_svc),
    actor: str = Depends(require_actor),
    p: Principal = Depends(current_principal),
) -> WorkflowSyncOut:
    rate_limit_write(client_key(request))
    check_app_admin(p, app_id, _cur(request))
    item = svc.sync(app_id, actor=actor, request_id=_rid(request))
    return WorkflowSyncOut(application_id=app_id, ok=not item.get("workflow_sync_error"),
                           rev=item.get("workflow_rev") or "",
                           error=item.get("workflow_sync_error") or "")
