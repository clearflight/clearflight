"""Component routes (the registry lives in the database; yml is export-only).

Four write endpoints (**all require administrator of the current application**):
- `POST /components`         create a component (409 on an existing name)
- `PUT /{name}`              update metadata (display name / description / repo / owner /
                             default version)
- `PUT /{name}/pipelines`    maintain "component <-> workflow" bindings
- `POST /tags`               add / remove labels on several components at once (list view)

A component defines the release chain, so changing it changes "how this application
releases", which is why writes are restricted to application admins: developers can
release and read, but cannot change the release definition.

Since 3.1.0 the database is the only entry point. `components/*.yml` is no longer scanned and
no write mirrors back to disk; `GET /{name}/yaml` renders a row as yml text for export.
"""
from __future__ import annotations

import csv
import io
import json
import re
from datetime import datetime, timezone
from typing import Any, Dict, List

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import PlainTextResponse, Response

from ...core.logging import get_logger
from ...repositories import get_repositories
from ...core.security import Principal
from ..deps import (check_app_admin, client_key, current_principal,
                    get_application_id, rate_limit_write, require_actor)
from ...services.components import UNSET, ComponentService
from ...services.errors import NotFound
from ..schemas.components import (ComponentCreateIn, ComponentDeleteOut,
                                  ComponentFileVersionOut, ComponentOut,
                                  ComponentPipelinesIn, ComponentPipelinesOut,
                                  ComponentRefsOut, ComponentTagsIn, ComponentTagsOut,
                                  ComponentUpdateIn,
                                  DefaultPipelineIn, NextVersionOut)

router = APIRouter(prefix="/components", tags=["components"])
_log = get_logger("clearflight.api.components")


def _svc(application_id: str = Depends(get_application_id)) -> ComponentService:
    return ComponentService(repos=get_repositories(), application_id=application_id)


def _rid(request: Request) -> str:
    return str(getattr(request.state, "request_id", "") or "")


@router.get("", response_model=List[ComponentOut],
            summary="List components (with versions and latest release)")
def list_components(
    template: str = Query("", description="Only components using this template (name or id)"),
    svc: ComponentService = Depends(_svc),
) -> List[ComponentOut]:
    return [ComponentOut(**c) for c in svc.list(template=template)]


#: Declared before `/{name}` (a static path must win over the parameterised one, as with /tags).
@router.get("/export", summary="Export every component of this application (JSON or CSV)")
def export_components(
    fmt: str = Query("json", alias="format", pattern="^(json|csv)$",
                     description="json (default, full component records) or csv (one row per component)"),
    svc: ComponentService = Depends(_svc),
) -> Response:
    """Download every component of the current application with its full information.

    JSON keeps the exact records returned by `GET /components` (metadata, tags, template
    values, pipeline bindings, versions and last release) plus an application/export timestamp;
    CSV flattens the same rows into one line per component for spreadsheets. Read-only, so any
    member may call it — just like listing components.
    """
    items = svc.list()
    app = re.sub(r"[^A-Za-z0-9._-]+", "-", svc.application_id or "default").strip("-") or "default"
    if fmt == "csv":
        # utf-8-sig: without the BOM Excel opens a UTF-8 CSV with mojibake for non-ASCII names
        content = "\ufeff" + _components_csv(items)
        media_type = "text/csv; charset=utf-8"
        filename = f"components-{app}.csv"
    else:
        payload = {
            "application_id": svc.application_id,
            "exported_at": datetime.now(timezone.utc).replace(microsecond=0)
            .isoformat().replace("+00:00", "Z"),
            "count": len(items),
            "components": items,
        }
        content = json.dumps(payload, ensure_ascii=False, indent=2)
        media_type = "application/json; charset=utf-8"
        filename = f"components-{app}.json"
    return Response(content=content, media_type=media_type,
                    headers={"Content-Disposition": f'attachment; filename="{filename}"'})


@router.post("", response_model=ComponentOut, status_code=201,
             summary="Create a component")
