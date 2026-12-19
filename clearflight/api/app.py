"""FastAPI application factory: lifespan, middleware, errors, routes, static assets."""
from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from .. import __version__
from ..core.config import Settings, get_settings
from ..core.logging import (begin_request_flags, bind, configure_logging, get_logger,
                            new_request_id, semantic_audit_recorded, unbind)
from ..core.metrics import incr, observe
from ..core.security import (Principal, SecurityError,
                             check_app_secret)
from ..engine import get_engine, reset_engine
from ..events import bind_loop
from ..repositories import bootstrap, get_pool, reset_repositories
from ..services.cleanup import start_cleanup_worker
from ..services.schedules import start_schedule_worker, stop_schedule_worker
from ..services.runs import reap_stale_runs
from ..services.uid_reconcile import (start_uid_reconcile_worker,
                                      stop_uid_reconcile_worker)
from .errors import error_payload, install_exception_handlers
from .routers import applications as applications_router
from .routers import clients as clients_router
from .routers import roles as roles_router
from .routers import schedules as schedules_router
from .routers import components as components_router
from .routers import component_templates as component_templates_router
from .routers import control as control_router
from .routers import credentials as credentials_router
from .routers import my_credentials as my_credentials_router
from .routers import modules as modules_router
from .routers import ledger_templates as ledger_templates_router
from .routers import releases as releases_router
from .routers import runs as runs_router
from .routers import system as system_router
from .cookies import CSRF_COOKIE, SESSION_COOKIE
from .routers import users as users_router
from .routers import workflows as workflows_router

_log = get_logger("clearflight.api")
API_PREFIX = "/api/v1"

#: Non-simple header the SPA sends on every write. A cross-site form cannot set it, and a
#: cross-origin fetch would need a preflight this server never grants, so it closes the CSRF
#: hole that cookie auth would otherwise open.
CSRF_HEADER = "x-clearflight-csrf"

SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


class IdentityUnavailable(RuntimeError):
    """The identity store cannot be read, so "are there any users?" has no answer.

    This is deliberately **not** the same as "there are no users": the zero-config
    anonymous admin exists for a genuinely empty database (local/POC installs), and
    granting it on a failed read would hand cross-tenant admin access to any
    unauthenticated caller during a lock timeout / I/O error (2.9.3 review 🔴1).
    """


def _is_our_token(token: str) -> bool:
    """Whether a Bearer value is shaped like one of ours (session token or `cfc1.` client token).

    This decides whether a rejected credential is final. A gateway that injects its own JWT must
    not stop a browser from being recognised by its cookie, but a revoked client token must not
    quietly slide into "whoever this browser is logged in as" -- that would swap the actor
    behind the caller's back.
    """
    token = (token or "").strip()
    if token.startswith("cfc1."):
        return True
    return bool(re.fullmatch(r"[A-Za-z0-9_-]{40,64}", token))


AUDITED_METHODS = {"POST", "PUT", "PATCH", "DELETE"}

#: Query keys whose values must be erased before being written to the audit details.
#: These values already travel via query fallback (SSE / downloads cannot carry custom
#: headers): the tenant access secret `?application_secret=` and the session token
#: `?session=`. Copying them verbatim into the audit table is like leaving a copy of the
#: key in a place anyone can read (Phase-3 review issue 4).
_QUERY_SECRET_KEYS = frozenset({
    "session", "token", "access_token", "refresh_token", "authorization",
    "application_secret", "secret", "password", "client_secret", "api_key", "apikey",
})


def _safe_query(request: Request) -> str:
    """Serialize the query string for audit: sensitive keys keep only their name."""
    try:
        parts = [
            f"{k}=***" if k.lower() in _QUERY_SECRET_KEYS else f"{k}={v}"
            for k, v in request.query_params.multi_items()
        ]
    except Exception:      # pragma: no cover - query parsing errors must not affect requests
        return ""
    return ("&".join(parts))[:500]


# ---------------------------------------------------------------- middleware


