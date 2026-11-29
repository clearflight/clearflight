"""Run ledger template routes, and the resolved ledger of one run.

A template is an application's own field list for a pipeline run: which values matter and where
each comes from. Writes follow the same line as every other schema in the product -- an
administrator of the current application -- because a template decides how everyone reads that
pipeline's runs.

`GET /runs/{id}/ledger` answers `200 {"template": null}` for a workflow with no template. That is
a normal state of a new application, and a 404 would make the run page log an error on every run.
"""
from __future__ import annotations

from typing import Any, Dict, List

from fastapi import APIRouter, Depends, Query, Request, Response

from ...core.logging import get_logger
from ...core.security import Principal, safe_run_id
from ...repositories import get_repositories
from ...services.ledger_templates import LedgerTemplateService
from ..deps import (check_app_admin, client_key, current_principal, get_application_id,
                    rate_limit_write, require_actor)
from ..schemas.ledger_templates import (LedgerImportIn, LedgerImportOut, LedgerPreviewIn,
                                        LedgerSuggestOut, LedgerTemplateCreateIn,
                                        LedgerTemplateOut, LedgerTemplateUpdateIn)

router = APIRouter(prefix="/ledger-templates", tags=["ledger-templates"])
#: The run-side endpoints share `/runs` with `routers/runs.py`; separate paths, same prefix.
runs_router = APIRouter(prefix="/runs", tags=["runs"])
_log = get_logger("clearflight.api.ledger_templates")


def _svc(application_id: str = Depends(get_application_id)) -> LedgerTemplateService:
    return LedgerTemplateService(repos=get_repositories(), application_id=application_id)


def _rid(request: Request) -> str:
    return str(getattr(request.state, "request_id", "") or "")


@router.get("", response_model=List[LedgerTemplateOut],
            summary="List ledger templates")
def list_templates(svc: LedgerTemplateService = Depends(_svc)) -> List[LedgerTemplateOut]:
    return [LedgerTemplateOut(**row) for row in svc.list()]


@router.post("", response_model=LedgerTemplateOut, status_code=201,
             summary="Create a ledger template (admin)")
def create_template(
    payload: LedgerTemplateCreateIn,
    request: Request,
    application_id: str = Depends(get_application_id),
    p: Principal = Depends(current_principal),
    svc: LedgerTemplateService = Depends(_svc),
    actor: str = Depends(require_actor),
) -> LedgerTemplateOut:
    check_app_admin(p, application_id)
    rate_limit_write(client_key(request))
    row = svc.create(
        payload.name, payload.workflow,
        display=payload.display, description=payload.description,
        sections=[s.model_dump() for s in payload.sections],
        fields=[f.model_dump() for f in payload.fields],
        actor=actor, request_id=_rid(request), client_ip=client_key(request))
    _log.info("Ledger template %s created for workflow %s (fields=%s)",
              payload.name, payload.workflow, len(payload.fields))
    return LedgerTemplateOut(**row)


@router.get("/suggest", response_model=LedgerSuggestOut,
            summary="Keys this workflow can offer (from its yml and its latest run)")
def suggest(workflow: str = Query("", max_length=128),
            svc: LedgerTemplateService = Depends(_svc)) -> LedgerSuggestOut:
    return LedgerSuggestOut(**svc.suggest(workflow))


@router.post("/preview", summary="Render an unsaved draft against a sample run (admin)")
def preview(
    payload: LedgerPreviewIn,
    application_id: str = Depends(get_application_id),
    p: Principal = Depends(current_principal),
    svc: LedgerTemplateService = Depends(_svc),
) -> Dict[str, Any]:
    check_app_admin(p, application_id)
    return svc.preview(payload.workflow,
                       [s.model_dump() for s in payload.sections],
                       [f.model_dump() for f in payload.fields],
                       run_id=payload.run_id)


@router.post("/import", response_model=LedgerImportOut,
             summary="Create a template from YAML, or replace one's schema (admin)")
def import_yaml(
    payload: LedgerImportIn,
    request: Request,
    application_id: str = Depends(get_application_id),
    p: Principal = Depends(current_principal),
    svc: LedgerTemplateService = Depends(_svc),
    actor: str = Depends(require_actor),
) -> LedgerImportOut:
    check_app_admin(p, application_id)
    rate_limit_write(client_key(request))
    out = svc.import_yaml(
        payload.yaml, template_id=payload.template_id,
        expected_mtime_ns=payload.expected_mtime_ns,
        actor=actor, request_id=_rid(request), client_ip=client_key(request))
    _log.info("Ledger template %s imported from YAML (workflow=%s, fields=%s)",
              out["template"].get("name"), out["template"].get("workflow"),
              len(out["template"].get("fields") or []))
    return LedgerImportOut(**out)


@router.get("/{template_id}", response_model=LedgerTemplateOut,
            summary="Ledger template detail")
def get_template(template_id: str,
                 svc: LedgerTemplateService = Depends(_svc)) -> LedgerTemplateOut:
    return LedgerTemplateOut(**svc.require(template_id))


@router.get("/{template_id}/yaml", summary="Export a ledger template as YAML")
def export_yaml(template_id: str,
                svc: LedgerTemplateService = Depends(_svc)) -> Response:
    row = svc.require(template_id)
    filename = f"{row.get('name') or 'release-evidence'}.yml"
    return Response(
        content=svc.export_yaml(template_id), media_type="text/yaml; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'})


@router.put("/{template_id}", response_model=LedgerTemplateOut,
            summary="Replace a ledger template's schema (admin)")
def update_template(
    template_id: str,
    payload: LedgerTemplateUpdateIn,
    request: Request,
    application_id: str = Depends(get_application_id),
    p: Principal = Depends(current_principal),
    svc: LedgerTemplateService = Depends(_svc),
    actor: str = Depends(require_actor),
) -> LedgerTemplateOut:
    check_app_admin(p, application_id)
    rate_limit_write(client_key(request))
    row = svc.update(
        template_id, workflow=payload.workflow, display=payload.display,
        description=payload.description,
        sections=None if payload.sections is None else [s.model_dump() for s in payload.sections],
        fields=None if payload.fields is None else [f.model_dump() for f in payload.fields],
        expected_mtime_ns=payload.expected_mtime_ns,
        actor=actor, request_id=_rid(request), client_ip=client_key(request))
    return LedgerTemplateOut(**row)


@router.delete("/{template_id}", summary="Delete a ledger template (admin)")
def delete_template(
    template_id: str,
    request: Request,
    application_id: str = Depends(get_application_id),
    p: Principal = Depends(current_principal),
    svc: LedgerTemplateService = Depends(_svc),
    actor: str = Depends(require_actor),
) -> Dict[str, Any]:
    check_app_admin(p, application_id)
    rate_limit_write(client_key(request))
    return svc.delete(template_id, actor=actor, request_id=_rid(request),
                      client_ip=client_key(request))


@runs_router.get("/{run_id}/ledger", summary="The resolved ledger of one run")
def run_ledger(run_id: str, svc: LedgerTemplateService = Depends(_svc)) -> Dict[str, Any]:
    return svc.resolve(run_id)


@runs_router.get("/{run_id}/ledger.md", summary="The resolved ledger as a Markdown file")
def run_ledger_markdown(run_id: str,
                        svc: LedgerTemplateService = Depends(_svc)) -> Response:
    resolved = svc.resolve(run_id)
    text = svc.export_markdown(resolved)
    name = (resolved.get("template") or {}).get("name") or "ledger"
    filename = f"{safe_run_id(run_id)}-{name}.md"
    return Response(
        content=text, media_type="text/markdown; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'})
