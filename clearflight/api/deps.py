"""API dependencies: auth, rate limiting, service injection."""
from __future__ import annotations

from typing import TYPE_CHECKING, Annotated, List, Optional

if TYPE_CHECKING:
    from ..services.applications import ApplicationService

from fastapi import Depends, Header, Query, Request

from ..core.config import Settings, get_settings
from ..core.security import Principal, RateLimiter, SecurityError, check_token
from ..repositories import Repositories, get_repositories
from ..services.cleanup import CleanupService
from ..services.components import ComponentService
from ..services.errors import AppError, TooManyRequests
from ..services.releases import ReleaseService
from ..services.runs import RunService
from ..services.workflow_source import app_settings
from ..services.workflows import WorkflowService

# Rate limit for writes (120 per client per minute); reads are unlimited
_WRITE_LIMITER = RateLimiter(limit=120, window=60.0)
_RUN_LIMITER = RateLimiter(limit=30, window=60.0)
# Login has two rate limit layers:
#   IP level relaxed to 60/min - when a team shares one egress IP (or everything is
#     same-origin behind a proxy), 10/min would make people logging in at the same time
#     collide on 429;
#   IP+username tightened to 10/min - brute force against a single account is still blocked.
_LOGIN_LIMITER = RateLimiter(limit=60, window=60.0)
_LOGIN_USER_LIMITER = RateLimiter(limit=10, window=60.0)

#: Every limiter in the process. `sweep_rate_limiters()` walks this so a long-lived service
#: does not accumulate one bucket per client key it has ever seen (a slow memory leak).
_ALL_LIMITERS = (_WRITE_LIMITER, _RUN_LIMITER, _LOGIN_LIMITER, _LOGIN_USER_LIMITER)


def sweep_rate_limiters(max_idle: float = 600.0) -> int:
    """Drop long-idle rate-limit buckets. Called periodically by the run scheduler."""
    return sum(limiter.sweep(max_idle) for limiter in _ALL_LIMITERS)


def get_s() -> Settings:
    return get_settings()


def get_repo() -> Repositories:
    return get_repositories()


def get_application_id(
    request: Request,
    x_application_id: Annotated[Optional[str], Header()] = None,
    application_id_query: Annotated[Optional[str], Query()] = None,
) -> str:
    """Current application: authoritative from the middleware-validated request.state
    (anti-spoofing); header / query are only fallbacks for direct calls and tests."""
    state_id = str(getattr(request.state, "application_id", "") or "") if request else ""
    return (state_id or (x_application_id or application_id_query or "")).strip() or "default"


def get_application_service() -> "ApplicationService":
    from ..services.applications import ApplicationService
    return ApplicationService()


def get_run_service(repos: Annotated[Repositories, Depends(get_repo)],
                    application_id: Annotated[str, Depends(get_application_id)]) -> RunService:
    return RunService(repos, application_id=application_id)


def get_workflow_service(repos: Annotated[Repositories, Depends(get_repo)],
                         application_id: Annotated[str, Depends(get_application_id)]) -> WorkflowService:
    return WorkflowService(app_settings(get_settings(), application_id, repos))


def get_cleanup_service(repos: Annotated[Repositories, Depends(get_repo)]) -> CleanupService:
    return CleanupService(repos)


def get_component_service(repos: Annotated[Repositories, Depends(get_repo)],
                          application_id: Annotated[str, Depends(get_application_id)]) -> ComponentService:
    return ComponentService(repos=repos, application_id=application_id)


def get_release_service(repos: Annotated[Repositories, Depends(get_repo)],
                        application_id: Annotated[str, Depends(get_application_id)]) -> ReleaseService:
    return ReleaseService(repos=repos, application_id=application_id)