class RequestContextMiddleware:
    """Pure ASGI middleware: auth, request_id, access log, latency metrics, write audit."""

    # Probes, login and static assets skip auth; every other /api/* requires identity
    AUTH_EXEMPT = ("/api/v1/system/health", "/api/v1/system/ready", "/api/v1/ping",
                   "/api/v1/auth/login", "/api/v1/auth/register",
                   # The token exchange entry point itself cannot require a token
                   "/api/v1/auth/client-token")

    def __init__(self, app, settings: Settings):
        self.app = app
        self.settings = settings

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request = Request(scope, receive=receive)
        rid = request.headers.get("x-request-id") or new_request_id()
        tokens = bind(request_id=rid)
        setattr(request.state, "request_id", rid)
        # Whether a handler already described this request in the audit log. Request-scoped, so a
        # client that reuses its own X-Request-Id cannot suppress another request's fallback row
        # (2.9.3 review 🟡9).
        begin_request_flags()
        # Multi-tenant: resolve the current application (defaults to "default")
        app_id = (request.headers.get("x-application-id")
                  or request.query_params.get("application_id")
                  or "default").strip() or "default"
        setattr(request.state, "application_id", app_id)
        started = time.time()

        async def send_with_header(message):
            if message["type"] == "http.response.start":
                headers = message.setdefault("headers", [])
                headers.append((b"x-request-id", rid.encode("utf-8")))
                headers.append((b"x-clearflight-version", __version__.encode("utf-8")))
                # Clickjacking and MIME sniffing: two headers, no behaviour change.
                #
                # The CSP carries only directives that do not touch scripts or styles (the SPA
                # relies on inline ones), so it cannot break the UI: no third-party frame may
                # embed this app, no <base> hijack, no plugin objects, and forms may only post
                # back here. `frame-ancestors` also survives proxies that strip
                # X-Frame-Options -- which is what the hosted deployment was doing (A7).
                #
                # The value goes through `csp_frame_ancestors`, which drops wildcards: the
                # 2.3.0 deployment carried `'self' *` from an environment variable, and `*`
                # silently cancelled the `'self'` in front of it (A7, 2.3.0 retest).
                sanitize = getattr(self.settings, "csp_frame_ancestors", None)
                ancestors = sanitize() if callable(sanitize) else (
                    getattr(self.settings, "frame_ancestors", "") or "'self'")
                headers.append((b"content-security-policy", (
                    f"frame-ancestors {ancestors}; base-uri 'self'; "
                    "object-src 'none'; form-action 'self'").encode("utf-8")))
                headers.append((b"x-content-type-options", b"nosniff"))
                headers.append((b"x-frame-options", b"SAMEORIGIN"))
                headers.append((b"referrer-policy", b"same-origin"))
                # HSTS only over https: a local HTTP deployment must not be told by its own
                # browser to refuse HTTP forever.
                if scope.get("scheme") == "https":
                    headers.append((b"strict-transport-security",
                                    b"max-age=31536000; includeSubDomains"))
                headers.append((b"cross-origin-opener-policy", b"same-origin"))
                headers.append((b"cross-origin-resource-policy", b"same-origin"))
                headers.append((b"permissions-policy",
                                b"camera=(), microphone=(), geolocation=()"))
                if scope["path"].startswith(API_PREFIX):
                    # API answers are per-identity: never let a browser or an intermediary
                    # replay them. Without this a 401 fetched before signing in gets cached and
                    # replayed after a successful login, which the UI can only render as
                    # "session expired" -- seen on a phone behind a caching proxy.
                    headers.append((b"cache-control", b"no-store, no-cache, must-revalidate"))
                    headers.append((b"pragma", b"no-cache"))
                    headers.append((b"vary", b"authorization, application-id"))
            await send(message)

        status_holder = {"code": 200}

        async def _send(message):
            if message["type"] == "http.response.start":
                status_holder["code"] = message["status"]
            await send_with_header(message)

        # Identity: operator token (CLEARFLIGHT_AUTH_TOKEN) or user session. If neither is present
        # and the database has no users, keep the zero-config anonymous admin (local/POC
        # deployments are not blocked by a login page).
        if self._needs_auth(request.url.path):
            # A fronting gateway may own the Authorization header: it authenticates the caller
            # itself and replaces the value with its own token (measured: a 379-char JWT where
            # the browser sent a 43-char session token). So gathering one header is not enough,
            # and "Authorization wins" is wrong -- every channel is tried, in this order:
            #
            #   1. X-ClearFlight-Token -- the same session token on a header no proxy claims
            #   2. ?session=   -- the only channel EventSource / <a download> can use
            #   3. Authorization -- plain clients, curl, and gateways that pass it through
            # One channel per client kind:
            #   browser  -> clearflight_session cookie (HttpOnly; the page cannot read it)
            #   machine  -> Authorization: Bearer (application client tokens, CLEARFLIGHT_AUTH_TOKEN)
            # X-ClearFlight-Token stays as a compatibility channel: a fronting gateway may overwrite
            # Authorization with its own token (measured in production: 379-char JWT).
            cookie_token = (request.cookies.get(SESSION_COOKIE) or "").strip()
            alt = (request.headers.get("x-clearflight-token") or "").strip()
            authz = request.headers.get("authorization")

            # Explicit credentials are tried before the ambient one: a caller that sends a
            # token means that token, and only falls back to the browser session when it does
            # not resolve (a fronting gateway overwrites Authorization with its own JWT).
            candidates: List[tuple] = []
            if alt:
                candidates.append((f"Bearer {alt}", False))
            if authz:
                candidates.append((authz, False))
            if cookie_token:
                candidates.append((f"Bearer {cookie_token}", True))

            who = None
            from_cookie = False
            # No channel at all still goes through resolution once: that is how the
            # zero-config anonymous admin (empty user table) is recognised.
            for candidate, is_cookie in (candidates or [(None, False)]):
                try:
                    who = self._resolve_identity(candidate)
                except IdentityUnavailable as exc:
                    # Fail closed. Continuing would either grant the anonymous admin or
                    # answer 401 ("sign in") to a deployment whose login is also broken.
                    _log.error("503 identity unavailable: %s %s (%s)",
                               request.method, request.url.path, exc)
                    unbind(tokens)
                    status_holder["code"] = 503
                    resp = JSONResponse(
                        status_code=503,
                        content=error_payload(
                            "identity_unavailable",
                            "The identity store could not be read; refusing to fall back to "
                            "the zero-config anonymous administrator",
                            request_id=rid))
                    await resp(scope, receive, _send)
                    return
                if who is not None:
                    from_cookie = is_cookie
                    if who.source == "session":
                        # Remember **which** credential authenticated this request. Logout must
                        # revoke that exact session; re-reading `Authorization` means revoking
                        # whatever the gateway rewrote it into (BB-14: logout was a no-op).
                        setattr(request.state, "session_token",
                                (candidate or "").partition(" ")[2].strip())
                    break
                # A credential of our own shape that does not resolve is an answer, not a
                # reason to try the next channel: revoked / expired / wrong token means 401.
                if not is_cookie and _is_our_token((candidate or "").partition(" ")[2]):
                    break

            # CSRF: a cookie rides along automatically, so a write needs proof that the page
            # itself issued it. Two accepted proofs:
            #
            #   1. `X-ClearFlight-CSRF` equals the `clearflight_csrf` cookie (double submit). The cookie is
            #      readable by our own script, unreadable by another site, and changes with
            #      every session -- a leaked value is useless on someone else's session.
            #   2. The historical constant `1`, kept for machine clients and existing
            #      integrations until they move over (`security.csrf_legacy_constant`).
            #      It still blocks cross-site form posts: an attacker cannot set a custom
            #      header at all, and a cross-origin fetch would need a preflight we refuse.
            if (who is not None and from_cookie and request.method not in SAFE_METHODS
                    and not self._csrf_ok(request)):
                unbind(tokens)
                status_holder["code"] = 403
                resp = JSONResponse(
                    status_code=403,
                    content=error_payload("csrf_required",
                                          "Missing or mismatched X-ClearFlight-CSRF header on a "
                                          "cookie-authenticated write",
                                          request_id=rid))
                await resp(scope, receive, _send)
                return
            if who is None:
                # 401 without a reason is the hardest class of bug to diagnose from outside:
                # say which channels were present, never the token itself.
                _log.warning("401 no identity: %s %s (cookie=%s, x-clearflight-token=%s, authorization=%s)",
                             request.method, request.url.path,
                             "yes" if cookie_token else "no",
                             "yes" if alt else "no",
                             "yes" if authz else "no")
                unbind(tokens)
                status_holder["code"] = 401
                # Name the accepted channels in the body. "Please sign in first" alone
                # could not distinguish "you sent nothing", "your token expired" and
                # "a fronting gateway replaced your Authorization header" -- the last one
                # is exactly what made BB-215-01 look like a broken feature instead of a
                # deployment constraint.
                channels = {"cookie": bool(cookie_token),
                            "x_clearflight_token": bool(alt),
                            "authorization": bool(authz)}
                hint = ("Callers authenticate with the session cookie (browser) or a client "
                        "token (machine). Send the token as 'X-ClearFlight-Token: <token>'; "
                        "'Authorization: Bearer <token>' works only when nothing in front of "
                        "this service rewrites that header.")
                if channels["authorization"] and not channels["x_clearflight_token"]:
                    # The exact shape of BB-216-02: a token was sent, in the one header a
                    # gateway is known to replace, so "please sign in" reads as "bad token".
                    hint = ("An Authorization header was present but did not resolve to a "
                            "known token -- a fronting gateway may have replaced it. Resend "
                            "the client token as 'X-ClearFlight-Token: <token>'.")
                resp = JSONResponse(
                    status_code=401,
                    headers={"WWW-Authenticate": 'Bearer realm="clearflight"'},
                    content=error_payload("unauthorized", "Please sign in first",
                                          details={"channels": channels, "hint": hint},
                                          request_id=rid))
                await resp(scope, receive, _send)
                return
            setattr(request.state, "principal", who)
            setattr(request.state, "actor", who.username)

        # Tenant boundary: the application must exist; the user must be a member of it;
        # an application with an access secret must be accessed with that secret. Only
        # after validation does the principal carry the role within this application.
        try:
            who = self._check_tenant(request, app_id,
                                     getattr(request.state, "principal", None))
            if who is not None:
                setattr(request.state, "principal", who)
                setattr(request.state, "role", who.app_role)
                setattr(request.state, "app_role", who.app_role)
                if who.skips_tenant:
                    # Means "can cross tenants", not "has more permissions": operator tokens,
                    # zero-config anonymous and system administrators have no application
                    # membership but must be able to traverse all applications
                    setattr(request.state, "is_admin", True)
        except SecurityError as exc:
            unbind(tokens)
            status_holder["code"] = exc.status
            resp = JSONResponse(status_code=exc.status,
                                content=error_payload(exc.code, str(exc), request_id=rid))
            await resp(scope, receive, _send)
            return

        try:
            await self.app(scope, receive, _send)
        except Exception:
            status_holder["code"] = 500
            raise
        finally:
            elapsed_ms = int((time.time() - started) * 1000)
            observe("http_request_ms", elapsed_ms,
                    method=scope.get("method", ""), path=self._route_path(scope),
                    status=status_holder["code"])
            incr("http_requests", method=scope.get("method", ""),
                 status=status_holder["code"])
            if status_holder["code"] >= 500:
                incr("http_errors", path=self._route_path(scope))
            self._log_access(request, status_holder["code"], elapsed_ms, rid)
            if scope.get("method") in AUDITED_METHODS:
                self._audit(request, status_holder["code"], rid)
            unbind(tokens)

    def _needs_auth(self, path: str) -> bool:
        """Every /api/** path goes through identity resolution; _resolve_identity decides.

        The old "validate only when auth_token is configured" short-circuit no longer
        applies: user sessions are an independent path and must allow login even without
        CLEARFLIGHT_AUTH_TOKEN.
        """
        if not path.startswith("/api"):
            return False
        return path not in self.AUTH_EXEMPT

    def _csrf_ok(self, request: Request) -> bool:
        """Whether the write carries a CSRF proof this server accepts for this session."""
        sent = (request.headers.get(CSRF_HEADER) or "").strip()
        if not sent:
            return False
        expected = (request.cookies.get(CSRF_COOKIE) or "").strip()
        if expected and secrets.compare_digest(sent, expected):
            return True
        # Compatibility window: the literal 1 was the only accepted value before 2.4.0.
        # Machine clients and older front-ends keep working; a cross-site page still cannot
        # produce a custom header. Turn this off once every client sends the cookie value.
        legacy = bool(getattr(self.settings, "csrf_legacy_constant", True))
        return legacy and sent == "1"

    def _resolve_identity(self, authorization: Optional[str]) -> Optional[Principal]:
        """Resolve the Bearer token: operator token -> API client -> user session -> anonymous.

        Returns None when it cannot be resolved (401).

        Note that an "unknown token" must not be rejected outright: production deployments
        often have a reverse proxy inject its own Authorization header (a token used for
        platform auth) without the browser knowing. Treat it as "no identity supplied" and
        continue with the zero-config check - still 401 when users exist, still anonymous
        when none do.
        """
        token = ""
        scheme, _, rest = (authorization or "").partition(" ")
        if scheme.lower() == "bearer":
            token = rest.strip()

        if token:
            if self.settings.auth_token and hmac.compare_digest(token, self.settings.auth_token):
                # Operator tokens go through the is_operator channel and do not impersonate
                # a person: is_system_admin only means a logged-in user's system-level role,
                # so the two must stay distinguishable in the audit trail
                return Principal("token", source="token", authenticated=True,
                                 app_role="admin", is_operator=True)
            if token.startswith("cfc1."):
                # Application API client: admin only within its own application; crossing
                # applications is blocked by _check_tenant's membership check (app_roles
                # contains only its own application)
                try:
                    from ..services.clients import ClientService
                    info = ClientService().resolve_token(token)
                except Exception:       # DB not ready / key changed -> treat as invalid token
                    info = None
                if info:
                    label = info.get("name") or info["client_id"]
                    return Principal(f"client:{label}", source="client",
                                     authenticated=True,
                                     app_roles={info["application_id"]: "admin"},
                                     client_id=info["client_id"])
            try:
                from ..services.users import UserService
                svc = UserService()
                user = svc.resolve(token)
                roles = ({a["application_id"]: a["role"] for a in svc.apps_of(user["id"])}
                         if user else {})
            except Exception as exc:  # DB not ready etc. -> treat as invalid session
                # Never swallow this silently: a broken session store then looks exactly like
                # "wrong password" from the outside, with nothing in the log to go on.
                _log.warning("session resolve failed: %r", exc)
                user, roles = None, {}
            if user:
                return Principal(user["username"], user["id"],
                                 source="session", authenticated=True,
                                 app_roles=roles,
                                 is_system_admin=bool(user.get("is_system_admin")))

        if self.settings.auth_token:
            return None
        try:
            from ..services.users import UserService
            has_users = UserService().has_users()
        except Exception as exc:
            # `except Exception: grant admin` was the old behaviour, on the theory that a
            # broken user table should not lock the whole service out. The trade is the
            # wrong way round: an empty table and an unreadable table are different
            # answers, and only the first one justifies the zero-config admin.
            raise IdentityUnavailable(repr(exc)) from exc
        if has_users:
            return None
        return Principal("anonymous", source="anonymous", authenticated=False,
                         app_role="admin", is_operator=True, is_system_admin=True)

    # These paths are not membership-checked against the header application:
    # they are either inherently cross-application (application list / create / user
    # directory) or judge by path parameter inside the route (/applications/{id}/members).
    _CROSS_APP_PREFIXES = (
        "/api/v1/applications",
        "/api/v1/users",
        "/api/v1/auth",
        # Controls are system-level resources: no membership check against the header
        "/api/v1/control",
    )

    @classmethod
    def _is_cross_app(cls, path: str) -> bool:
        return any(path == p or path.startswith(p + "/") for p in cls._CROSS_APP_PREFIXES)

    def _check_tenant(self, request: Request, app_id: str,
                      who: Optional[Principal]) -> Optional[Principal]:
        """Tenant boundary check.

        Three things, in a fixed order:

        1. **Membership**. A logged-in user may only enter applications they belong to -
           the core constraint once roles moved down to applications: not in the member
           table = no resource of that application is visible (403, without distinguishing
           "not found" from "not authorized", to prevent enumeration). Operator tokens and
           zero-config anonymous skip this (they already cross tenants).
        2. **Application existence**. The target application must be registered.
        3. **Access secret** (applications.secret). When set, `X-Application-Secret` is
           required (or `?application_secret=` as fallback for SSE / downloads).

        Returns the principal scoped to that application (with app_role) for downstream
        permission checks.
        """
        path = request.url.path
        if not path.startswith("/api") or path in self.AUTH_EXEMPT:
            return who

        cross_app = self._is_cross_app(path)
        # Clients take this path too: their app_roles hold only their own application,
        # so crossing applications naturally yields 403
        if who is not None and who.source in ("session", "client") and not cross_app:
            role = who.app_roles.get(app_id, "")
            # System administrators pass across applications: no need to be added to the
            # member table first (an explicit choice in v0.2). The member table expresses
            # business ownership, not platform permissions.
            if not role and not who.is_system_admin:
                raise SecurityError("You are not a member of this application, access denied",
                                    "not_member", 403)
            who = who.for_app(app_id)

        pool = get_pool()
        if pool is None:  # early-startup fallback, do not block
            return who
        if cross_app:
            return who

        from ..repositories import ApplicationRepository

        app_row = ApplicationRepository(pool).get(app_id)
        if app_row is None:
            raise SecurityError("Application not found or access not authorized",
                                "tenant_unknown", 403)
        if who is not None and who.skips_secret:
            return who
        provided = (request.headers.get("x-application-secret")
                    or request.query_params.get("application_secret"))
        check_app_secret(provided, app_row.get("secret") or "")
        return who

    @staticmethod
    def _route_path(scope) -> str:
        """Normalize the path so run_id-like values do not blow up metric cardinality."""
        import re

        path = scope.get("path", "")
        root = scope.get("root_path", "")
        path = path[len(root):] if root and path.startswith(root) else path
        path = re.sub(r"/[0-9a-f]{12}\b", "/{run_id}", path)
        path = re.sub(r"/\d+(?=$|/)", "/{id}", path)
        return path

    def _log_access(self, request: Request, status: int, elapsed_ms: int, rid: str) -> None:
        level = "warning" if status >= 400 else "info"
        getattr(_log, level)(
            "%s %s -> %s (%sms)", request.method, request.url.path, status, elapsed_ms,
            extra={"method": request.method, "path": request.url.path, "status": status,
                   "duration_ms": elapsed_ms, "request_id": rid,
                   "client": request.client.host if request.client else ""},
        )

    def _audit(self, request: Request, status: int, rid: str) -> None:
        pool = get_pool()
        if pool is None:
            return
        try:
            from ..repositories import AuditRepository

            outcome = "success" if status < 400 else ("denied" if status in (401, 403) else "failure")
            repo = AuditRepository(pool)
            # One request, one row. The handler usually records what it actually did
            # (`schedule.create`, `user.delete`, ...); in that case the path-shaped row below
            # is noise that doubles the table and hides the semantic action behind a second
            # vocabulary. Keep it only when nothing else described the request -- a rejected
            # write, an out-of-quota run, a route with no handler audit.
            #
            # The flag is request-scoped. This used to ask the table
            # (`has_action_for_request(rid)`), which the client controls: send an X-Request-Id
            # that already appears in `audit_logs` and the fallback row was skipped, so a
            # rejected write could leave no trace at all (2.9.3 review 🟡9).
            if semantic_audit_recorded():
                return
            # Take the actor from the resolved identity, not from request headers: clients
            # can put anything in X-ClearFlight-Actor and the frontend never sends it - using it
            # would fill the audit log with anonymous, i.e. record nothing.
            principal = getattr(request.state, "principal", None)
            actor = getattr(principal, "username", "") or "anonymous"
            app_id, app_source = self._audit_application(request)
            repo.record(
                action=f"{request.method} {request.url.path}",
                outcome=outcome,
                actor=actor,
                request_id=rid,
                target_type="http",
                client_ip=request.client.host if request.client else None,
                application_id=app_id,
                details={"status": status, "query": _safe_query(request),
                         "application_id_source": app_source},
            )
        except Exception as exc:  # audit failure never affects the request but must leave a trace
            _log.warning("Audit write failed: %s %s -> %r",
                         request.method, request.url.path, exc)

    @staticmethod
    def _audit_application(request: Request) -> tuple:
        """(application_id, source) for the audit row of this request.

        The tenant of a request used to be "X-Application-ID header or `default`", so a
        write addressed by path -- `POST /applications/5389…/roles`, no header -- was
        recorded against `default`. Three consequences, none of them small:

        - the owning application could not see those changes in its own audit trail,
          which is exactly the class of cross-application change audit exists for;
        - `default`'s ordinary members could read them instead (who deleted which role);
        - any per-application audit export silently omitted them (BB-215-02).

        A path parameter is stronger evidence than a missing header: the caller named the
        tenant explicitly. When both are present and disagree, the path wins and the row
        says so (`application_id_source = "path"`), rather than quietly picking one.
        """
        params = request.scope.get("path_params") or {}
        for key in ("app_id", "application_id"):
            value = str(params.get(key) or "").strip()
            if value:
                return value, "path"
        return (str(getattr(request.state, "application_id", "default") or "default"),
                "request")


