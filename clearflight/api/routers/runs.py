"""Run routes: list / create / detail / cancel / delete / logs / artifacts."""
from __future__ import annotations

import json
from typing import Any, Dict, List

from fastapi import APIRouter, Depends, Query, Request

from ... import logstore
from ...core.logging import get_logger
from ...core.metrics import incr
from ...core.security import Principal, SecurityError, safe_run_id
from ...events import new_queue
from ...repositories import Repositories, get_repositories
from ...services.errors import AppError, BadRequest, NotFound
from ...services.runs import RunService
from ..deps import (check_step_roles, client_key, current_principal,
                    get_application_id, rate_limit_run, rate_limit_write,
                    require_actor, require_perm, require_principal)
from ..schemas.common import Page
from ..schemas.runs import (
    ArtifactOut, ArtifactPreviewOut, ContextKeyOut, ContextOut, LogOut, RerunIn,
    RerunOut, RerunPlanOut, RunAuditOut, RunCreateIn, RunOut, RunStatsOut, RunWorkflowOut,
    StepInputSubmitIn, StepInputSubmitOut, StepInputsOut,
)
from ..sse import stream as sse_stream

router = APIRouter(prefix="/runs", tags=["runs"])
_log = get_logger("clearflight.api.runs")


def _svc(repos: Repositories = Depends(get_repositories),
         application_id: str = Depends(get_application_id)) -> RunService:
    return RunService(repos, application_id=application_id)


@router.get("", response_model=Page[RunOut], summary="List runs (cursor pagination)")
def list_runs(
    limit: int = Query(20, ge=1, le=100),
    cursor: str = Query("", description="next_cursor returned by the previous page"),
    status: str = Query("", description="pending/running/success/failed/canceled"),
    workflow: str = Query(""),
    svc: RunService = Depends(_svc),
) -> Page[RunOut]:
    data = svc.list(limit=limit, cursor=cursor, status=status, workflow=workflow)
    return Page[RunOut](
        items=[RunOut(**_slim(r)) for r in data["items"]],
        next_cursor=data["next_cursor"],
        has_more=data["has_more"],
    )


def _slim(run: Dict[str, Any]) -> Dict[str, Any]:
    """Trim stage details from list items, keeping only summaries."""
    out = dict(run)
    stages = out.pop("stages", []) or []
    out["stages"] = [
        {
            "id": s.get("id"), "name": s.get("name"), "display": s.get("display"),
            "position": s.get("position"), "status": s.get("status"),
            "duration_ms": s.get("duration_ms"), "message": s.get("message"),
            "steps": [],
        }
        for s in stages
    ]
    out.pop("artifacts", None)
    return out


@router.get("/stats", response_model=RunStatsOut, summary="Run statistics")
def stats(svc: RunService = Depends(_svc)) -> RunStatsOut:
    return RunStatsOut(**svc.stats())


@router.post("", response_model=RunOut, status_code=201, summary="Create and start a run")
def create_run(
    payload: RunCreateIn,
    request: Request,
    svc: RunService = Depends(_svc),
    # Use principal instead of require_actor: the initiator identity must be recorded on
    # the run, and a name alone is not enough - user_id and source are needed too.
    # Falls back to token/anonymous when not logged in.
    p: Principal = Depends(require_principal),
) -> RunOut:
    if not payload.workflow and not payload.workflow_path:
        raise BadRequest("workflow or workflow_path is required")
    rate_limit_run(client_key(request))
    try:
        run = svc.create(
            workflow=payload.workflow,
            params=payload.params,
            workflow_path=payload.workflow_path,
            backend=payload.backend,
            actor=p.username,
            actor_id=p.user_id,
            actor_source=p.source,
            request_id=getattr(request.state, "request_id", ""),
        )
    except AppError:
        raise
    except (SecurityError,) as exc:
        raise AppError(str(exc), code=exc.code, status=exc.status) from exc
    except Exception as exc:
        incr("runs_create_failed")
        raise BadRequest(f"Failed to start run: {exc}") from exc
    incr("api_runs_created")
    return RunOut(**run)


@router.get("/{run_id}", response_model=RunOut, summary="Run detail")
def get_run(run_id: str, svc: RunService = Depends(_svc)) -> RunOut:
    run = svc.detail(safe_run_id(run_id))
    if not run:
        raise NotFound(f"Run not found: {run_id}")
    return RunOut(**run)


@router.get("/{run_id}/audit", response_model=RunAuditOut,
            summary="Who did what to this run (people and the system)")
