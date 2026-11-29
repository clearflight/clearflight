"""Application API clients: token exchange + client management.

Two routers:

- `/auth/client-token`  exchange client_id + client_secret for a short-lived Bearer
  token. Mounted under `/auth`, so the middleware skips the tenant check for it (there is
  no application context yet).
- `/applications/{app_id}/clients*`  client management, requires admin of the current
  application.

Difference from `applications.secret`: that is the "access bar", this is "identity".
Holding a client_secret equals being admin of that application, so the management
endpoints carry the same privilege level as component writes.
"""
from __future__ import annotations

from typing import List

from fastapi import APIRouter, Depends, Request

from ...core.security import Principal
from ...services.clients import ClientService
from ..deps import (check_app_admin, client_key, current_principal, rate_limit_login,
                    rate_limit_write, require_actor)
from ..schemas.applications import (ClientCreateIn, ClientOut, ClientTokenIn,
                                    ClientTokenOut)

auth_router = APIRouter(prefix="/auth", tags=["auth"])
router = APIRouter(prefix="/applications", tags=["applications"])


def _svc() -> ClientService:
    return ClientService()


def _rid(request: Request) -> str:
    return str(getattr(request.state, "request_id", "") or "")


@auth_router.post("/client-token", response_model=ClientTokenOut,
                  summary="Exchange client_id + client_secret for an access token "
                          "(client_credentials)")
def client_token(payload: ClientTokenIn, request: Request) -> ClientTokenOut:
    """Entry point for automation: exchange for a Bearer token valid for 1 hour.

    Rate limiting matches login (IP 60/min + IP+client_id 10/min) - the secret is a long
    random string, but brute force should still not get a channel.
    """
    key = client_key(request)
    rate_limit_login(key, payload.client_id)
    out = _svc().issue_token(payload.client_id, payload.client_secret,
                             ttl=payload.ttl or 3600)
    return ClientTokenOut(**out)


@router.get("/{app_id}/clients", response_model=List[ClientOut],
            summary="List API clients of this application (secrets excluded)")
def list_clients(app_id: str,
                 p: Principal = Depends(current_principal),
                 svc: ClientService = Depends(_svc)) -> List[ClientOut]:
    check_app_admin(p, app_id)
    return [ClientOut(**c) for c in svc.list(app_id)]


@router.post("/{app_id}/clients", response_model=ClientOut, status_code=201,
             summary="Create an API client (plaintext secret returned once)")
def create_client(app_id: str, payload: ClientCreateIn, request: Request,
                  p: Principal = Depends(current_principal),
                  svc: ClientService = Depends(_svc),
                  actor: str = Depends(require_actor)) -> ClientOut:
    check_app_admin(p, app_id)
    rate_limit_write(client_key(request))
    item = svc.create(app_id, name=payload.name, actor=actor,
                      request_id=_rid(request))
    return ClientOut(**item)


@router.post("/{app_id}/clients/{client_id}/rotate", response_model=ClientOut,
             summary="Rotate the secret (the old value stops working immediately)")
def rotate_client(app_id: str, client_id: str, request: Request,
                  p: Principal = Depends(current_principal),
                  svc: ClientService = Depends(_svc),
                  actor: str = Depends(require_actor)) -> ClientOut:
    check_app_admin(p, app_id)
    rate_limit_write(client_key(request))
    item = svc.rotate(app_id, client_id, actor=actor, request_id=_rid(request))
    return ClientOut(**item)


@router.delete("/{app_id}/clients/{client_id}",
               summary="Revoke the client (already issued tokens stop working too)")
def revoke_client(app_id: str, client_id: str, request: Request,
                  p: Principal = Depends(current_principal),
                  svc: ClientService = Depends(_svc),
                  actor: str = Depends(require_actor)) -> dict:
    check_app_admin(p, app_id)
    rate_limit_write(client_key(request))
    return svc.revoke(app_id, client_id, actor=actor, request_id=_rid(request))