# ---------------------------------------------------------------- lifespan


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    configure_logging(settings)
    settings.ensure_dirs()
    repos = bootstrap(settings)
    app.state.repos = repos
    app.state.settings = settings

    # Privilege-drop user bootstrap: when started as root, create the low-privilege run
    # user (plus optional sudoers)
    from ..core.runuser import ensure_run_user

    ensure_run_user(settings)

    # Event loop binding + stale run reaping + cleanup worker
    import asyncio

    bind_loop(asyncio.get_running_loop())
    try:
        n = reap_stale_runs(repos, settings)
        if n:
            _log.warning("Reconciled %s stale runs", n)
    except Exception as exc:
        _log.warning("Stale run reconciliation failed: %s", exc)
    start_cleanup_worker(repos, settings)
    start_schedule_worker(repos, settings)
    # Every instance converges local cf-<app_id> accounts to applications.runner_uid at
    # startup (and periodically afterwards), so a node that did not run the application yet
    # still has its identity ready and stale accounts from deleted apps are swept.
    try:
        start_uid_reconcile_worker(repos, settings)
    except Exception as exc:
        _log.warning("Application UID reconcile failed to start: %s", exc)

    # The scheduler is what turns "a run is a thread" into "a run is a row". Starting it here,
    # before the service takes traffic, also means runs interrupted by the previous process are
    # recovered first: from the outside, a restart is a pause, not a loss.
    try:
        get_engine().start_scheduler()
    except Exception as exc:
        _log.error("Scheduler failed to start, runs will not advance: %s", exc)

    # Built-in credential types are upserted by name: upgrading built-in definitions
    # needs no extra migration
    try:
        from ..services.credentials import CredentialService

        changed = CredentialService(repos, settings).ensure_seeded()
        if changed:
            _log.info("Synced %s built-in credential types", changed)
    except Exception as exc:
        _log.warning("Built-in credential type sync failed: %s", exc)

    # P1-1: credential encryption unavailable = read-only degradation, log ERROR at
    # startup (no more silent plaintext)
    try:
        from ..core import crypto as _crypto

        if _crypto.mode() != "fernet":
            _log.error("Credential encryption unavailable: %s; writes to secret fields "
                       "will be rejected (read-only degradation). "
                       "Install cryptography or configure CLEARFLIGHT_SECRET_KEY",
                       _crypto.reason() or "no key configured")
    except Exception as exc:
        _log.warning("Credential encryption self-check failed: %s", exc)

    _log.info("clearflight started: data_dir=%s backend=%s auth=%s",
              settings.data_dir, get_engine()._effective_backend(),
              "on" if settings.auth_token else "off")
    try:
        yield
    finally:
        reset_engine()
        reset_repositories()
        try:
            stop_uid_reconcile_worker()
        except Exception:      # pragma: no cover - keep the shutdown path quiet
            pass
        try:
            stop_schedule_worker()
        except Exception:      # pragma: no cover - keep the shutdown path quiet
            pass
        _log.info("clearflight stopped")