def get_run_audit(
    run_id: str,
    limit: int = Query(50, ge=1, le=200),
    before: int = Query(0, description="id of the last record on the previous page"),
    svc: RunService = Depends(_svc),
) -> RunAuditOut:
    """The run's own trail: who started it, who cancelled, who released a manual gate.

    Scoped to the run (and to the current application, via `RunService._require_run`), so
    the operations page's cross-application log is not duplicated here. Stage/step
    execution detail belongs to the Logs tab; this tab is only "someone acted".
    """
    page = svc.audit(safe_run_id(run_id), limit=limit, before_id=before or None)
    return RunAuditOut(items=page["items"], has_more=page["has_more"],
                       next_cursor=page["next_cursor"])


@router.get("/{run_id}/workflow", response_model=RunWorkflowOut,
            summary="Workflow snapshot actually used by this run")
def get_run_workflow(run_id: str, svc: RunService = Depends(_svc)) -> RunWorkflowOut:
    """Return the yml text and git coordinates as of the run; later changes to the source
    directory do not affect this."""
    run_id = safe_run_id(run_id)
    data = svc.snapshot(run_id)
    if data is None:
        raise NotFound(f"Run not found or has no workflow snapshot: {run_id}")
    return RunWorkflowOut(**data)


@router.post("/{run_id}/steps/{stage}/{step}/trigger",
             summary="Manually trigger a waiting manual step (approval gate release)")
def trigger_step(
    run_id: str, stage: str, step: str,
    request: Request,
    p: Principal = Depends(current_principal),
    application_id: str = Depends(get_application_id),
    svc: RunService = Depends(_svc),
    actor: str = Depends(require_actor),
) -> Dict[str, Any]:
    rid = safe_run_id(run_id)
    check_step_roles(p, application_id, svc.step_roles(rid, stage, step), stage, step)
    ok = svc.trigger_step(rid, stage, step, actor=actor,
                          request_id=getattr(request.state, "request_id", ""))
    if not ok:
        raise NotFound(f"No triggerable manual step found: {stage}/{step}"
                       " (if the step declares inputs, use the input submission endpoint)")
    incr("runs_step_triggered")
    return {"triggered": True, "stage": stage, "step": step}


@router.post("/{run_id}/steps/{stage}/{step}/inputs",
             response_model=StepInputSubmitOut,
             summary="Submit manual step input values and release the step")
def submit_step_inputs(
    run_id: str, stage: str, step: str, payload: StepInputSubmitIn,
    request: Request,
    p: Principal = Depends(current_principal),
    application_id: str = Depends(get_application_id),
    svc: RunService = Depends(_svc),
    actor: str = Depends(require_actor),
) -> StepInputSubmitOut:
    """Write the values the user filled in into the run context and release the step.

    Values are stored isolated by (stage, step) - same-named fields of different steps do
    not collide - and later steps reference them via
    `{{ inputs['<stage>/<step>'].<key> }}` (or the `{{ inputs.<step>.<key> }}` shorthand
    when the step name is unique).
    Validation failures return 400 and `details.errors` is {field: reason} for per-field
    highlighting in the frontend.
    """
    rate_limit_write(client_key(request))
    rid = safe_run_id(run_id)
    check_step_roles(p, application_id, svc.step_roles(rid, stage, step), stage, step)
    values = svc.submit_inputs(rid, stage, step, payload.values, actor=actor,
                               request_id=getattr(request.state, "request_id", ""))
    incr("runs_step_inputs_submitted")
    logstore.append(rid, "info",
                    f"{actor} submitted step inputs: {stage}/{step}", stage=stage, step=step,
                    _repos=svc.repos, _settings=svc.settings)
    return StepInputSubmitOut(stage=stage, step=step, values=values)


@router.get("/{run_id}/steps/{stage}/{step}/inputs",
            response_model=StepInputsOut,
            summary="Get a step's input field spec and submitted values")
def get_step_inputs(
    run_id: str, stage: str, step: str,
    svc: RunService = Depends(_svc),
) -> StepInputsOut:
    data = svc.step_inputs(safe_run_id(run_id), stage, step)
    return StepInputsOut(**data)


@router.get("/{run_id}/input-forms", response_model=List[StepInputsOut],
            summary="List all steps with inputs in a run and their submission state")
def list_input_forms(
    run_id: str,
    svc: RunService = Depends(_svc),
) -> List[StepInputsOut]:
    return [StepInputsOut(**item) for item in svc.input_forms(safe_run_id(run_id))]


@router.post("/{run_id}/cancel", response_model=RunOut, summary="Cancel a run")
def cancel_run(
    run_id: str,
    request: Request,
    svc: RunService = Depends(_svc),
    actor: str = Depends(require_actor),
) -> RunOut:
    rate_limit_write(client_key(request))
    run = svc.cancel(safe_run_id(run_id), actor=actor,
                     request_id=getattr(request.state, "request_id", ""))
    incr("api_runs_canceled")
    return RunOut(**run)