def create_component(
    payload: ComponentCreateIn,
    request: Request,
    application_id: str = Depends(get_application_id),
    p: Principal = Depends(current_principal),
    svc: ComponentService = Depends(_svc),
    actor: str = Depends(require_actor),
) -> ComponentOut:
    """Create a component.

    **No git access on create**: the initial `default_version` is fixed at 0.1.0 and
    `branch` is left empty. Branches and tags are queried live when the user opens the
    component (`GET /{name}/refs`) - repository access is often not configured yet at
    creation time, and blocking 8 seconds for two display fields is not worth it.
    An existing name returns 409 and is never overwritten.
    """
    check_app_admin(p, application_id)
    rate_limit_write(client_key(request))
    item = svc.create(
        payload.name,
        display=payload.display,
        description=payload.description,
        repo=payload.repo,
        owner=payload.owner,
        build_file=payload.build_file,
        pipelines=[p.model_dump() for p in payload.pipelines],
        template=payload.template,
        custom=payload.custom,
        actor=actor,
        request_id=_rid(request),
        client_ip=request.client.host if request.client else "",
    )
    return ComponentOut(**item)


@router.post("/tags", response_model=ComponentTagsOut,
             summary="Add / remove labels on several components at once")
def bulk_component_tags(
    payload: ComponentTagsIn,
    request: Request,
    application_id: str = Depends(get_application_id),
    p: Principal = Depends(current_principal),
    svc: ComponentService = Depends(_svc),
    actor: str = Depends(require_actor),
) -> ComponentTagsOut:
    """Label many components in one call (the list view's bulk action).

    Labels are the `tags:` list already shown on the cards; this endpoint is the only way to write
    them, because they are classification metadata rather than something git provides.

    Declared **before** `/{name}` on purpose: `tags` is a legal component name, and a static path
    must win over the parameterised one. Rejects the whole request on an invalid label (400) so a
    typo cannot leave half the selection labelled; a component that would exceed the limit or is
    being edited at the same time comes back in `skipped` instead.
    """
    check_app_admin(p, application_id)
    rate_limit_write(client_key(request))
    item = svc.add_tags(
        payload.names, add=payload.add, remove=payload.remove,
        actor=actor, request_id=_rid(request), client_ip=client_key(request),
    )
    _log.info("Component labels %s -> updated=%s unchanged=%s skipped=%s",
              payload.add or payload.remove, item.get("updated"), item.get("unchanged"),
              len(item.get("skipped") or []))
    return ComponentTagsOut(**item)


@router.get("/{name}", response_model=ComponentOut, summary="Component detail")
def get_component(
    name: str,
    svc: ComponentService = Depends(_svc),
) -> ComponentOut:
    item = svc.get(name)
    if not item:
        raise NotFound(f"Component not found: {name}")
    return ComponentOut(**item)


@router.put("/{name}", response_model=ComponentOut,
            summary="Update component metadata and template values")
def update_component(
    name: str,
    payload: ComponentUpdateIn,
    request: Request,
    application_id: str = Depends(get_application_id),
    p: Principal = Depends(current_principal),
    svc: ComponentService = Depends(_svc),
    actor: str = Depends(require_actor),
) -> ComponentOut:
    """Only the supplied fields change; omitted ones stay as they are (`null` = leave
    untouched, empty string = clear).

    `name` cannot be changed: it is the file name and the reference key in the release
    ledger, so renaming is really a different component and past releases would no longer
    match. To rename for real, create a new one and archive the old component (P1).
    """
    check_app_admin(p, application_id)
    rate_limit_write(client_key(request))
    item = svc.update(
        name,
        display=payload.display,
        description=payload.description,
        repo=payload.repo,
        owner=payload.owner,
        default_version=payload.default_version,
        build_file=payload.build_file,
        # "not mentioned" and "detach" must be distinguishable: "" detaches, absent leaves it
        template=(payload.template if "template" in payload.model_fields_set else UNSET),
        custom=payload.custom,
        actor=actor,
        request_id=_rid(request),
        client_ip=client_key(request),
        expected_mtime_ns=payload.expected_mtime_ns,
    )
    _log.info("Component %s metadata updated (changed=%s)", name, item.get("changed"))
    return ComponentOut(**item)