# ---------------------------------------------------------------- static assets

#: The frontend is build-free: a pile of ES Modules stitched together by the browser,
#: with no content hash in file names.
#: Static asset caching policy (HTML is always no-store).
#:
#: This trade-off was taught by a production incident: `.js` / `.css` used to be
#: `no-cache` across the board, meaning "better to revalidate every time than to serve a
#: half-old, half-new module graph". The cost was that **every refresh re-fetched 24
#: times** (4 entry points + 20 ES submodules - relative imports carry no `?v=`, so the
#: browser does not inherit the entry's query string). On a weak network or a flaky
#: gateway, one failure broke the whole module graph, leaving a blank page; retrying with
#: a different URL did not help either.
#:
#: The current policy has three tiers by URL (see `_ui_cache_control`):
#:   - with `cb=` (user clicked "force refresh") -> no-store, explicitly bypass the cache
#:   - with `v=` (entry file, build fingerprint in the URL) -> one year, immutable
#:   - neither (ES submodules) -> 60 seconds + stale-while-revalidate
#:
#: The 60-second tier is the compromise: a plain "refresh" renders from cache instantly
#: (0 requests), deployment staleness is at most a minute, and by then the entry
#: `app.js?v=` has changed and pulls fresh code anyway.
_CACHE_HEADERS = {
    "": "no-store",                      # / and /index.html
    ".html": "no-store",
    ".js": "public, max-age=60, stale-while-revalidate=600",
    ".css": "public, max-age=60, stale-while-revalidate=600",
    ".json": "no-cache, must-revalidate",
    ".map": "no-cache, must-revalidate",
    ".svg": "public, max-age=3600",
    ".png": "public, max-age=3600",
    ".ico": "public, max-age=86400",
}
_DEFAULT_UI_CACHE = "no-store"

