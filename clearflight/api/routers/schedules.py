"""Schedule routes.

Permissions: **admin of the current application**. Same reasoning as components -
schedules start releases automatically, and "when, and which version" is part of the
release definition, not something to change casually.
Developers can still release manually, but cannot hang a task on the team that releases
every night.
"""
from __future__ import annotations

from typing import List

from fastapi import APIRouter, Depends, Request

from ...core.security import Principal
from ...repositories import get_repositories
from ...services.schedules import ScheduleService, worker_status
from ..deps import (check_app_admin, client_key, current_principal, get_application_id,
                    rate_limit_write, require_actor)
from ..schemas.schedules import (ScheduleCreateIn, ScheduleOut, ScheduleRunOut,
                                 ScheduleUpdateIn)

router = APIRouter(prefix="/schedules", tags=["schedules"])


def _svc(application_id: str = Depends(get_application_id)) -> ScheduleService:
    return ScheduleService(repos=get_repositories(), application_id=application_id)


def _rid(request: Request) -> str:
    return str(getattr(request.state, "request_id", "") or "")


@router.get("", response_model=List[ScheduleOut], summary="List schedules")
def list_schedules(_: Principal = Depends(current_principal),
                   svc: ScheduleService = Depends(_svc)) -> List[ScheduleOut]:
    return [ScheduleOut(**s) for s in svc.list()]


@router.get("/worker", summary="Scheduler status (running, last check time)")
def get_worker(_: Principal = Depends(current_principal)) -> dict:
    return worker_status()


@router.post("", response_model=ScheduleOut, status_code=201,
             summary="Create a schedule (application admin)")
def create_schedule(payload: ScheduleCreateIn, request: Request,
                    application_id: str = Depends(get_application_id),
                    p: Principal = Depends(current_principal),
                    svc: ScheduleService = Depends(_svc),
                    actor: str = Depends(require_actor)) -> ScheduleOut:
    check_app_admin(p, application_id)
    rate_limit_write(client_key(request))
    item = svc.create(
        name=payload.name, cron=payload.cron, kind=payload.kind,
        component=payload.component, pipeline=payload.pipeline,
        pipeline_id=payload.pipeline_id, version_mode=payload.version_mode,
        version=payload.version, workflow=payload.workflow,
        params=payload.params, enabled=payload.enabled,
        actor=actor, request_id=_rid(request),
        # The schedule runs as the person who created it. An operator token has no user id,
        # so such a schedule has no owner -- it still runs, and a workflow that declares
        # `user_credentials:` fails preflight with "no user identity" rather than borrowing
        # somebody else's token.
        owner_user_id=p.user_id)
    return ScheduleOut(**item)


@router.get("/{schedule_id}", response_model=ScheduleOut, summary="Schedule detail")
def get_schedule(schedule_id: str, _: Principal = Depends(current_principal),
                 svc: ScheduleService = Depends(_svc)) -> ScheduleOut:
    return ScheduleOut(**svc.get(schedule_id))


@router.put("/{schedule_id}", response_model=ScheduleOut,
            summary="Update a schedule (application admin)")
def update_schedule(schedule_id: str, payload: ScheduleUpdateIn, request: Request,
                    application_id: str = Depends(get_application_id),
                    p: Principal = Depends(current_principal),
                    svc: ScheduleService = Depends(_svc),
                    actor: str = Depends(require_actor)) -> ScheduleOut:
    check_app_admin(p, application_id)
    rate_limit_write(client_key(request))
    item = svc.update(
        schedule_id, name=payload.name, cron=payload.cron, kind=payload.kind,
        component=payload.component, pipeline=payload.pipeline,
        pipeline_id=payload.pipeline_id, version_mode=payload.version_mode,
        version=payload.version, workflow=payload.workflow, params=payload.params,
        actor=actor, request_id=_rid(request))
    return ScheduleOut(**item)


@router.post("/{schedule_id}/pause", response_model=ScheduleOut,
             summary="Pause (stop triggering on the cron)")
def pause_schedule(schedule_id: str, request: Request,
                   application_id: str = Depends(get_application_id),
                   p: Principal = Depends(current_principal),
                   svc: ScheduleService = Depends(_svc),
                   actor: str = Depends(require_actor)) -> ScheduleOut:
    check_app_admin(p, application_id)
    return ScheduleOut(**svc.set_enabled(schedule_id, False, actor=actor,
                                         request_id=_rid(request)))


@router.post("/{schedule_id}/resume", response_model=ScheduleOut, summary="Resume")
def resume_schedule(schedule_id: str, request: Request,
                    application_id: str = Depends(get_application_id),
                    p: Principal = Depends(current_principal),
                    svc: ScheduleService = Depends(_svc),
                    actor: str = Depends(require_actor)) -> ScheduleOut:
    check_app_admin(p, application_id)
    return ScheduleOut(**svc.set_enabled(schedule_id, True, actor=actor,
                                         request_id=_rid(request)))


@router.post("/{schedule_id}/run", response_model=ScheduleRunOut,
             summary="Run once now (without affecting the cron cadence)")
def run_schedule(schedule_id: str, request: Request,
                 application_id: str = Depends(get_application_id),
                 p: Principal = Depends(current_principal),
                 svc: ScheduleService = Depends(_svc),
                 actor: str = Depends(require_actor)) -> ScheduleRunOut:
    check_app_admin(p, application_id)
    rate_limit_write(client_key(request))
    return ScheduleRunOut(**svc.run_now(schedule_id, actor=actor,
                                        request_id=_rid(request)))


@router.delete("/{schedule_id}", summary="Delete a schedule (application admin)")
def delete_schedule(schedule_id: str, request: Request,
                    application_id: str = Depends(get_application_id),
                    p: Principal = Depends(current_principal),
                    svc: ScheduleService = Depends(_svc),
                    actor: str = Depends(require_actor)) -> dict:
    check_app_admin(p, application_id)
    rate_limit_write(client_key(request))
    svc.delete(schedule_id, actor=actor, request_id=_rid(request))
    return {"deleted": True, "id": schedule_id}