@router.delete("/{name}", response_model=ComponentDeleteOut,
               summary="Delete a component (admin; guarded by release history)")
def delete_component(
    name: str,
    request: Request,
    force: bool = Query(False, description="Delete even when releases still reference it"),
    application_id: str = Depends(get_application_id),
    p: Principal = Depends(current_principal),
    svc: ComponentService = Depends(_svc),
    actor: str = Depends(require_actor),
) -> ComponentDeleteOut:
    """Remove a component and its yml mirror.

    A component with release history is refused with 409 + the release count: the ledger would
    keep pointing at a name that no longer resolves. `force=true` is the explicit "yes, I know".
    """
    check_app_admin(p, application_id)
    rate_limit_write(client_key(request))
    item = svc.delete(
        name, force=force, actor=actor,
        request_id=_rid(request), client_ip=client_key(request),
    )
    _log.warning("Component %s deleted (forced=%s, releases=%s)",
                 name, item.get("forced"), item.get("releases"))
    return ComponentDeleteOut(**item)


@router.get("/{name}/yaml", summary="Export a component as component yml text",
            response_class=PlainTextResponse)
def export_component(
    name: str,
    svc: ComponentService = Depends(_svc),
) -> str:
    """The export half of "yml is a format": the same text the mirror would write.

    Useful for copying a component between applications or into a repository without
    touching the file system of the server.
    """
    return svc.export_yaml(name)


@router.get("/{name}/refs", response_model=ComponentRefsOut,
            summary="Live branches and tags of the component repo (on demand)")
def component_refs(
    name: str,
    refresh: bool = Query(False, description="Skip the 60-second cache and probe again"),
    svc: ComponentService = Depends(_svc),
) -> ComponentRefsOut:
    """Read repository refs live: default branch + tag list (semver descending).

    `ok=false` is not an exception but "could not read" (no repo configured / invalid URL
    / private repo without credentials / offline timeout); the frontend shows a hint
    instead of an error dialog.
    """
    return ComponentRefsOut(**svc.refs(name, refresh=refresh))


@router.get("/{name}/file-version", response_model=ComponentFileVersionOut,
            summary="Version read from the component's build file on a branch")
def component_file_version(
    name: str,
    branch: str = Query("", description="Branch to read the build file from"),
    svc: ComponentService = Depends(_svc),
) -> ComponentFileVersionOut:
    """Read `build_file` on the chosen branch and parse its version (pom.xml / package.json).

    `ok=false` is "could not read" (no repo / no build file / bad path / file missing on
    that branch / no version found); the release dialog falls back to the suggested version.
    """
    return ComponentFileVersionOut(**svc.file_version(name, branch=branch))


@router.put("/{name}/pipelines", response_model=ComponentPipelinesOut,
            summary="Update the workflows bound to a component")
def update_pipelines(
    name: str,
    payload: ComponentPipelinesIn,
    request: Request,
    application_id: str = Depends(get_application_id),
    p: Principal = Depends(current_principal),
    svc: ComponentService = Depends(_svc),
    actor: str = Depends(require_actor),
) -> ComponentPipelinesOut:
    """Replace the component's pipelines wholesale (rows, then the yml mirror).

    Only affects the **next release**: running runs and existing releases never read the
    component yml and are unaffected (a run only records the workflow name and path; the
    workflow has already been parsed into memory).
    """
    check_app_admin(p, application_id)
    rate_limit_write(client_key(request))
    item = svc.update_pipelines(
        name,
        [p.model_dump() for p in payload.pipelines],
        actor=actor,
        request_id=_rid(request),
        client_ip=client_key(request),
        expected_mtime_ns=payload.expected_mtime_ns,
    )
    _log.info("Component %s pipeline bindings updated: %s", name, item.get("path"))
    return ComponentPipelinesOut(**item)


