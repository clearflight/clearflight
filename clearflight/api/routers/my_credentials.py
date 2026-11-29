"""`/me/credentials`: the signed-in person's own tokens.

Why this is not under `/credentials`: application credentials are the team's shared service
accounts, managed by the application administrator. A Jira or Jenkins token is issued to a
person, expires with that person's access, and must not be visible to the other members of
any application -- which is exactly what putting it behind `X-Application-ID` would mean.
The scope is therefore the session's user id, and there is no `application_id` parameter to
get wrong.

Three properties this router keeps:

* **No reveal.** No response contains a stored value; secret fields are `$encrypted$`.
* **No impersonation.** An operator token / application client cannot own personal
  credentials, and there is no `?user=` parameter. Offboarding is the one administrative
  action (`DELETE /credentials/users/{username}/{name}` in the credentials router): delete,
  never read.
* **No fallback.** A run that declares a personal credential and finds none fails preflight;
  it does not quietly use the application's service account.
"""
from __future__ import annotations

from typing import Any, Dict, List

from fastapi import APIRouter, Depends, Query, Request, Response

from ...core.metrics import incr
from ...core.security import Principal
from ...repositories import get_repositories
from ...services.credentials import CredentialService
from ...services.errors import AppError, BadRequest
from ..deps import client_key, current_principal, rate_limit_write
from ..schemas.credentials import (
    CredentialOut,
    MyCredentialCreateIn,
    MyCredentialUpdateIn,
    UserCredentialStatusOut,
)

router = APIRouter(prefix="/me/credentials", tags=["credentials"])


def _svc() -> CredentialService:
    svc = CredentialService(repos=get_repositories())
    svc.ensure_seeded()
    return svc


def _rid(request: Request) -> str:
    return getattr(request.state, "request_id", "")


def _require_person(p: Principal) -> str:
    if not p.user_id:
        raise BadRequest(
            "Personal credentials belong to a signed-in account; this caller has no user "
            "identity (an operator token or anonymous access cannot own them)")
    return p.user_id


@router.get("", response_model=List[CredentialOut],
            summary="My credentials (secret fields are $encrypted$ placeholders)")
def list_mine(p: Principal = Depends(current_principal),
              svc: CredentialService = Depends(_svc)) -> List[CredentialOut]:
    return [CredentialOut(**c) for c in svc.list_for_user(_require_person(p))]


@router.get("/status", response_model=List[UserCredentialStatusOut],
            summary="Do I have these credentials? (pre-run check)")
def status(names: str = Query("", description="Comma-separated credential names"),
           p: Principal = Depends(current_principal),
           svc: CredentialService = Depends(_svc)) -> List[UserCredentialStatusOut]:
    wanted = [n.strip() for n in (names or "").split(",") if n.strip()]
    return [UserCredentialStatusOut(**row)
            for row in svc.status_for_user(_require_person(p), wanted)]


@router.post("", response_model=CredentialOut, status_code=201,
             responses={200: {"description": "Updated the credential of this type that "
                                             "already existed"}},
             summary="Add or replace one of my credentials")
def create_mine(payload: MyCredentialCreateIn, request: Request, response: Response,
                p: Principal = Depends(current_principal),
                svc: CredentialService = Depends(_svc)) -> CredentialOut:
    """The credential is named after its type, so this is an upsert: a second POST for the
    same type replaces the token instead of answering 409. Everyone's rows then share the same
    name, which is what lets a workflow declare `user_credentials: [api]` and work for every
    member of the team."""
    rate_limit_write(client_key(request))
    try:
        item, created = svc.upsert_for_user(
            _require_person(p), type_name=payload.type, inputs=payload.inputs,
            description=payload.description, expires_at=payload.expires_at,
            actor=p.username, request_id=_rid(request))
    except AppError:
        raise
    except Exception as exc:
        incr("api_user_credentials_create_failed")
        raise BadRequest(f"Failed to create credential: {exc}") from exc
    response.status_code = 201 if created else 200
    incr("api_user_credentials_created" if created else "api_user_credentials_replaced")
    return CredentialOut(**item)


@router.post("/{name}", response_model=CredentialOut,
             summary="Update one of my credentials (partial)")
def update_mine(name: str, payload: MyCredentialUpdateIn, request: Request,
                p: Principal = Depends(current_principal),
                svc: CredentialService = Depends(_svc)) -> CredentialOut:
    rate_limit_write(client_key(request))
    item = svc.update_for_user(
        _require_person(p), name, inputs=payload.inputs, description=payload.description,
        expires_at=payload.expires_at, actor=p.username, request_id=_rid(request))
    return CredentialOut(**item)


@router.delete("/{name}", summary="Delete one of my credentials")
def delete_mine(name: str, request: Request,
                p: Principal = Depends(current_principal),
                svc: CredentialService = Depends(_svc)) -> Dict[str, Any]:
    rate_limit_write(client_key(request))
    return svc.delete_for_user(_require_person(p), name, actor=p.username,
                               request_id=_rid(request))
