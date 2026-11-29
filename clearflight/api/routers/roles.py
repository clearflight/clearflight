"""Application role routes: create/delete custom roles and assign roles to members.

Roles belong to the **application** (like membership), not to global resources - so every
endpoint here hangs off `/applications/{app_id}` and permissions are judged by that
application's admin.

Writes are admin-only; reads are open to all members (the component page and run detail
must show "this gate needs QA", which cannot be rendered without knowing the roles).
"""
from __future__ import annotations

from typing import Any, Dict, List

from fastapi import APIRouter, Depends, Request

from ...core.security import Principal
from ...services.roles import RoleService
from ..deps import (check_app_admin, check_app_member, client_key, current_principal,
                    get_application_id, rate_limit_write, require_actor)
from ...repositories import get_repositories
from ..schemas.roles import MemberRolesIn, RoleCreateIn, RoleOut, MemberRolesOut

router = APIRouter(prefix="/applications", tags=["roles"])


def _svc(app_id: str) -> RoleService:
    return RoleService(get_repositories(), app_id)


@router.get("/{app_id}/roles", response_model=List[RoleOut],
            summary="List application roles")
def list_roles(
    app_id: str,
    p: Principal = Depends(current_principal),
    svc: RoleService = Depends(_svc),
) -> List[RoleOut]:
    check_app_member(p, app_id)
    return [RoleOut(**r) for r in svc.list()]


@router.post("/{app_id}/roles", response_model=RoleOut, status_code=201,
             summary="Create a custom role (application admin)")
def create_role(
    app_id: str,
    payload: RoleCreateIn,
    request: Request,
    p: Principal = Depends(current_principal),
    svc: RoleService = Depends(_svc),
    actor: str = Depends(require_actor),
) -> RoleOut:
    check_app_admin(p, app_id)
    rate_limit_write(client_key(request))
    row = svc.create(payload.name, payload.display, payload.description, actor=actor)
    row.setdefault("holders", 0)
    return RoleOut(**row)


@router.delete("/{app_id}/roles/{name}",
               summary="Delete a custom role (application admin)")
def delete_role(
    app_id: str,
    name: str,
    request: Request,
    p: Principal = Depends(current_principal),
    svc: RoleService = Depends(_svc),
    actor: str = Depends(require_actor),
) -> Dict[str, Any]:
    check_app_admin(p, app_id)
    rate_limit_write(client_key(request))
    svc.delete(name, actor=actor)
    return {"ok": True, "name": name}


@router.put("/{app_id}/members/{user_id}/roles", response_model=MemberRolesOut,
            summary="Set a member's role set (application admin)")
def set_member_roles(
    app_id: str,
    user_id: str,
    payload: MemberRolesIn,
    request: Request,
    p: Principal = Depends(current_principal),
    svc: RoleService = Depends(_svc),
    actor: str = Depends(require_actor),
) -> MemberRolesOut:
    """Full replacement, not incremental.

    If `roles` contains `admin` the member is an administrator, otherwise a developer -
    the primary role is derived from it, so the UI never has competing "admin toggle" and
    "developer toggle" switches.
    """
    check_app_admin(p, app_id)
    rate_limit_write(client_key(request))
    return MemberRolesOut(**svc.set_member_roles(user_id, payload.roles, actor=actor))


# `get_application_id` is only used to derive services per request application; the path
# here already carries app_id, and the import is kept as a single entry point for adding
# a "current application" check later.
_ = get_application_id
