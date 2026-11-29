"""Control routes: platform release controls (system-level resources).

Permissions in two layers:

- **Read**: any logged-in user can see the current controls - users are entitled to know
  "why my release was blocked", and hiding it only makes people think the system is broken
- **Write**: system administrators only. Application admins are excluded: administering
  one application does not mean legislating for every team
"""
from __future__ import annotations

import re
from typing import Any, Dict

from fastapi import APIRouter, Depends, Query, Request, Response

from ...core.config import get_settings
from ...core.logging import get_logger
from ...repositories import get_repositories
from ...services.control import ControlService
from ..deps import (client_key, current_principal, rate_limit_write,
                    require_system_admin)
from ..schemas.control import (ControlImportIn, ControlImportOut, ControlPatchIn,
                               ControlPreviewIn, ControlTemplateIn)

router = APIRouter(prefix="/control", tags=["control"])
_log = get_logger("clearflight.api.control")


def _svc() -> ControlService:
    return ControlService(settings=get_settings(), repos=get_repositories())


def _rid(request: Request) -> str:
    return str(getattr(request.state, "request_id", "") or "")


def _filename(name: str) -> str:
    """An ASCII file name: the policy name is free text (often Chinese), and a
    Content-Disposition value with raw non-ASCII is mangled by enough browsers to not bother."""
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", (name or "").strip()).strip("-._")
    return f"{slug or 'release-policy'}.yml"


@router.get("/template", summary="Current control template (null when not configured)")
def get_template(_=Depends(current_principal),
                 svc: ControlService = Depends(_svc)) -> Dict[str, Any]:
    return {"template": svc.public_template(refresh=True)}


@router.get("/template/yaml", summary="Export the release policy as YAML")
def export_yaml(_=Depends(current_principal), svc: ControlService = Depends(_svc)) -> Response:
    """Readable by every logged-in user, like the policy itself: users are entitled to know
    why their release was blocked, and a copy they can read is part of that."""
    row = svc.require()
    return Response(
        content=svc.export_yaml(), media_type="text/yaml; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{_filename(row.get("name"))}"'})


@router.put("/template",
            summary="Create or fully replace the control template (system admins only)")
def put_template(
    payload: ControlTemplateIn,
    request: Request,
    p=Depends(require_system_admin),
    svc: ControlService = Depends(_svc),
) -> Dict[str, Any]:
    rate_limit_write(client_key(request))
    item = svc.save(
        name=payload.name,
        description=payload.description,
        rules=payload.rules,
        enabled=payload.enabled,
        enforcement=payload.enforcement,
        actor=p.username,
        expected_version=payload.expected_version,
    )
    _log.info("Control template saved: %s v%s (%s rules, enforcement %s)",
              item.get("name"), item.get("version"),
              len(item.get("rules") or []), item.get("enforcement"))
    return {"template": item}


@router.post("/template/import", response_model=ControlImportOut,
             summary="Create or replace the release policy from YAML (system admins only)")
def import_yaml(
    payload: ControlImportIn,
    request: Request,
    p=Depends(require_system_admin),
    svc: ControlService = Depends(_svc),
) -> ControlImportOut:
    """The text is a transport, not a second definition: it is parsed, linted and written
    through `save`, so it gets the editor's version bump, optimistic lock and audit entry."""
    rate_limit_write(client_key(request))
    out = svc.import_yaml(
        payload.yaml, expected_version=payload.expected_version, actor=p.username,
        request_id=_rid(request), client_ip=client_key(request))
    _log.info("Control template imported from YAML: %s v%s (created=%s, %s rules)",
              out["template"].get("name"), out["template"].get("version"), out["created"],
              len(out["template"].get("rules") or []))
    return ControlImportOut(**out)


@router.patch("/template",
              summary="Enable / disable or change enforcement (system admins only)")
def patch_template(
    payload: ControlPatchIn,
    request: Request,
    p=Depends(require_system_admin),
    svc: ControlService = Depends(_svc),
) -> Dict[str, Any]:
    rate_limit_write(client_key(request))
    item = svc.patch(enabled=payload.enabled, enforcement=payload.enforcement,
                     actor=p.username)
    return {"template": item}


@router.delete("/template", summary="Delete the control template (system admins only)")
def delete_template(
    request: Request,
    p=Depends(require_system_admin),
    svc: ControlService = Depends(_svc),
) -> Dict[str, Any]:
    rate_limit_write(client_key(request))
    svc.remove(actor=p.username)
    return {"ok": True}


@router.get("/status",
            summary="Impact: workflow compliance across all applications (system admins only)")
def status(
    refresh: bool = Query(False, description="Ignore the 10-second cache and rescan"),
    _=Depends(require_system_admin),
    svc: ControlService = Depends(_svc),
) -> Dict[str, Any]:
    if refresh:
        svc.template(refresh=True)
    return svc.status()


@router.post("/preview",
             summary="Preview the impact of unsaved rules (system admins only)")
def preview(
    payload: ControlPreviewIn,
    _=Depends(require_system_admin),
    svc: ControlService = Depends(_svc),
) -> Dict[str, Any]:
    return svc.preview(payload.rules)