#: Only these suffixes deserve immutable - they must be types whose URL changes with
#: their content
_IMMUTABLE_SUFFIXES = {".js", ".css", ".woff", ".woff2", ".png", ".svg", ".ico"}


def _ui_cache_control(path: str, versioned: bool, busted: bool) -> str:
    """Decide Cache-Control for a static asset based on its URL.

    - `busted`: URL carries `cb=`, the user clicked "force refresh", must re-fetch
    - `versioned`: URL carries `v=`, includes a build fingerprint, may last a year
    - otherwise: ES submodule (relative imports carry no query), give 60 seconds
    """
    suffix = Path(path).suffix.lower()
    if suffix in ("", ".html"):
        return "no-store"
    if busted:
        return "no-store"
    if versioned and suffix in _IMMUTABLE_SUFFIXES:
        return "public, max-age=31536000, immutable"
    return _CACHE_HEADERS.get(suffix, _DEFAULT_UI_CACHE)


#: `href="./css/x.css"` / `src="./js/app.js"` - used to version entry assets
_ASSET_REF = re.compile(r'(href|src)="(\./[^"]+\.(?:css|js))"')


def ui_build_id(web_dir: Path) -> str:
    """Static asset version: fingerprint of (relative path, mtime_ns, size) for all
    files under web/.

    The first 12 characters are enough - the goal is "a changed file gets a new URL",
    not collision resistance.
    """
    parts: list = []
    try:
        for p in sorted(web_dir.rglob("*")):
            if not p.is_file():
                continue
            try:
                st = p.stat()
            except OSError:
                continue
            parts.append(f"{p.relative_to(web_dir)}|{st.st_mtime_ns}|{st.st_size}")
    except OSError:
        return "0"
    return hashlib.sha1("\n".join(parts).encode("utf-8")).hexdigest()[:12]