@router.get("/{run_id}/rerun-plan", response_model=RerunPlanOut,
            summary="Rerun impact preview: downstream steps that get reset too")
def rerun_plan(
    run_id: str,
    stage: str = Query(..., description="Stage name"),
    step: str = Query(..., description="Step name"),
    svc: RunService = Depends(_svc),
) -> RerunPlanOut:
    return RerunPlanOut(**svc.rerun_plan(safe_run_id(run_id), stage, step))


@router.post("/{run_id}/rerun", response_model=RerunOut, status_code=202,
             summary="Rerun a step, alone or with its downstream")
def rerun_step(
    run_id: str,
    payload: RerunIn,
    request: Request,
    p: Principal = Depends(current_principal),
    application_id: str = Depends(get_application_id),
    svc: RunService = Depends(_svc),
    actor: str = Depends(require_actor),
) -> RerunOut:
    rate_limit_write(client_key(request))
    rid = safe_run_id(run_id)
    # A rerun re-executes the hit set: check the role gate for the target and — only when the
    # downstream reruns too — each downstream step (same rule as trigger). Without this,
    # "cancel -> rerun" would bypass authorizations like `roles: [qa]` (Phase-1 review issue 1)
    plan = svc.rerun_plan(rid, payload.stage, payload.step)
    scope = [plan["target"]] if payload.mode == "only" else [plan["target"], *plan["downstream"]]
    for item in scope:
        check_step_roles(p, application_id, svc.step_roles(rid, item["stage"], item["step"]),
                         item["stage"], item["step"])
    data = svc.rerun(rid, payload.stage, payload.step, mode=payload.mode, actor=actor,
                     request_id=getattr(request.state, "request_id", ""))
    incr("api_runs_rerun")
    return RerunOut(**data)


@router.delete("/{run_id}", summary="Delete a run (including files on disk)")
def delete_run(
    run_id: str,
    request: Request,
    svc: RunService = Depends(_svc),
    actor: str = Depends(require_actor),
    _: Principal = Depends(require_perm("runs.delete")),
) -> Dict[str, Any]:
    rate_limit_write(client_key(request))
    svc.delete(safe_run_id(run_id), actor=actor,
               request_id=getattr(request.state, "request_id", ""))
    return {"id": run_id, "deleted": True}


@router.get("/{run_id}/logs", response_model=LogOut, summary="Run logs")
def run_logs(
    run_id: str,
    limit: int = Query(500, ge=1, le=5000),
    stage: str = Query(""),
    step: str = Query(""),
    level: str = Query("", description="info/warn/error"),
    svc: RunService = Depends(_svc),
) -> LogOut:
    return LogOut(**svc.logs(safe_run_id(run_id), limit=limit, stage=stage,
                             step=step, level=level))


@router.get("/{run_id}/artifacts", response_model=List[ArtifactOut],
            summary="List artifacts")
def run_artifacts(
    run_id: str,
    stage_id: str = Query(""),
    svc: RunService = Depends(_svc),
) -> List[ArtifactOut]:
    return [ArtifactOut(**a) for a in svc.artifacts(safe_run_id(run_id), stage_id)]


@router.get("/{run_id}/artifacts/preview", response_model=ArtifactPreviewOut,
            summary="Preview a text artifact")
def preview_artifact(
    run_id: str,
    path: str = Query(..., description="Artifact rel_path"),
    svc: RunService = Depends(_svc),
) -> ArtifactPreviewOut:
    if not path:
        raise BadRequest("Missing path parameter")
    return ArtifactPreviewOut(**svc.artifact_preview(safe_run_id(run_id), path))


@router.get("/{run_id}/context", response_model=ContextOut,
            summary="Run context: register results + initial variables")
def run_context(
    run_id: str,
    stage: str = Query("", description="Only keys produced by one stage"),
    key: str = Query("", description="Only one key"),
    scope: str = Query("", description="var (initial variables) / step (step outputs)"),
    limit: int = Query(200, ge=1, le=500),
    offset: int = Query(0, ge=0),
    truncate: int = Query(2000, ge=0, le=100000,
                          description="Truncation length per value in items, 0 = no truncation"),
    svc: RunService = Depends(_svc),
) -> ContextOut:
    return ContextOut(**svc.context(safe_run_id(run_id), stage=stage, key=key,
                                    scope=scope, limit=limit, offset=offset,
                                    truncate=truncate))


