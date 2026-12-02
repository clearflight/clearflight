"""System / operations routes: health, readiness, info, metrics, audit, cleanup, events."""
from __future__ import annotations

import os
import platform
from typing import Any, Dict

import psycopg

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import PlainTextResponse

from ... import __version__
from ...core import client_token
from ...core.config import Settings, get_settings
from ...core.db import DatabaseError, db_stats, schema_version
from ...core.security import Principal
from ...core.logging import get_logger
from ...core.metrics import prometheus_text, snapshot
from ...engine import get_engine
from ...events import new_queue, queue_stats
from ...repositories import Repositories, get_repositories
from ...services.cleanup import CleanupService, get_cleanup_worker
from ...services.credentials import CredentialService
from ..deps import (client_key, current_principal, get_application_id,
                    rate_limit_write, require_actor, require_system_admin)
from ..schemas.common import AuditOut, Ok
from ..schemas.system import (BackendOut, HealthOut, ReadyOut, SystemInfoOut,
                              SystemInventoryOut)
from ..sse import stream as sse_stream

router = APIRouter(prefix="/system", tags=["system"])
_log = get_logger("clearflight.api.system")

APP_VERSION = __version__


@router.get("/health", response_model=HealthOut, summary="Liveness probe")
def health(repos: Repositories = Depends(get_repositories)) -> HealthOut:
    from ...core import crypto

    stats = db_stats(repos.pool)
    # Anonymous probe: report *whether* encryption works, never the key fingerprint. key_id is a
    # plain hash of the passphrase (BB-13 observation), so publishing it here hands an offline
    # cracking oracle to anyone who can reach /system/health. Authenticated
    # GET /credentials/status still returns it for troubleshooting.
    crypto_state = crypto.status()
    crypto_state.pop("key_id", None)
    crypto_state.pop("key_source", None)
    return HealthOut(status="ok", version=APP_VERSION,
                     uptime_seconds=snapshot()["uptime_seconds"],
                     schema_version=stats.get("schema_version"),
                     crypto=crypto_state)


@router.get("/ready", response_model=ReadyOut, summary="Readiness probe")
def ready(repos: Repositories = Depends(get_repositories)) -> ReadyOut:
    """Answer one question: can this instance serve traffic?

    It is an anonymous probe, so it reports *state*, never inventory: how many users, runs and
    audit rows exist is business data (and a useful reconnaissance hint), and belongs on the
    authenticated /system/info.
    """
    checks: Dict[str, Any] = {}
    try:
        with repos.pool.acquire() as conn:
            conn.execute("SELECT 1").fetchone()
        checks["database"] = "ok"
    except (DatabaseError, psycopg.Error) as exc:
        checks["database"] = f"error: {exc}"
    try:
        checks["schema_version"] = db_stats(repos.pool).get("schema_version")
    except Exception as exc:
        checks["schema"] = f"error: {exc}"
    settings = get_settings()
    checks["writable"] = os.access(str(settings.data_dir), os.W_OK)
    # The zero-config decision depends on it: with users login is required, without users
    # anonymous is allowed - visible at a glance while troubleshooting
    checks["auth_required"] = bool(settings.auth_token)
    checks["backend"] = get_engine()._effective_backend()
    return ReadyOut(ready=all(v == "ok" or k in ("schema_version", "writable", "backend",
                                                 "auth_required")
                              for k, v in checks.items()),
                    checks=checks)


#: The only keys of `Settings.public_dict()` a caller who is not an administrator needs: the
#: configured backend, whether a login is required, and whether secrets can be stored.
_HANDSHAKE_SETTINGS = ("backend", "auth_required", "credential_secret_configured")
#: Likewise for the backend block.
_HANDSHAKE_BACKEND = ("mode", "effective")


def _handshake_settings(settings: Settings) -> Dict[str, Any]:
    """The `settings` half of the handshake: the allow-list plus facts derived per request.

    `client_token_key_source` (`env` / `file` / `generated`) answers the one question behind
    "replica A's token is rejected by replica B": are they signing with the same key? It is
    derived here rather than in `Settings.public_dict()` because `core.config` must not import
    `core.client_token`, and it is not a secret -- the key itself never leaves the process.
    """
    data = {k: v for k, v in settings.public_dict().items() if k in _HANDSHAKE_SETTINGS}
    data["client_token_key_source"] = client_token.key_source()
    return data


