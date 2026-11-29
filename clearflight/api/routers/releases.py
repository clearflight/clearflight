"""Release routes: one release = one ledger entry + one run (execution and detail reuse run)."""
from __future__ import annotations

from typing import Any, Dict

from fastapi import APIRouter, Depends, Query, Request

from ...core.logging import get_logger
from ...core.metrics import incr
from ...core.security import Principal, SecurityError, safe_run_id
from ...repositories import get_repositories
from ...services.errors import AppError, BadRequest, NotFound
from ...services.releases import ReleaseService
from ..deps import (check_app_admin, client_key, get_application_id, rate_limit_run,
                    rate_limit_write, require_actor, require_principal)
from ..schemas.common import Page
from ..schemas.releases import (LedgerColumnsIn, LedgerColumnsOut, ReleaseCreateIn,
                                ReleaseOut, ReleaseStatsOut, ReleaseTagsIn,
                                ReleaseTagsOut, ReleaseTagUsageOut)
from ..schemas.runs import LogOut

router = APIRouter(prefix="/releases", tags=["releases"])
_log = get_logger("clearflight.api.releases")


def _svc(application_id: str = Depends(get_application_id)) -> ReleaseService:
    return ReleaseService(repos=get_repositories(), application_id=application_id)


def _safe_id(release_id: str) -> str:
    """release_id and run_id are both 12 hex characters, so they share the same check.

    The message says "release", though: the previous wording called a release id a
    `run_id`, which is both wrong for the caller and an unnecessary look at our internals.
    """
    try:
        return safe_run_id(release_id, what="release")
    except SecurityError as exc:
        raise AppError(str(exc), code=exc.code, status=exc.status) from exc


@router.get("", response_model=Page[ReleaseOut],
            summary="List releases (cursor pagination)")
def list_releases(
    limit: int = Query(20, ge=1, le=100),
    cursor: str = Query("", description="next_cursor returned by the previous page"),
    component: str = Query(""),
    status: str = Query("", description="pending/running/success/failed/canceled"),
    env: str = Query(""),
    tags: str = Query("", description="Labels, space or comma separated (all must match)"),
    q: str = Query("", max_length=200,
                   description="Free text: version, component, pipeline or release id"),
    svc: ReleaseService = Depends(_svc),
) -> Page[ReleaseOut]:
    data = svc.list(limit=limit, cursor=cursor, component=component,
                    status=status, env=env, tags=tags, q=q)
    return Page[ReleaseOut](
        items=[ReleaseOut(**_slim(r)) for r in data["items"]],
        next_cursor=data["next_cursor"],
        has_more=data["has_more"],
    )


def _slim(item: Dict[str, Any]) -> Dict[str, Any]:
    """Trim the full run detail from list items, keeping only stage summaries."""
    out = dict(item)
    out.pop("run", None)
    stages = out.pop("stages", []) or []
    out["stages"] = [
        {
            "id": s.get("id"), "name": s.get("name"), "display": s.get("display"),
            "position": s.get("position"), "status": s.get("status"),
            "duration_ms": s.get("duration_ms"), "message": s.get("message"),
            # Field-level RAG lights: the ledger cell draws one dot per entry, in this order.
            "report": s.get("report"),
        }
        for s in stages
    ]
    return out


@router.get("/stats", response_model=ReleaseStatsOut, summary="Release statistics")
def stats(svc: ReleaseService = Depends(_svc)) -> ReleaseStatsOut:
    return ReleaseStatsOut(**svc.stats())


# NOTE: declared **before** /{release_id}. FastAPI matches in declaration order, and
# "columns" is not a 12-hex release id -- the generic route would reject it with 400.
@router.get("/columns", response_model=LedgerColumnsOut,
            summary="Stage columns of the release ledger (order / label / visibility)")
def ledger_columns(svc: ReleaseService = Depends(_svc)) -> LedgerColumnsOut:
    return LedgerColumnsOut(**svc.columns())


@router.put("/columns", response_model=LedgerColumnsOut,
            summary="Replace the ledger's stage columns (application admin)")
