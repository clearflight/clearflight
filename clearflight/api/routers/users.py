"""Login, registration, the user directory and account administration.

Three groups:

- `/auth/*`: register, login, logout, who am I, change own password. Register and login
  are exempt from auth; `/auth/me` returns "which applications I joined and with what
  role" - the frontend uses it to drive navigation and the application switcher.
- `/users` (read): the global account directory, for "invite an existing user".
- `/users` (write): account lifecycle -- create, reset password, disable, delete. System
  administrators only. These were the operations that used to need a command line tool;
  when the CLI was removed they moved here instead of disappearing, so that "an account
  created by mistake" or "a forgotten password nobody can reset" stays fixable from the UI.

Everything here touches accounts, never roles: a role belongs to "person x application" and
is changed on `/applications/{id}/members`.
"""
from __future__ import annotations

from typing import List

from fastapi import APIRouter, Depends, Query, Request, Response

from ...core.security import Principal
from ...repositories import Repositories, get_repositories
from ...services.applications import ApplicationService
from ...services.errors import BadRequest, Forbidden
from ...services.users import UserService
from ..cookies import (clear_session_cookie, set_csrf_cookie, set_session_cookie,
                       SESSION_COOKIE)
from ..deps import (client_key, current_principal, get_application_id,
                    rate_limit_login, rate_limit_write,
                    require_admin_any_app, require_system_admin)
from ..schemas.common import Ok
from ..schemas.users import (LoginIn, LoginOut, PasswordIn, RegisterIn,
                             SystemAdminIn, UserCreateIn, UserOut, UserUpdateIn)

auth_router = APIRouter(prefix="/auth", tags=["auth"])
users_router = APIRouter(prefix="/users", tags=["users"])


def _svc() -> UserService:
    return UserService()


def _ua(request: Request) -> str:
    return request.headers.get("user-agent", "")


#: Header a non-browser client sends to get the session token back in the JSON body.
RETURN_TOKEN_HEADER = "x-clearflight-return-token"


def _wants_token(request: Request) -> bool:
    """Whether the caller asked for the session token in the response body.

    The browser does not need it: the session lives in an HttpOnly cookie, and a token in
    the body is a second copy of the same secret that page script can read -- which defeats
    the point of HttpOnly the moment somebody stores it "for later". So the body token is
    opt-in, and only a client that will put it in `Authorization` should ask.
    """
    return (request.headers.get(RETURN_TOKEN_HEADER) or "").strip().lower() in {
        "1", "true", "yes", "on"}


def _login_payload(out: dict, request: Request) -> dict:
    """Drop the plaintext token unless it was explicitly requested."""
    if _wants_token(request):
        return out
    return {k: v for k, v in out.items() if k != "token"}


@auth_router.post("/register", response_model=LoginOut, status_code=201,
                  summary="Self-registration (logs in automatically)")
def register(payload: RegisterIn, request: Request, response: Response,
             svc: UserService = Depends(_svc)) -> LoginOut:
    # Registration needs the same brute-force protection as login: otherwise the register
    # endpoint could be used to probe whether a username exists
    rate_limit_login(client_key(request), payload.username)
    out = svc.register(payload.username, payload.password,
                       payload.display_name, _ua(request))
    set_session_cookie(response, request, out["token"])
    # Double-submit pair for the CSRF check on writes (see RequestContextMiddleware)
    set_csrf_cookie(response, request)
    return LoginOut(**_login_payload(out, request))


@auth_router.post("/login", response_model=LoginOut,
                  summary="Log in (session cookie; token in the body on request)")
def login(payload: LoginIn, request: Request, response: Response,
          svc: UserService = Depends(_svc)) -> LoginOut:
    """Authenticate and set the `clearflight_session` cookie.

    The body carries the session token only when the request sends
    `X-ClearFlight-Return-Token: 1` -- that is the machine-client path (curl, CI, a test suite) which
    replays it as `Authorization: Bearer`. Browsers get the cookie alone, so a page script
    has nothing to copy somewhere less safe.
    """
    # Rate limit by IP: password brute force must cost far more than a normal login
    rate_limit_login(client_key(request), payload.username)
    out = svc.login(payload.username, payload.password, _ua(request))
    set_session_cookie(response, request, out["token"])
    # Double-submit pair for the CSRF check on writes (see RequestContextMiddleware)
    set_csrf_cookie(response, request)
    return LoginOut(**_login_payload(out, request))