@router.get("/info", response_model=SystemInfoOut, summary="Service handshake")
def info(repos: Repositories = Depends(get_repositories),
         settings: Settings = Depends(get_settings)) -> SystemInfoOut:
    """The handshake the shell makes on boot: build, backend, credential writability.

    **One shape for every caller, and a shape that is not a role check.** The previous
    version decided inside an `if` how much of the payload to keep, so `settings` was
    trimmed while `backend` -- ansible version, the local module list -- went out whole:
    a field added to either half silently landed on the wrong side of the line
    (black-box DEF-008). Here there is no branch to add a field to. Deployment inventory
    lives on `/system/inventory`, which is 403 for everyone but a system administrator,
    so a new inventory field is closed by the URL it is put on rather than by someone
    remembering to extend a filter.

    What stays: `version` and `backend.effective` (the top bar prints the backend and a
    failing run report needs the build), `auth_required`,
    `credential_secret_configured` and `client_token_key_source` (the login flow depends on
    them, and the last one is how an operator sees that two replicas are signing with
    different keys), `schema_version`
    (`/system/health` serves it anonymously anyway), and `enabled` / `writable` for
    credentials, which answer "can I save a secret here". The shell calls this on every
    boot for `state.system`, so it cannot answer 403.
    """
    crypto = CredentialService(repos).status()
    backend = BackendOut(**get_engine().backend_info()).model_dump()
    return SystemInfoOut(
        service={"name": "clearflight", "version": APP_VERSION},
        settings=_handshake_settings(settings),
        backend={k: v for k, v in backend.items() if k in _HANDSHAKE_BACKEND},
        database={"schema_version": schema_version(repos.pool)},
        credentials={"enabled": bool(crypto.get("enabled")),
                     "writable": bool(crypto.get("writable")),
                     "reason": crypto.get("reason", "")},
    )


@router.get("/tools", summary="Executables a step can name in the workflow's `tools:` block")
def tools(settings: Settings = Depends(get_settings),
          _: Principal = Depends(require_actor)) -> Dict[str, Any]:
    """What to write in `tools:` -- absolute path and version, for this runner.

    The question this answers is practical: a workflow author needs `npm: /usr/local/node20/bin/npm`,
    and there are three plausible directories plus a version manager's shadow tree. Guessing
    wrong is not a syntax error, it is a `command not found` in stage four.

    Each entry is resolved as the **step user**, not as the service: a tool under a 0700 home
    is executable by root and invisible to the run, and a list that recommends it would be
    worse than no list. Entries the step user cannot run carry `runnable: false` and the
    reason.

    Authenticated but not administrator-only: it is read-only host inventory (paths and
    versions), and the people who write workflows are the people who need it. The probe is
    cached for a minute in `toolchain`.
    """
    from ...core import toolchain

    return {"directories": toolchain.search_dirs(),
            "tools": toolchain.probe(with_versions=True,
                                     run_user=settings.effective_run_user)}


@router.get("/inventory", response_model=SystemInventoryOut,
            summary="Deployment inventory (system administrator)")
def inventory(repos: Repositories = Depends(get_repositories),
              settings: Settings = Depends(get_settings),
              _: Principal = Depends(require_system_admin)) -> SystemInventoryOut:
    """Everything the Operations page draws that is about the deployment, not about a run.

    Runtime configuration (absolute paths, the config file and its mode), row counts, the
    connection pool and its redacted DSN, PID, Python and platform versions, the ansible
    version and local module list, and the encryption key id. Individually mundane,
    together a map of the deployment -- and `key_id` is a plain hash of the passphrase, so
    publishing it hands out an offline cracking oracle.

    This is the same data the old `/system/info` gave an administrator, moved rather than
    filtered: `require_system_admin` answers 403 for anyone else, and the Operations page
    draws only the audit card for them (black-box DEF-008 / DEF-009).
    """
    return SystemInventoryOut(
        service={
            "name": "clearflight",
            "version": APP_VERSION,
            "python": platform.python_version(),
            "platform": platform.platform(),
            "pid": os.getpid(),
        },
        settings=settings.public_dict(),
        backend=BackendOut(**get_engine().backend_info()).model_dump(),
        database={**db_stats(repos.pool), "pool": repos.pool.stats()},
        credentials=CredentialService(repos).status(),
    )


@router.get("/metrics", summary="Runtime metrics (JSON / Prometheus)")
def metrics(format: str = Query("json"),
            _: Principal = Depends(require_system_admin)) -> Any:
    """HTTP counters and histograms, per route and status.

    The histogram labels spell out the route table and the request rate, which is
    operational topology rather than run data -- `require_system_admin`, like the
    rest of the platform view (black-box DEF-009).
    """
    if str(format).lower() in ("prometheus", "txt", "text"):
        return PlainTextResponse(prometheus_text())
    return snapshot()