def client_key(request: Request) -> str:
    """Client identifier used for rate limiting / audit.

    Behind a reverse proxy `request.client.host` is always the proxy address (127.0.0.1)
    and every user shares the same bucket. With `CLEARFLIGHT_TRUST_PROXY` enabled, take the first
    hop of X-Forwarded-For - the original client written by the proxy; later hops are not
    trustworthy.

    Off by default: without a trusted proxy anyone can forge XFF, and blindly trusting it
    effectively disables rate limiting.
    """
    if get_settings().trust_proxy:
        xff = (request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
        if xff:
            return xff
    if request.client and request.client.host:
        return request.client.host
    return "unknown"


def current_principal(request: Request) -> "Principal":
    """Identity resolved by the middleware. The middleware sets it for every /api/**,
    so this is only a fallback."""
    p = getattr(request.state, "principal", None)
    if p is None:
        raise AppError("Please sign in first", code="unauthorized", status=401)
    return p


def check_app_admin(p: "Principal", app_id: str, current_app: str = "") -> None:
    """Require being an administrator of an application.

    - Operator token / system administrator / zero-config anonymous (empty DB): pass
      across applications - they are "owners without an identity", and demanding
      membership when the DB has no users at all would make it impossible to configure
      even the first application
    - Logged-in users: only the role of that application in the member table counts

    The one exception is **access secret rotation**: that endpoint does its own stricter
    check (see the applications router), because the secret is admission control and
    changing it across applications would bypass the tenant boundary.

    A plain function instead of Depends: the application id comes from a path parameter,
    each route knows what it is called, and passing it explicitly beats making FastAPI
    guess parameter names.
    """
    if p.skips_tenant:
        return
    if p.app_roles.get(app_id) == "admin":
        return
    from ..services.errors import Forbidden

    raise Forbidden("Only an administrator of this application can perform this action",
                    details={"application_id": app_id, "role": p.app_roles.get(app_id, "")})


def check_app_member(p: "Principal", app_id: str) -> None:
    """Require being *any* member of an application (read-only resources).

    The middleware already rejects a mismatched X-Application-ID, but a path parameter can
    name a different application -- role lists, for instance, expose role names and member
    counts, which is exactly the information needed to scope a social-engineering attempt.
    """
    if p.skips_tenant or p.app_roles.get(app_id):
        return
    from ..services.errors import Forbidden

    raise Forbidden(f"You are not a member of application {app_id}")


def require_system_admin(p: "Principal" = Depends(current_principal)) -> "Principal":
    """System-level resources: control templates, cross-application compliance overview.

    Three identities pass: users with `is_system_admin=1`, operator tokens, and anonymous
    on an empty DB.
    Application admins do **not** pass - administering one application does not mean
    writing controls on behalf of every team.
    """
    if p.is_operator or p.is_system_admin:
        return p
    from ..services.errors import Forbidden

    raise Forbidden("System administrator privileges required",
                    details={"required": "system_admin"})


def check_step_roles(p: "Principal", app_id: str, required: List[str],
                     stage: str = "", step: str = "") -> None:
    """Role check for step approval gates.

    - Empty `required`: any application member may pass (the default, as before)
    - Matching any one role is enough; **application and system administrators always
      pass** - otherwise the last admin changing teams would deadlock the workflow, and
      "procedurally correct but nobody can approve" is more dangerous than being lenient
    """
    if not required:
        return
    if p.is_operator or getattr(p, "is_system_admin", False):
        return
    if p.app_roles.get(app_id) == "admin":
        return

    from ..repositories import get_repositories
    from ..services.errors import Forbidden
    from ..services.roles import RoleService

    mine = set(RoleService(get_repositories(), app_id).roles_of(p.user_id))
    if not (set(required) & mine):
        who = f"{stage}/{step}" if stage or step else ""
        raise Forbidden(
            f"Role {' / '.join(required)} required to operate {who}".strip(),
            details={"required": list(required), "yours": sorted(mine),
                     "stage": stage, "step": step})


def require_admin_any_app(p: "Principal" = Depends(current_principal)) -> "Principal":
    """Cross-application operator view: an admin of any application, or a cross-tenant
    channel.

    Use only for reads such as "who can be invited" that involve **no system-level
    configuration**. System-level resources (control templates, global cleanup) always use
    `require_system_admin`.

    Machine credentials are excluded even though a client token carries `admin` for its own
    application (BB-216-01): it is scoped to one application on purpose, and everything
    behind this dependency is *cross-application* data. `GET /users` used to answer 200 with
    every account on the platform -- including people who were never members of that
    application -- while a human `developer` got 403 for the same URL.
    """
    from ..services.errors import Forbidden

    if p.source == "client":
        raise Forbidden("Application tokens cannot read cross-application data",
                        details={"required": "user_session", "channel": "client_token"})
    if p.skips_tenant or "admin" in p.app_roles.values():
        return p

    raise Forbidden("Administrator privileges required")


def require_perm(perm: str):
    """Dependency factory: `Depends(require_perm('system.cleanup'))`."""
    def _dep(p: "Principal" = Depends(current_principal)) -> "Principal":
        from ..services.users import require_perm as _check

        _check(p.role, perm)
        return p
    return _dep


def rate_limit_login(key: str, username: str = "") -> None:
    """Login / registration rate limiting: first by IP (coarse), then IP+username (fine).

    Both layers must pass. Usernames are lowercased so Alice / alice do not get separate
    buckets.
    """
    try:
        _LOGIN_LIMITER.enforce(key)
        if username:
            _LOGIN_USER_LIMITER.enforce(f"{key}|{username.strip().lower()}")
    except SecurityError as exc:
        raise TooManyRequests(str(exc)) from exc


def actor(authorization: Annotated[Optional[str], Header()] = None) -> str:
    """Authentication: allow through when no token is configured."""
    try:
        return check_token(authorization)
    except SecurityError as exc:
        from ..services.errors import AppError

        raise AppError(str(exc), code=exc.code, status=exc.status) from exc


def require_actor(request: Request,
                  authorization: Annotated[Optional[str], Header()] = None) -> str:
    """Actor name for audit.

    Prefer the logged-in username resolved by the middleware - previously this always
    returned `token` / `anonymous`, so the audit trail could not tell who did it. Fall
    back to the old logic when there is no principal (direct calls in tests, etc.).
    """
    p = getattr(request.state, "principal", None)
    if p is not None:
        return p.username
    return actor(authorization)


def require_principal(request: Request,
                      authorization: Annotated[Optional[str], Header()] = None
                      ) -> Principal:
    """Full identity of the current request (including user_id / source).

    `require_actor` only gives a name - enough for audit, but not for writing user info
    into the run context: `user_id` / `user_source` must come from the principal. When
    there is no principal (no middleware / direct calls in tests), reconstruct one from
    token / anonymous to match the old behaviour.
    """
    p = getattr(request.state, "principal", None)
    if p is not None:
        return p
    name = actor(authorization)
    source = "token" if name == "token" else "anonymous"
    return Principal(name, source=source, authenticated=(source == "token"))


def rate_limit_write(key: str) -> None:
    try:
        _WRITE_LIMITER.enforce(key)
    except SecurityError as exc:
        raise TooManyRequests(str(exc)) from exc


def rate_limit_run(key: str) -> None:
    try:
        _RUN_LIMITER.enforce(key)
    except SecurityError as exc:
        raise TooManyRequests(str(exc)) from exc


def limiter_stats() -> dict:
    """Rough watermarks of the rate limiters (for the operations page)."""
    return {
        "write_limit": _WRITE_LIMITER.limit,
        "write_window_seconds": _WRITE_LIMITER.window,
        "run_limit": _RUN_LIMITER.limit,
        "run_window_seconds": _RUN_LIMITER.window,
    }