@auth_router.post("/logout", summary="Log out (revokes the current session)")
def logout(request: Request, response: Response,
           svc: UserService = Depends(_svc)) -> dict:
    """Revoke **the session that authenticated this request**.

    Reading the token back out of `Authorization` (the old behaviour) silently did nothing
    whenever a fronting gateway had rewritten that header: the server deleted a session that
    was never ours, answered 200, and the caller's real token kept working for its full seven
    days (report BB-14). The middleware now records the credential it actually resolved, so
    this revokes exactly that one - whether it came from the cookie, `X-ClearFlight-Token` or a Bearer
    header. A stale cookie is still dropped as a fallback when nothing was resolved.
    """
    token = (getattr(request.state, "session_token", "")
             or request.cookies.get(SESSION_COOKIE) or "").strip()
    svc.logout(token)
    clear_session_cookie(response, request)
    return {"ok": True}


@auth_router.get("/me", response_model=UserOut,
                 summary="Current user and the applications they belong to")
def me(p: Principal = Depends(current_principal),
       svc: UserService = Depends(_svc),
       app_id: str = Depends(get_application_id)) -> UserOut:
    if not p.user_id:
        # Operator token / zero-config anonymous: no user row, but the UI still needs to
        # know "which applications are visible". is_system_admin is also true - both
        # identities can manage controls anyway, and the frontend uses this to decide
        # whether to show the "release controls" entry.
        if p.source == "client":
            # A machine token belongs to exactly one application. Listing every application
            # here let it enumerate tenant names, and is_system_admin=true made the UI render
            # system-level entries the token cannot actually use.
            #
            # The application comes from the token itself (`app_roles` holds the one key the
            # middleware resolved it with), never from the X-Application-ID header: reading the
            # header made a token of AppX claim to belong to "default", which is misleading for
            # anyone using /auth/me to verify a deployment.
            own = next(iter(p.app_roles), "") or app_id
            return UserOut(id="", username=p.username, display_name=p.username,
                           apps=[{"id": own, "name": own, "role": "admin"}],
                           is_system_admin=False)
        apps = [{"id": a["id"], "name": a["name"], "role": "admin"}
                for a in ApplicationService().list()]
        return UserOut(id="", username=p.username, display_name=p.username,
                       apps=apps, is_system_admin=True)
    return UserOut(**svc.get(p.user_id))


@auth_router.post("/password",
                  summary="Change your own password (revokes other sessions)")
def change_password(payload: PasswordIn, request: Request, response: Response,
                    p: Principal = Depends(current_principal),
                    svc: UserService = Depends(_svc)) -> dict:
    rate_limit_write(client_key(request))
    if not p.user_id:
        raise BadRequest("Current identity is not a user account (operator token / "
                         "anonymous), cannot change password")
    svc.change_password(p.user_id, payload.old_password, payload.new_password)
    # Changing the password revokes every session; drop this browser's cookie with them.
    clear_session_cookie(response, request)
    return {"ok": True}


@users_router.get("", response_model=List[UserOut],
                  summary="User directory (pick people when inviting)")
def list_users(with_apps: bool = Query(
                   False, description="Also return each account's applications (system admins only)"),
               p: Principal = Depends(require_admin_any_app),
               svc: UserService = Depends(_svc)) -> List[UserOut]:
    """Global account list, without roles.

    Only for "invite an existing user": admins need to see who is available. Developers
    cannot see it - member management is an admin matter, and there is no reason to hand
    every account name to everyone.

    `with_apps=true` is for the accounts page and is **system administrators only**: the
    application list of an arbitrary account is cross-tenant information.
    """
    if with_apps and not (p.is_operator or p.is_system_admin):
        raise Forbidden("System administrator privileges required",
                        details={"required": "system_admin"})
    return [UserOut(**u) for u in svc.list(with_apps=with_apps)]


@users_router.patch("/{user_id}/system-admin", response_model=UserOut,
                    summary="Grant / revoke system administrator (system admins only)")
