"""Custom module routes: a read-only projection of single-file scripts in modules/.

Extension point: drop an `xxx.py` into `CLEARFLIGHT_MODULE_DIRS` (default `<project root>/modules`)
and workflows can use `module: xxx`; it shows up in the list automatically, no restart
needed (10s cache).

**System administrators only** (3.3.x). Modules are system-level code that whoever runs this
deployment drops into a directory -- the list exposes deployment layout (paths, source, docs) and
nothing on the page changes it. Everybody else uses them by name in a workflow and needs no page
for it; a workflow that calls a module is unaffected by this restriction, because the engine reads
the registry directly rather than through HTTP.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, Query

from ...core.config import Settings, get_settings
from ...core.logging import get_logger
from ...core.security import PathPolicy
from ...modules import (
    ModuleService,
    read_module_docs,
    read_module_source,
)
from ...services.errors import NotFound
from ..deps import require_system_admin
from ..schemas.modules import ModuleDetailOut, ModuleListOut, ModuleOut, ReloadOut

router = APIRouter(prefix="/modules", tags=["modules"])
_log = get_logger("clearflight.api.modules")

_SOURCE_LIMIT = 200_000


def _svc() -> ModuleService:
    return ModuleService()


@router.get("", response_model=ModuleListOut, summary="List custom modules")
def list_modules(
    refresh: bool = Query(False, description="Ignore the cache and rescan the directory"),
    svc: ModuleService = Depends(_svc),
    settings: Settings = Depends(get_settings),
    _=Depends(require_system_admin),
) -> ModuleListOut:
    items = [ModuleOut(**m) for m in svc.dicts(refresh=refresh, root=settings.root)]
    return ModuleListOut(
        items=items,
        total=len(items),
        module_dirs=[str(d) for d in settings.module_dirs],
    )


@router.post("/reload", response_model=ReloadOut,
             summary="Clear the module cache and rescan")
def reload_modules(svc: ModuleService = Depends(_svc),
                   _=Depends(require_system_admin)) -> ReloadOut:
    items = svc.dicts(refresh=True)
    return ReloadOut(reloaded=True, total=len(items))


@router.get("/{name}", response_model=ModuleDetailOut,
            summary="Module detail (with docs and source)")
def get_module(
    name: str,
    refresh: bool = Query(False),
    with_source: bool = Query(True, description="Whether to return the source code"),
    svc: ModuleService = Depends(_svc),
    settings: Settings = Depends(get_settings),
    _=Depends(require_system_admin),
) -> ModuleDetailOut:
    info = svc.get(name, refresh=refresh)
    if not info:
        raise NotFound(f"Module not found: {name}")

    # Module directories are already inside safe_roots; check again explicitly here
    # (so a changed config cannot read arbitrary files)
    policy = PathPolicy(settings)
    try:
        path = policy.within(info.path, must_exist=True, label="Module file")
    except Exception as exc:
        raise NotFound(f"Module file not readable: {name} ({exc})")

    docs = read_module_docs(path)
    out = ModuleDetailOut(**info.model_dump(), **docs)
    out.relative_path = _rel(str(path), str(settings.root))
    if with_source:
        src, truncated = read_module_source(path, limit=_SOURCE_LIMIT)
        out.source = src
        out.source_truncated = truncated
    return out


def _rel(path: str, base: str) -> str:
    from pathlib import Path

    try:
        return str(Path(path).resolve().relative_to(Path(base).resolve()))
    except (ValueError, OSError):
        return path
