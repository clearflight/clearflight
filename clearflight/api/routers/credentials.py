"""Credential routes: CRUD for types (schema + injectors) and instances.

Conventions (consistent with the rest of the codebase):
- No PUT/PATCH; partial updates go through `POST /{name}` - avoids accidents like "the
  frontend sent a stray PUT and overwrote the whole object" and keeps idempotent
  semantics aligned with the service's update.
- Static paths (/stats /status) must be declared before `/{name}`, otherwise they are
  matched as names.
- **No response ever contains plaintext**: plaintext exists only inside the service layer;
  everything returned here is a redacted dict.

Note: the HTTP layer deliberately offers no "reveal plaintext" endpoint. `reveal` lives in
`services/credentials.py` for troubleshooting and audits itself, but no route reaches it:
exposing one more path that "takes every secret with a single token" is not worth the
convenience.

**Write permissions (Phase-3 review issue 6)**:

- Credential instances: application admin (same rule as components / schedules / clients).
  Credentials are the most sensitive thing in an application; if ordinary members could
  change them, anyone could swap out the release secret.
- Credential **types**: system administrators. The type table is **global** (no
  application_id), so any member changing its `injectors` or `secret` flags would affect
  runs of every tenant using that type - that is not an in-application matter. Reads stay
  at member level: a type is only a schema + injection template containing no secrets,
  and the run detail page needs it to render field descriptions.
"""
from __future__ import annotations

from typing import Any, Dict, List

from fastapi import APIRouter, Depends, Query, Request

from ...core.logging import get_logger
from ...core.metrics import incr
from ...core.security import Principal
from ...repositories import get_repositories
from ...services.credentials import CredentialService
from ...services.errors import AppError, BadRequest, NotFound
from ..deps import (check_app_admin, client_key, current_principal, get_application_id,
                    rate_limit_write, require_actor, require_system_admin)
from ..schemas.common import Page
from ..schemas.credentials import (
    CredentialCreateIn,
    CredentialCryptoOut,
    CredentialOut,
    CredentialStatsOut,
    CredentialTypeCreateIn,
    CredentialTypeOut,
    CredentialTypeUpdateIn,
    CredentialUpdateIn,
)

router = APIRouter(prefix="/credentials", tags=["credentials"])
types_router = APIRouter(prefix="/credential-types", tags=["credentials"])
_log = get_logger("clearflight.api.credentials")


def _svc(application_id: str = Depends(get_application_id)) -> CredentialService:
    svc = CredentialService(repos=get_repositories(), application_id=application_id)
    svc.ensure_seeded()
    return svc


def _current_app(request: Request) -> str:
    return str(getattr(request.state, "application_id", "") or "default")


def _rid(request: Request) -> str:
    return getattr(request.state, "request_id", "")


# ---------------------------------------------------------------- types


@types_router.get("", response_model=List[CredentialTypeOut],
                  summary="Credential types (with each type's field schema)")
def list_types(
    kind: str = Query("", description="ssh/vault/cloud/scm/api/custom"),
    svc: CredentialService = Depends(_svc),
) -> List[CredentialTypeOut]:
    return [CredentialTypeOut(**t) for t in svc.list_types(kind=kind)]


@types_router.get("/{name}", response_model=CredentialTypeOut,
                  summary="Credential type detail")
def get_type(name: str, svc: CredentialService = Depends(_svc)) -> CredentialTypeOut:
    return CredentialTypeOut(**svc.get_type(name))


@types_router.post("", response_model=CredentialTypeOut, status_code=201,
                   summary="Create a custom credential type (system administrators)")
def create_type(
    payload: CredentialTypeCreateIn,
    request: Request,
    svc: CredentialService = Depends(_svc),
    actor: str = Depends(require_actor),
    _: Principal = Depends(require_system_admin),
) -> CredentialTypeOut:
    rate_limit_write(client_key(request))
    try:
        item = svc.create_type(
            name=payload.name, kind=payload.kind, display=payload.display,
            description=payload.description, inputs=payload.inputs,
            injectors=payload.injectors, actor=actor, request_id=_rid(request))
    except AppError:
        raise
    except Exception as exc:
        incr("api_credential_type_create_failed")
        raise BadRequest(f"Failed to create credential type: {exc}") from exc
    incr("api_credential_types_created")
    return CredentialTypeOut(**item)


@types_router.post("/{name}", response_model=CredentialTypeOut,
                   summary="Update a credential type (system administrators)")
def update_type(
    name: str,
    payload: CredentialTypeUpdateIn,
    request: Request,
    svc: CredentialService = Depends(_svc),
    actor: str = Depends(require_actor),
    _: Principal = Depends(require_system_admin),
) -> CredentialTypeOut:
    rate_limit_write(client_key(request))
    item = svc.update_type(
        name, display=payload.display, description=payload.description,
        inputs=payload.inputs, injectors=payload.injectors,
        actor=actor, request_id=_rid(request))
    return CredentialTypeOut(**item)