def save_ledger_columns(
    payload: LedgerColumnsIn,
    request: Request,
    svc: ReleaseService = Depends(_svc),
    application_id: str = Depends(get_application_id),
    p: Principal = Depends(require_principal),
) -> LedgerColumnsOut:
    # Layout is shared, not per browser: a table header people can discuss only if everyone
    # sees the same one. Hence application admin, same rule as editing a component.
    check_app_admin(p, application_id)
    rate_limit_write(client_key(request))
    data = svc.save_columns([c.model_dump() for c in payload.columns],
                            actor=p.username,
                            request_id=getattr(request.state, "request_id", ""))
    return LedgerColumnsOut(**data)


@router.post("", response_model=ReleaseOut, status_code=201,
             summary="Create a release (component + version + environment)")
def create_release(
    payload: ReleaseCreateIn,
    request: Request,
    svc: ReleaseService = Depends(_svc),
    # Same as run creation: a release is also a run, so the initiator identity must be
    # recorded on the run
    p: Principal = Depends(require_principal),
) -> ReleaseOut:
    if not payload.component:
        raise BadRequest("component is required")
    rate_limit_run(client_key(request))
    try:
        item = svc.create(
            component=payload.component,
            version=payload.version,
            pipeline=payload.pipeline,
            pipeline_id=payload.pipeline_id,
            env=payload.env,
            params=payload.params,
            backend=payload.backend,
            actor=p.username,
            actor_id=p.user_id,
            actor_source=p.source,
            request_id=getattr(request.state, "request_id", ""),
            auto_approve_manual=payload.auto_approve_manual,
        )
    except AppError:
        raise
    except (SecurityError,) as exc:
        raise AppError(str(exc), code=exc.code, status=exc.status) from exc
    except Exception as exc:
        incr("releases_create_failed")
        raise BadRequest(f"Failed to create release: {exc}") from exc
    incr("api_releases_created")
    return ReleaseOut(**item)


@router.get("/tags", response_model=ReleaseTagUsageOut,
            summary="Labels used in this ledger (for the search box)")
def release_tag_usage(svc: ReleaseService = Depends(_svc)) -> ReleaseTagUsageOut:
    return ReleaseTagUsageOut(**svc.tag_usage())


@router.post("/tags", response_model=ReleaseTagsOut,
             summary="Add / remove labels on several releases")
def tag_releases(
    payload: ReleaseTagsIn,
    request: Request,
    svc: ReleaseService = Depends(_svc),
    actor: str = Depends(require_actor),
) -> ReleaseTagsOut:
    # Same bar as cancelling a release: a label is a remark on an existing run, not a change to
    # how the application releases, so it does not need the application-admin rule that guards
    # component labels (those rewrite the yml definition).
    rate_limit_write(client_key(request))
    ids = [_safe_id(rid) for rid in payload.ids]
    data = svc.add_tags(ids, add=payload.add, remove=payload.remove, actor=actor,
                        request_id=getattr(request.state, "request_id", ""))
    incr("api_release_tags")
    return ReleaseTagsOut(**data)


@router.get("/{release_id}", response_model=ReleaseOut,
            summary="Release detail (with run and stages)")
def get_release(release_id: str, svc: ReleaseService = Depends(_svc)) -> ReleaseOut:
    item = svc.detail(_safe_id(release_id))
    if not item:
        raise NotFound(f"Release not found: {release_id}")
    return ReleaseOut(**item)


@router.post("/{release_id}/cancel", response_model=ReleaseOut, summary="Cancel a release")
def cancel_release(
    release_id: str,
    request: Request,
    svc: ReleaseService = Depends(_svc),
    actor: str = Depends(require_actor),
) -> ReleaseOut:
    rate_limit_write(client_key(request))
    item = svc.cancel(_safe_id(release_id), actor=actor,
                      request_id=getattr(request.state, "request_id", ""))
    incr("api_releases_canceled")
    return ReleaseOut(**item)


@router.get("/{release_id}/logs", response_model=LogOut,
            summary="Logs of the run associated with a release")
def release_logs(
    release_id: str,
    limit: int = Query(500, ge=1, le=5000),
    stage: str = Query(""),
    step: str = Query(""),
    level: str = Query("", description="info/warn/error"),
    svc: ReleaseService = Depends(_svc),
) -> LogOut:
    item = svc.detail(_safe_id(release_id))
    if not item:
        raise NotFound(f"Release not found: {release_id}")
    if not item.get("run_id"):
        raise NotFound("The release's run history has been purged, logs unavailable")
    return LogOut(**svc.runs.logs(item["run_id"], limit=limit, stage=stage,
                                  step=step, level=level))
