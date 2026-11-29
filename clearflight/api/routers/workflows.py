"""Workflow routes: list / detail / validation."""
from __future__ import annotations

from typing import Any, Dict, List

from fastapi import APIRouter, Depends, Query

from ...core.config import get_settings
from ...core.logging import get_logger
from ...services.errors import NotFound
from ...services.workflow_source import app_settings
from ...services.workflows import WorkflowService
from ..deps import get_application_id, get_repo, require_actor
from ..schemas.workflows import ValidateIn, ValidateOut, WorkflowOut

router = APIRouter(prefix="/workflows", tags=["workflows"])
_log = get_logger("clearflight.api.workflows")


def _svc(application_id: str = Depends(get_application_id),
         repos=Depends(get_repo)) -> WorkflowService:
    return WorkflowService(app_settings(get_settings(), application_id, repos))


@router.get("", response_model=List[WorkflowOut], summary="List available workflows")
def list_workflows(svc: WorkflowService = Depends(_svc)) -> List[WorkflowOut]:
    return [WorkflowOut(**w) for w in svc.list()]


@router.post("/validate", response_model=ValidateOut,
             summary="Validate workflow YAML text")
def validate(payload: ValidateIn, actor: str = Depends(require_actor),
             application_id: str = Depends(get_application_id),
             repos=Depends(get_repo)) -> ValidateOut:
    result = WorkflowService().validate_text(
        payload.content, application_id=application_id, repos=repos)
    return ValidateOut(**result)


@router.get("/{name}/compliance", summary="Control compliance check for one workflow")
def workflow_compliance(
    name: str,
    path: str = Query("", description="A file path may also be passed directly"),
    svc: WorkflowService = Depends(_svc),
    application_id: str = Depends(get_application_id),
    repos=Depends(get_repo),
) -> Dict[str, Any]:
    """Any logged-in user can check workflows in their own application.

    Loaded from this application's scan directory (`_svc` is already derived per
    application) to avoid ambiguity when names collide across applications.
    `enforced=false` when the template is unconfigured / disabled / enforcement is off, and
    the frontend hides the badge accordingly.
    """
    wf = svc.load(path or name)
    from ...services.control import ControlService

    return ControlService(settings=get_settings(), repos=repos).report(
        wf, application_id=application_id)


@router.get("/{name}", response_model=WorkflowOut, summary="Workflow detail")
def get_workflow(
    name: str,
    path: str = Query("", description="A file path may also be passed directly"),
    svc: WorkflowService = Depends(_svc),
) -> WorkflowOut:
    item = svc.get(path or name)
    if not item:
        raise NotFound(f"Workflow not found: {path or name}")
    return WorkflowOut(**item)