def with_build_id(html: str, build: str, bust: str = "") -> str:
    """Append ?v=<build> to css / js references in index.html, optionally &cb=<bust>.

    `bust` is the "client-side cache buster": supplied via ?cb= on the visited URL. If a
    mobile browser or an intermediary proxy stubbornly cached an old index.html, the user
    only needs a link with a brand-new cb; that asset URL combination has never been
    cached, forcing a re-fetch of the latest code.
    """
    def _sub(m: "re.Match") -> str:
        url = f"{m.group(2)}?v={build}"
        if bust:
            url += f"&cb={bust}"
        return f'{m.group(1)}="{url}"'
    return _ASSET_REF.sub(_sub, html)


# ---------------------------------------------------------------- application


class CorsPreflightGuard:
    """Answer a preflight from an origin we do not serve with 204 and no CORS headers.

    Starlette's CORSMiddleware answers 400 "Disallowed CORS origin" in that case. The browser
    blocks the call either way, but a 400 looks like a broken endpoint in every log, monitor
    and black-box suite -- and "preflight must not fail" was itself a filed defect (BB-08).
    204 with no `Access-Control-Allow-Origin` says the honest thing: not granted.
    """

    def __init__(self, app, allowed):
        self.app = app
        self.allowed = set(allowed or [])
        self.methods = "GET, POST, PUT, PATCH, DELETE, OPTIONS"
        self.headers = ("authorization, content-type, x-clearflight-token, x-clearflight-csrf, "
                        "x-application-id, x-request-id, x-clearflight-return-token")

    async def __call__(self, scope, receive, send):
        if (scope["type"] == "http" and scope["method"] == "OPTIONS"
                and "*" not in self.allowed):
            headers = dict(scope.get("headers") or [])
            origin = (headers.get(b"origin") or b"").decode("latin-1").rstrip("/")
            if origin and origin not in self.allowed:
                await send({"type": "http.response.start", "status": 204, "headers": [
                    (b"content-length", b"0"),
                    (b"access-control-allow-methods", self.methods.encode()),
                    (b"access-control-allow-headers", self.headers.encode()),
                ]})
                await send({"type": "http.response.body", "body": b""})
                return
        await self.app(scope, receive, send)