@router.get("/{run_id}/context/{key}", response_model=ContextKeyOut,
            summary="Get the full value of a single context key")
def run_context_key(
    run_id: str,
    key: str,
    stage: str = Query("", description="Restrict to a stage (disambiguates duplicate keys)"),
    step: str = Query("", description="Restrict to a step"),
    scope: str = Query(""),
    svc: RunService = Depends(_svc),
) -> ContextKeyOut:
    return ContextKeyOut(**svc.context_key(safe_run_id(run_id), key, stage=stage,
                                           step=step, scope=scope))


@router.get("/{run_id}/logs/download", summary="Download full logs (plain text / JSONL)")
def download_run_logs(
    run_id: str,
    fmt: str = Query("text", description="text = human-readable / jsonl = raw records"),
    stage: str = Query(""),
    step: str = Query(""),
    level: str = Query("", description="info/warn/error"),
    svc: RunService = Depends(_svc),
):
    """Export the **complete** log, not bound by the /logs limit.

    The frontend log view fetches at most 5000 records, truncating long-running workflows;
    this endpoint reads the on-disk file and streams it back so large logs are never read
    into memory at once. Exporting is read-only and adds no audit entry (so export
    activity does not pollute the audit stream).
    """
    from fastapi.responses import StreamingResponse

    rid = safe_run_id(run_id)
    if fmt not in ("text", "jsonl"):
        raise BadRequest("fmt must be text or jsonl")
    # Ownership check: logs are the easiest way to leak secrets, so "does the run exist"
    # is not enough
    svc.assert_run(rid)

    def gen():
        for rec in logstore.iter_records(rid, repos=svc.repos, settings=svc.settings):
            if stage and rec.get("stage") != stage:
                continue
            if step and rec.get("step") != step:
                continue
            if level and rec.get("level") != level:
                continue
            if fmt == "jsonl":
                yield json.dumps(rec, ensure_ascii=False) + "\n"
            else:
                # Match the Web UI line format: "time [level] stage/step message"
                ts = str(rec.get("ts") or "")
                ctx = "/".join(x for x in (rec.get("stage"), rec.get("step")) if x)
                parts = [ts[11:19] or ts, f"[{rec.get('level') or 'info'}]"]
                if ctx:
                    parts.append(ctx)
                parts.append(str(rec.get("message") or ""))
                yield " ".join(p for p in parts if p) + "\n"

    suffix = "jsonl" if fmt == "jsonl" else "log"
    return StreamingResponse(
        gen(),
        media_type="application/x-ndjson" if fmt == "jsonl" else "text/plain; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{rid}.{suffix}"'},
    )


@router.get("/{run_id}/artifacts/download", summary="Download an artifact")
def download_artifact(
    run_id: str,
    path: str = Query(...),
    svc: RunService = Depends(_svc),
):
    rid = safe_run_id(run_id)
    if svc.settings.artifact_store == "gcs":
        # Stream from the bucket through the application: run ownership was checked in the
        # service, the bucket stays private, and no signing IAM is required.
        from fastapi.responses import StreamingResponse

        fh, name, size = svc.artifact_stream(rid, path)
        safe_name = str(name).replace('"', "_")
        headers = {"Content-Disposition": f'attachment; filename="{safe_name}"'}
        if size is not None:
            headers["Content-Length"] = str(size)

        def _chunks():
            try:
                while True:
                    chunk = fh.read(1 << 16)
                    if not chunk:
                        break
                    yield chunk
            finally:
                fh.close()

        return StreamingResponse(_chunks(), media_type="application/octet-stream",
                                 headers=headers)

    from fastapi.responses import FileResponse

    fpath = svc.artifact_file(rid, path)
    if not fpath.exists():
        raise NotFound("Artifact file not found")
    return FileResponse(str(fpath), filename=fpath.name)


# ---------------------------------------------------------------- SSE


@router.get("/{run_id}/events", summary="Live events of a single run (SSE)",
            responses={200: {"content": {"text/event-stream": {}}}})
async def run_events(run_id: str, request: Request,
                     svc: RunService = Depends(_svc)):
    rid = safe_run_id(run_id)
    # This stream declares no data dependency, but **must** check run ownership first:
    # otherwise any application member could subscribe to someone else's run events with
    # just a run_id (Phase-3 review issue 2)
    svc.assert_run(rid)
    q = new_queue(rid)
    # `hello` is a snapshot marker so the page need not wait for the next real event; it has
    # no id, and a reconnect re-sends it (Last-Event-ID replay then fills in the gap)
    return sse_stream(request, q, run_id=rid,
                      hello={"run_id": rid, "type": "hello", "run_id_echo": rid})