def set_system_admin(
    user_id: str,
    payload: SystemAdminIn,
    request: Request,
    p: Principal = Depends(require_system_admin),
    svc: UserService = Depends(_svc),
) -> UserOut:
    """The only write entry point for system-level permissions.

    Two rejection rules (implemented in the service layer): you cannot demote yourself,
    and you cannot demote the last enabled system administrator.
    Both exist so the system is never locked into a state nobody can govern.
    """
    rate_limit_write(client_key(request))
    return UserOut(**svc.set_system_admin(
        user_id, payload.enabled,
        actor=p.username,
        actor_id=p.user_id,
        request_id=str(getattr(request.state, "request_id", "") or ""),
        client_ip=client_key(request),
    ))


# ---------------------------------------------------------------- account lifecycle
#
# System administrators only. Deliberately *not* open to application admins: deleting an
# account reaches across applications, and resetting a password here means setting it to a
# value the administrator knows -- a privilege that should be as narrow as possible.


def _audit(repos: Repositories, request: Request, actor: str, action: str,
           user_id: str, details: dict) -> None:
    repos.audit.record(
        action=action, actor=actor, target_type="user", target_id=user_id,
        request_id=str(getattr(request.state, "request_id", "") or ""),
        client_ip=client_key(request), details=details,
    )


@users_router.post("", response_model=UserOut, status_code=201,
                   summary="Create an account (system admins only)")
def create_user(payload: UserCreateIn, request: Request,
                repos: Repositories = Depends(get_repositories),
                p: Principal = Depends(require_system_admin),
                svc: UserService = Depends(_svc)) -> UserOut:
    """Create an account **and** make it a member of one application.

    An account with no application could log in and see nothing, so a membership is part of
    the same operation. The password is chosen by whoever creates the account and should be
    handed over out of band; it is never echoed back by any endpoint.
    """
    rate_limit_write(client_key(request))
    out = svc.create(payload.username, payload.password,
                     app_id=payload.application_id, role=payload.role,
                     display_name=payload.display_name,
                     created_by=p.username or "system_admin")
    _audit(repos, request, p.username, "user.create", out["id"],
           {"username": out["username"], "application_id": payload.application_id,
            "role": payload.role})
    return UserOut(**out)


@users_router.patch("/{user_id}", response_model=UserOut,
                    summary="Reset password / rename / disable an account (system admins only)")
def update_user(user_id: str, payload: UserUpdateIn, request: Request,
                repos: Repositories = Depends(get_repositories),
                p: Principal = Depends(require_system_admin),
                svc: UserService = Depends(_svc)) -> UserOut:
    """Account-level update. No roles here -- those belong to a membership.

    A password reset or a disable drops **every** session of that account immediately, which
    is the point of both actions: a stolen cookie must stop working the moment the owner says
    so.
    """
    rate_limit_write(client_key(request))
    out = svc.update(user_id, display_name=payload.display_name,
                     disabled=payload.disabled, password=payload.password,
                     actor=p.username)
    changed = [k for k, v in (("display_name", payload.display_name),
                              ("disabled", payload.disabled),
                              ("password", payload.password)) if v is not None]
    _audit(repos, request, p.username, "user.update", user_id,
           {"username": out["username"], "fields": changed})
    return UserOut(**out)


@users_router.delete("/{user_id}", response_model=Ok,
                     summary="Delete an account (system admins only)")
def delete_user(user_id: str, request: Request,
                force: bool = Query(False, description="Ignore the 'last administrator' guard"),
                repos: Repositories = Depends(get_repositories),
                p: Principal = Depends(require_system_admin),
                svc: UserService = Depends(_svc)) -> Ok:
    """Delete an account, its sessions and its memberships.

    Without `force` the request is refused (409) when this account is the only administrator
    of some application -- that application would be left with nobody able to manage it. The
    UI turns that 409 into an explicit "delete anyway" confirmation instead of hiding the
    consequence.
    """
    rate_limit_write(client_key(request))
    user = svc.get(user_id)
    svc.delete(user_id, actor=p.username, force=force)
    _audit(repos, request, p.username, "user.delete", user_id,
           {"username": user["username"], "forced": bool(force)})
    return Ok(message=f"Deleted account {user['username']}")