# ---------------------------------------------------------------- openapi

#: Credential declarations for the generated OpenAPI document.
#:
#: `components.securitySchemes` used to be empty and no operation declared a requirement,
#: so a client generating code (or a human reading `/api/docs`) had no way to learn that an
#: `cfc1.…` token belongs in a Bearer header -- the exchange endpoint handed out a token
#: and then nothing said what to do with it (BB-215-01).
_SECURITY_SCHEMES: Dict[str, Any] = {
    "bearerAuth": {
        "type": "http",
        "scheme": "bearer",
        "bearerFormat": "cfc1.<payload>.<signature>",
        # Deliberately a *definition* only, never a requirement (BB-216-02): it works when
        # the header survives the trip, and silently stops working behind a gateway that
        # replaces `Authorization`. Every SDK generator picks the first requirement it can
        # implement, so advertising this one produced clients that were 401 on every call
        # and reported "please sign in" as if the token were wrong.
        "description": "Works only when the request reaches this service with "
                       "`Authorization` intact. A fronting gateway may replace that header "
                       "with its own token, so prefer `X-ClearFlight-Token`, which no gateway "
                       "rewrites.",
    },
    "clearflightToken": {
        "type": "apiKey",
        "in": "header",
        "name": "X-ClearFlight-Token",
        "description": "Application client token from `POST /auth/client-token` "
                       "(valid 1 hour, scoped to that application). This is the channel to "
                       "use in generated clients: it survives any fronting gateway.",
    },
}


def _describe_auth_in_openapi(app: FastAPI) -> None:
    """Publish the credential channels and mark which operations need one."""
    from fastapi.openapi.utils import get_openapi

    def _build() -> Dict[str, Any]:
        if app.openapi_schema:
            return app.openapi_schema
        schema = get_openapi(title=app.title, version=app.version,
                             description=app.description, routes=app.routes)
        components = schema.setdefault("components", {})
        components.setdefault("securitySchemes", {}).update(_SECURITY_SCHEMES)
        exempt = set(RequestContextMiddleware.AUTH_EXEMPT)
        for path, operations in (schema.get("paths") or {}).items():
            if path in exempt:
                continue
            for method, operation in operations.items():
                if method.lower() not in ("get", "post", "put", "patch", "delete"):
                    continue
                # Exactly one requirement: the header that works everywhere. Listing two
                # alternatives makes generators choose `bearerAuth` (HTTP auth wins over
                # apiKey in most of them) and fail against a gateway.
                operation.setdefault("security", [{"clearflightToken": []}])
        app.openapi_schema = schema
        return schema

    app.openapi = _build      # type: ignore[method-assign]