@router.put("/{name}/default-pipeline", response_model=ComponentPipelinesOut,
            summary="Mark one binding as the default workflow")
def set_default_pipeline(
    name: str,
    payload: DefaultPipelineIn,
    request: Request,
    application_id: str = Depends(get_application_id),
    p: Principal = Depends(current_principal),
    svc: ComponentService = Depends(_svc),
    actor: str = Depends(require_actor),
) -> ComponentPipelinesOut:
    """Only flips the `default` flag, leaving other fields alone.

    A separate endpoint (instead of resending all pipelines from the frontend) because
    "set as default" in the release dialog is a small operation that should not overwrite
    params / display names someone just changed.
    `changed=false` means it was already the default, so nothing was written (mtime does
    not change either).
    """
    check_app_admin(p, application_id)
    rate_limit_write(client_key(request))
    item = svc.set_default_pipeline(
        name,
        pipeline_id=payload.id,
        pipeline=payload.pipeline,
        env=payload.env,
        actor=actor,
        request_id=_rid(request),
        client_ip=client_key(request),
        expected_mtime_ns=payload.expected_mtime_ns,
    )
    _log.info("Component %s default workflow -> %s (changed=%s)",
              name, payload.id or payload.pipeline or payload.env, item.get("changed"))
    return ComponentPipelinesOut(**item)


@router.get("/{name}/next-version", response_model=NextVersionOut,
            summary="Suggested version when creating a release")
def next_version(
    name: str,
    env: str = Query("", description="Environment, affects the current version value"),
    svc: ComponentService = Depends(_svc),
) -> NextVersionOut:
    hint = svc.version_hint(name, env)
    comp = svc.require(name)
    return NextVersionOut(
        component=name,
        env=hint["env"],
        current=hint["current"],
        next=hint["next"],
        default_version=hint["default_version"],
        pipelines=comp.get("pipelines") or [],
    )


# Columns of the bulk CSV export, in reading order. Nested values (labels, custom fields,
# pipeline bindings) are encoded as one cell each so the file stays one row per component.
_CSV_COLUMNS = (
    "name", "display", "description", "repo", "branch", "owner", "tags",
    "default_version", "last_version", "next_version", "build_file", "template",
    "custom", "pipelines", "last_release_status", "last_release_version",
    "last_release_env", "last_release_at",
)


def _csv_cell(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return str(value)


def _components_csv(items: List[Dict[str, Any]]) -> str:
    buf = io.StringIO(newline="")
    writer = csv.DictWriter(buf, fieldnames=list(_CSV_COLUMNS))
    writer.writeheader()
    for it in items:
        last = it.get("last_release") or {}
        tpl = it.get("template") or {}
        writer.writerow({
            "name": _csv_cell(it.get("name")),
            "display": _csv_cell(it.get("display")),
            "description": _csv_cell(it.get("description")),
            "repo": _csv_cell(it.get("repo")),
            "branch": _csv_cell(it.get("branch")),
            "owner": _csv_cell(it.get("owner")),
            "tags": "; ".join(str(t) for t in (it.get("tags") or [])),
            "default_version": _csv_cell(it.get("default_version")),
            "last_version": _csv_cell(it.get("last_version")),
            "next_version": _csv_cell(it.get("next_version")),
            "build_file": _csv_cell(it.get("build_file")),
            "template": _csv_cell(tpl.get("name") if isinstance(tpl, dict) else tpl),
            "custom": _csv_cell(it.get("custom") or {}),
            "pipelines": _csv_cell(it.get("pipelines") or []),
            "last_release_status": _csv_cell(last.get("status")),
            "last_release_version": _csv_cell(last.get("version")),
            "last_release_env": _csv_cell(last.get("env")),
            "last_release_at": _csv_cell(last.get("created_at")),
        })
    return buf.getvalue()