@types_router.delete("/{name}",
                     summary="Delete a credential type (system admins; must be unused)")
def delete_type(
    name: str,
    request: Request,
    svc: CredentialService = Depends(_svc),
    actor: str = Depends(require_actor),
    _: Principal = Depends(require_system_admin),
) -> Dict[str, Any]:
    rate_limit_write(client_key(request))
    return svc.delete_type(name, actor=actor, request_id=_rid(request))


# ---------------------------------------------------------------- credentials


@router.get("/status", response_model=CredentialCryptoOut,
            summary="Encryption capability self-check")
def status(svc: CredentialService = Depends(_svc)) -> CredentialCryptoOut:
    return CredentialCryptoOut(**svc.status())


@router.get("/stats", response_model=CredentialStatsOut, summary="Credential statistics")
def stats(svc: CredentialService = Depends(_svc)) -> CredentialStatsOut:
    return CredentialStatsOut(**svc.stats())


@router.get("", response_model=Page[CredentialOut],
            summary="List credentials (cursor pagination)")
def list_credentials(
    limit: int = Query(20, ge=1, le=100),
    cursor: str = Query("", description="next_cursor returned by the previous page"),
    type: str = Query("", description="Filter by type name"),
    q: str = Query("", description="Fuzzy search on name / description"),
    svc: CredentialService = Depends(_svc),
) -> Page[CredentialOut]:
    data = svc.list(limit=limit, cursor=cursor, type_name=type, q=q)
    return Page[CredentialOut](
        items=[CredentialOut(**c) for c in data["items"]],
        next_cursor=data["next_cursor"],
        has_more=data["has_more"],
    )


@router.post("", response_model=CredentialOut, status_code=201,
             summary="Create a credential (application administrators)")
def create_credential(
    payload: CredentialCreateIn,
    request: Request,
    svc: CredentialService = Depends(_svc),
    actor: str = Depends(require_actor),
    p: Principal = Depends(current_principal),
) -> CredentialOut:
    rate_limit_write(client_key(request))
    check_app_admin(p, _current_app(request))
    try:
        item = svc.create(name=payload.name, type_name=payload.type,
                          inputs=payload.inputs, description=payload.description,
                          actor=actor, request_id=_rid(request))
    except AppError:
        raise
    except Exception as exc:
        incr("api_credentials_create_failed")
        raise BadRequest(f"Failed to create credential: {exc}") from exc
    incr("api_credentials_created")
    return CredentialOut(**item)


@router.get("/{name}", response_model=CredentialOut,
            summary="Credential detail (secret fields are $encrypted$ placeholders)")
def get_credential(name: str, svc: CredentialService = Depends(_svc)) -> CredentialOut:
    item = svc.get(name)
    if not item:
        raise NotFound(f"Credential not found: {name}")
    return CredentialOut(**item)


@router.post("/{name}", response_model=CredentialOut,
             summary="Update a credential (partial, application administrators)")
def update_credential(
    name: str,
    payload: CredentialUpdateIn,
    request: Request,
    svc: CredentialService = Depends(_svc),
    actor: str = Depends(require_actor),
    p: Principal = Depends(current_principal),
) -> CredentialOut:
    rate_limit_write(client_key(request))
    check_app_admin(p, _current_app(request))
    item = svc.update(name, inputs=payload.inputs, description=payload.description,
                      rename=payload.name, actor=actor, request_id=_rid(request))
    return CredentialOut(**item)


@router.delete("/users/{username}/{name}",
               summary="Delete a user's personal credential (system administrators)")
def delete_user_credential(
    username: str,
    name: str,
    request: Request,
    svc: CredentialService = Depends(_svc),
    actor: str = Depends(require_actor),
    _: Principal = Depends(require_system_admin),
) -> Dict[str, Any]:
    """Offboarding / leak response. Deliberately delete-only: there is no endpoint anywhere
    that returns a personal credential's value, and an administrator does not get one."""
    rate_limit_write(client_key(request))
    return svc.delete_for_person(username, name, actor=actor, request_id=_rid(request))


@router.delete("/{name}", summary="Delete a credential (application administrators)")
def delete_credential(
    name: str,
    request: Request,
    svc: CredentialService = Depends(_svc),
    actor: str = Depends(require_actor),
    p: Principal = Depends(current_principal),
) -> Dict[str, Any]:
    rate_limit_write(client_key(request))
    check_app_admin(p, _current_app(request))
    return svc.delete(name, actor=actor, request_id=_rid(request))