@router.get("/audit", summary="Audit log")
def audit(
    limit: int = Query(50, ge=1, le=200),
    before: int = Query(0, description="id of the last record on the previous page"),
    action: str = Query(""),
    outcome: str = Query(""),
    actor: str = Query(""),
    target_id: str = Query(""),
    repos: Repositories = Depends(get_repositories),
    _actor: str = Depends(require_actor),
    p: Principal = Depends(current_principal),
    application_id: str = Depends(get_application_id),
) -> Dict[str, Any]:
    """Audit stream: by default only the **current application**'s.

    Previously this neither checked permissions nor filtered by application, so any
    ordinary member could browse the whole platform's audit trail (who did what, when and
    to which application), while audit details recorded the URL query verbatim - a tenant
    access secret passed via the `?application_secret=` fallback went into details in
    plaintext. Together that was "secret plaintext persisted + readable by anyone"
    (Phase-3 review issue 3/4).

    Only cross-tenant channels (operator token / system administrator) get everything -
    the same rule as `skips_tenant`.
    """
    page = repos.audit.page(
        limit=limit, before_id=before or None, action=action or None,
        outcome=outcome or None, actor=actor or None,
        target_id=target_id or None,
        application_id=None if p.skips_tenant else application_id,
    )
    return {"items": [AuditOut(**it).model_dump() for it in page["items"]],
            "has_more": page["has_more"], "next_cursor": page["next_cursor"]}


@router.post("/cleanup", summary="Run the retention policy cleanup once")
def cleanup(
    dry_run: bool = Query(True, description="true returns the plan only, no deletion"),
    request: Request = None,
    repos: Repositories = Depends(get_repositories),
    actor: str = Depends(require_actor),
    _: Principal = Depends(require_system_admin),
) -> Dict[str, Any]:
    if request is not None and not dry_run:
        rate_limit_write(client_key(request))
    svc = CleanupService(repos)
    result = svc.run(dry_run=dry_run)
    if not dry_run:
        repos.audit.record(action="system.cleanup.manual", actor=actor,
                           details={"deleted": len(result["deleted"])})
    return result


@router.get("/cleanup/status", summary="Cleanup worker status and plan")
def cleanup_status(repos: Repositories = Depends(get_repositories),
                   _: Principal = Depends(require_system_admin)) -> Dict[str, Any]:
    """Retention worker state and what it would delete.

    Names the run ids marked for deletion and the worker's cadence: platform operations,
    administrator only (black-box DEF-009).
    """
    worker = get_cleanup_worker()
    svc = CleanupService(repos)
    plan = svc.plan()
    return {
        "worker": worker.status() if worker else {"enabled": False},
        "plan": {"count": len(plan["targets"]), "cutoff": plan["cutoff"],
                 "by_age": len(plan["by_age"]), "by_count": len(plan["by_count"]),
                 "ids": plan["targets"][:50]},
    }


@router.post("/db/maintain", response_model=Ok, summary="VACUUM ANALYZE")
def maintain(repos: Repositories = Depends(get_repositories),
             actor: str = Depends(require_actor),
             _: Principal = Depends(require_system_admin)) -> Ok:
    """Reclaim space and refresh planner statistics.

    Replaces the SQLite WAL checkpoint: PostgreSQL has no WAL file to truncate, and `VACUUM
    (ANALYZE)` is the operation operators actually reach for when the database has been
    deleting rows for a while.
    """
    repos.pool.maintain()
    return Ok(message="VACUUM ANALYZE executed")


# ---------------------------------------------------------------- global event stream


@router.get("/events", summary="Global live events (SSE)",
            responses={200: {"content": {"text/event-stream": {}}}})
async def all_events(request: Request,
                     p: Principal = Depends(current_principal),
                     application_id: str = Depends(get_application_id)):
    """Live refresh stream for list pages. **Only your own application's events.**

    The old implementation used `new_queue(None)`: it subscribed to every queue and
    `publish` delivered indiscriminately, so any member subscribing once saw run events of
    all tenants (including log lines) (Phase-3 review issue 5).
    Now subscriptions are per application, and only cross-tenant channels get an
    unrestricted queue.
    """
    scope_app = None if p.skips_tenant else application_id
    q = new_queue(None, scope_app or None)
    # A reconnect replays what it missed (Last-Event-ID), scoped to the same application
    return sse_stream(request, q, application_id=scope_app or None)


@router.get("/events/stats", summary="SSE queue watermarks")
def events_stats(_: Principal = Depends(require_system_admin)) -> Dict[str, Any]:
    """Subscriber counts per run: the platform's live-event load, not a run's data."""
    return queue_stats()