def create_app(settings: Optional[Settings] = None) -> FastAPI:
    settings = settings or get_settings()
    configure_logging(settings)

    app = FastAPI(
        title="clearflight",
        version=__version__,
        description="YAML CI/CD workflow service built around "
                    "Ansible module execution\n\n"
                    "**Authentication** — browsers use the `clearflight_session` cookie; "
                    "machines exchange `client_id` + `client_secret` at "
                    "`POST /api/v1/auth/client-token` and send the returned `cfc1.…` token as "
                    "`X-ClearFlight-Token: <token>`. `Authorization: Bearer <token>` is also "
                    "accepted, but only when the request reaches this service with that "
                    "header intact — a fronting gateway may replace it, which is why the "
                    "OpenAPI document requires the former. "
                    "`GET /api/v1/auth/me` answers \"which identity does this token resolve "
                    "to\" without touching business data.",
        lifespan=lifespan,
        docs_url="/api/docs",
        redoc_url="/api/redoc",
        openapi_url="/api/openapi.json",
    )
    _describe_auth_in_openapi(app)

    # Order matters: Starlette applies the *last* added middleware first. Auth used to sit
    # outside CORS, so every preflight (which carries no credentials by design) came back
    # 401 and a cross-origin front-end could not call the API at all.
    app.add_middleware(RequestContextMiddleware, settings=settings)
    # Cross-origin access is opt-in now. It used to be `allow_origins=["*"]` whenever no
    # operator token was configured, which meant the API told every site "you may read
    # these responses" -- harmless only because credentials were off, and Starlette then
    # echoes the caller's Origin back. One `allow_credentials=True` away from letting any
    # page read another tenant's data with the user's cookie. The UI is same-origin, so the
    # default (empty list) costs nothing; operators who really need a second origin list it.
    origins = settings.cors_origin_list() if hasattr(settings, "cors_origin_list") else []
    app.add_middleware(
        CORSMiddleware,
        allow_origins=origins,
        # A wildcard profile must never be combined with credentials: that combination is
        # exactly the "any site reads your session" bug. Explicit origins may use cookies.
        allow_credentials=bool(origins) and "*" not in origins,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["authorization", "content-type", "x-clearflight-token", "x-clearflight-csrf",
                       "x-application-id", "x-request-id", "x-clearflight-return-token"],
        expose_headers=["x-request-id", "x-clearflight-version"],
        max_age=600,
    )
    # Added last = outermost: an unlisted origin's preflight is answered before Starlette's
    # CORSMiddleware can turn it into a 400.
    app.add_middleware(CorsPreflightGuard, allowed=origins)
    install_exception_handlers(app)

    app.include_router(applications_router.router, prefix=API_PREFIX)
    app.include_router(clients_router.auth_router, prefix=API_PREFIX)
    app.include_router(clients_router.router, prefix=API_PREFIX)
    app.include_router(roles_router.router, prefix=API_PREFIX)
    app.include_router(schedules_router.router, prefix=API_PREFIX)
    app.include_router(components_router.router, prefix=API_PREFIX)
    app.include_router(component_templates_router.router, prefix=API_PREFIX)
    app.include_router(control_router.router, prefix=API_PREFIX)
    app.include_router(credentials_router.types_router, prefix=API_PREFIX)
    app.include_router(credentials_router.router, prefix=API_PREFIX)
    app.include_router(my_credentials_router.router, prefix=API_PREFIX)
    app.include_router(modules_router.router, prefix=API_PREFIX)
    app.include_router(releases_router.router, prefix=API_PREFIX)
    app.include_router(ledger_templates_router.router, prefix=API_PREFIX)
    app.include_router(ledger_templates_router.runs_router, prefix=API_PREFIX)
    app.include_router(runs_router.router, prefix=API_PREFIX)
    app.include_router(workflows_router.router, prefix=API_PREFIX)
    app.include_router(system_router.router, prefix=API_PREFIX)
    app.include_router(users_router.auth_router, prefix=API_PREFIX)
    app.include_router(users_router.users_router, prefix=API_PREFIX)

    @app.get(f"{API_PREFIX}/ping", tags=["system"], summary="Connectivity check")
    def ping() -> Dict[str, Any]:
        return {"pong": True, "version": __version__}

    @app.get("/api", tags=["system"], summary="API index")
    def index() -> Dict[str, Any]:
        return {
            "version": __version__,
            "prefix": API_PREFIX,
            "docs": "/api/docs",
            "endpoints": [f"{API_PREFIX}/components", f"{API_PREFIX}/releases",
                          f"{API_PREFIX}/runs", f"{API_PREFIX}/workflows",
                          f"{API_PREFIX}/credentials", f"{API_PREFIX}/credential-types",
                          f"{API_PREFIX}/modules", f"{API_PREFIX}/system/health"],
        }

    # Static UI (must be mounted after the API routes)
    web_dir = Path(settings.root) / "web"
    if web_dir.exists():
        # index.html renders itself: with asset versions and never cached.
        # Cache headers are filled in by the middleware below (StaticFiles only emits
        # ETag by default, so mobile browsers apply heuristic caching and easily end up
        # with a half-old, half-new module combination).
        @app.get("/", include_in_schema=False)
        @app.get("/index.html", include_in_schema=False)
        def _ui_index(request: Request) -> HTMLResponse:
            html = (web_dir / "index.html").read_text(encoding="utf-8")
            build = ui_build_id(web_dir)
            # Client-side cache buster: ?cb=<token> or the ?_cb=<token> produced by the
            # fallback button. Only safe characters are allowed to avoid URL injection.
            raw = request.query_params.get("cb") or request.query_params.get("_cb", "")
            bust = raw if re.fullmatch(r"[A-Za-z0-9._-]{1,64}", raw) else ""
            return HTMLResponse(with_build_id(html, build, bust),
                                headers={"Cache-Control": "no-store"})

        app.mount("/", StaticFiles(directory=str(web_dir), html=True), name="web")

        @app.middleware("http")
        async def _ui_cache_headers(request: Request,
                                    call_next: Callable[[Request], Awaitable[Any]]) -> Any:
            """Add Cache-Control to static assets (API responses keep their own policy)."""
            resp = await call_next(request)
            path = request.url.path
            if not path.startswith(API_PREFIX) and not path.startswith("/api"):
                q = request.query_params
                resp.headers.setdefault(
                    "Cache-Control",
                    _ui_cache_control(path, bool(q.get("v")), bool(q.get("cb"))))
            return resp

    return app


def serve(host: Optional[str] = None, port: Optional[int] = None,
          settings: Optional[Settings] = None, reload: bool = False) -> None:
    """Start uvicorn (called by the CLI)."""
    import uvicorn

    settings = settings or get_settings()
    configure_logging(settings)
    uvicorn.run(
        "clearflight.api.app:app",
        host=host or settings.host,
        port=port or settings.port,
        reload=reload,
        log_config=None,
        access_log=False,
    )


app = create_app()
