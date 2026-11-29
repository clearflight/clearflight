"""Component template routes.

A template is the application's own field schema for its components; it describes metadata
and never changes what a release runs. Writes follow the same rule as writes to a component
-- only an administrator of the current application -- because the schema decides what every
component in that application looks like.

`POST /{id}/check` is the dry run the editor calls before saving: it reports which components
would lose a value, without writing anything.
"""
from __future__ import annotations

from typing import List

from fastapi import APIRouter, Depends, Query, Request, Response

from ...core.logging import get_logger
from ...core.security import Principal
from ...repositories import get_repositories
from ...services.component_templates import ComponentTemplateService
from ..deps import (check_app_admin, client_key, current_principal,
                    get_application_id, rate_limit_write, require_actor)
from ..schemas.component_templates import (ComponentTemplateCreateIn, ComponentTemplateImportIn,
                                           ComponentTemplateImportOut, ComponentTemplateOut,
                                           ComponentTemplateUpdateIn, TemplateCheckIn,
                                           TemplateCheckOut, TemplateUsageOut)

router = APIRouter(prefix="/component-templates", tags=["component-templates"])
_log = get_logger("clearflight.api.component_templates")


def _svc(application_id: str = Depends(get_application_id)) -> ComponentTemplateService:
    return ComponentTemplateService(repos=get_repositories(), application_id=application_id)


def _rid(request: Request) -> str:
    return str(getattr(request.state, "request_id", "") or "")


def _ip(request: Request) -> str:
    return client_key(request)


@router.get("", response_model=List[ComponentTemplateOut],
            summary="List component templates (with usage counts)")
def list_templates(svc: ComponentTemplateService = Depends(_svc)) -> List[ComponentTemplateOut]:
    return [ComponentTemplateOut(**row) for row in svc.list()]


@router.post("", response_model=ComponentTemplateOut, status_code=201,
             summary="Create a component template (admin)")
def create_template(
    payload: ComponentTemplateCreateIn,
    request: Request,
    application_id: str = Depends(get_application_id),
    p: Principal = Depends(current_principal),
    svc: ComponentTemplateService = Depends(_svc),
    actor: str = Depends(require_actor),
) -> ComponentTemplateOut:
    check_app_admin(p, application_id)
    rate_limit_write(client_key(request))
    row = svc.create(
        payload.name,
        display=payload.display,
        description=payload.description,
        fields=[f.model_dump() for f in payload.fields],
        actor=actor,
        request_id=_rid(request),
        client_ip=_ip(request),
    )
    _log.info("Component template %s created (fields=%s)", payload.name, len(payload.fields))
    return ComponentTemplateOut(**row)


@router.post("/import", response_model=ComponentTemplateImportOut,
             summary="Create a template from YAML, or replace one's schema (admin)")
def import_yaml(
    payload: ComponentTemplateImportIn,
    request: Request,
    application_id: str = Depends(get_application_id),
    p: Principal = Depends(current_principal),
    svc: ComponentTemplateService = Depends(_svc),
    actor: str = Depends(require_actor),
) -> ComponentTemplateImportOut:
    """The text is a transport for the schema, not a second definition: it is parsed, checked by
    `validate_fields` and written through `create` / `update`, so the audit trail and the
    "removing a field with values needs force" rule are the editor's, not a copy.
    """
    check_app_admin(p, application_id)
    rate_limit_write(client_key(request))
    out = svc.import_yaml(
        payload.yaml, template_id=payload.template_id, force=payload.force,
        expected_mtime_ns=payload.expected_mtime_ns,
        actor=actor, request_id=_rid(request), client_ip=_ip(request))
    _log.info("Component template %s imported from YAML (created=%s, fields=%s)",
              out["template"].get("name"), out["created"],
              len(out["template"].get("fields") or []))
    return ComponentTemplateImportOut(**out)


@router.get("/{template_id}", response_model=ComponentTemplateOut,
            summary="Component template detail")
def get_template(template_id: str,
                 svc: ComponentTemplateService = Depends(_svc)) -> ComponentTemplateOut:
    return ComponentTemplateOut(**svc.require(template_id))


@router.get("/{template_id}/yaml", summary="Export a component template as YAML")
def export_yaml(template_id: str,
                svc: ComponentTemplateService = Depends(_svc)) -> Response:
    row = svc.require(template_id)
    filename = f"{row.get('name') or 'component-template'}.yml"
    return Response(
        content=svc.export_yaml(template_id), media_type="text/yaml; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'})


@router.put("/{template_id}", response_model=ComponentTemplateOut,
            summary="Replace a component template's metadata and fields (admin)")
def update_template(
    template_id: str,
    payload: ComponentTemplateUpdateIn,
    request: Request,
    application_id: str = Depends(get_application_id),
    p: Principal = Depends(current_principal),
    svc: ComponentTemplateService = Depends(_svc),
    actor: str = Depends(require_actor),
) -> ComponentTemplateOut:
    """In-place edit. Removing or retyping a field that components have filled in returns
    409 with the affected components; `force=true` proceeds (removed values are kept,
    retyped ones are cleared).

    `fields` omitted means "keep the current schema"; only metadata changes then.
    """
    check_app_admin(p, application_id)
    rate_limit_write(client_key(request))
    row = svc.update(
        template_id,
        display=payload.display,
        description=payload.description,
        fields=None if payload.fields is None else [f.model_dump() for f in payload.fields],
        force=payload.force,
        expected_mtime_ns=payload.expected_mtime_ns,
        actor=actor,
        request_id=_rid(request),
        client_ip=_ip(request),
    )
    _log.info("Component template %s updated (changed=%s, blocking=%s)",
              template_id, row.get("changed"), len(row.get("blocking") or []))
    return ComponentTemplateOut(**row)


@router.delete("/{template_id}", summary="Delete a component template (admin)")
def delete_template(
    template_id: str,
    request: Request,
    detach: bool = Query(False, description="Detach the components that still use it"),
    application_id: str = Depends(get_application_id),
    p: Principal = Depends(current_principal),
    svc: ComponentTemplateService = Depends(_svc),
    actor: str = Depends(require_actor),
) -> dict:
    """Refused with 409 while components still use it; `detach=true` clears their
    `template_id` first, keeping their values as historical data."""
    check_app_admin(p, application_id)
    rate_limit_write(client_key(request))
    out = svc.delete(template_id, detach=detach, actor=actor,
                     request_id=_rid(request), client_ip=_ip(request))
    _log.warning("Component template %s deleted (detached=%s)",
                 template_id, out.get("detached"))
    return out


@router.post("/{template_id}/check", response_model=TemplateCheckOut,
             summary="Dry-run a schema change (admin)")
def check_template(
    template_id: str,
    payload: TemplateCheckIn,
    application_id: str = Depends(get_application_id),
    p: Principal = Depends(current_principal),
    svc: ComponentTemplateService = Depends(_svc),
) -> TemplateCheckOut:
    check_app_admin(p, application_id)
    return TemplateCheckOut(**svc.check(
        template_id, [f.model_dump() for f in payload.fields]))


@router.get("/{template_id}/components", response_model=TemplateUsageOut,
            summary="Components using a template, with missing required fields")
def template_components(template_id: str,
                        svc: ComponentTemplateService = Depends(_svc)) -> TemplateUsageOut:
    return TemplateUsageOut(**svc.components(template_id))
