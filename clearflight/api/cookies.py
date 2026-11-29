"""The browser session cookie: one place that knows its name and its flags.

Why a cookie and not a header: the token must not be readable by page scripts, so it goes into
HttpOnly storage. That moves the CSRF risk into view, which is handled in the middleware with a
required `X-ClearFlight-CSRF` header on writes. Machine clients keep using `Authorization: Bearer`.
"""
from __future__ import annotations

import secrets

from fastapi import Request, Response

SESSION_COOKIE = "clearflight_session"
SESSION_MAX_AGE = 7 * 24 * 3600

#: Double-submit token: readable by page script *on purpose* (that is what makes it a proof
#: the page issued the request), useful only together with the HttpOnly session cookie.
CSRF_COOKIE = "clearflight_csrf"
CSRF_HEADER = "x-clearflight-csrf"


def new_csrf_token() -> str:
    return secrets.token_urlsafe(24)


def _is_secure(request: Request) -> bool:
    """Mark the cookie Secure whenever the browser reached us over https.

    Behind a TLS-terminating proxy the app itself sees http, so `X-Forwarded-Proto` has to be
    consulted; without it a Secure cookie would be dropped on an https deployment.
    """
    if request.url.scheme == "https":
        return True
    proto = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
    return proto == "https"


def set_session_cookie(response: Response, request: Request, token: str) -> None:
    response.set_cookie(
        SESSION_COOKIE,
        token,
        max_age=SESSION_MAX_AGE,
        httponly=True,          # JS cannot read it -- an XSS bug cannot exfiltrate the session
        samesite="lax",         # another site's form POST does not carry it
        secure=_is_secure(request),
        path="/",
    )


def clear_session_cookie(response: Response, request: Request) -> None:
    response.delete_cookie(SESSION_COOKIE, path="/", httponly=True,
                           samesite="lax", secure=_is_secure(request))
    clear_csrf_cookie(response, request)


def set_csrf_cookie(response: Response, request: Request, token: str = "") -> str:
    """Set the half of the CSRF pair the page must echo back; returns the value."""
    token = token or new_csrf_token()
    response.set_cookie(
        CSRF_COOKIE,
        token,
        max_age=SESSION_MAX_AGE,
        httponly=False,         # the page has to read it -- it is a proof, not a secret
        samesite="lax",
        secure=_is_secure(request),
        path="/",
    )
    return token


def clear_csrf_cookie(response: Response, request: Request) -> None:
    response.delete_cookie(CSRF_COOKIE, path="/", httponly=False,
                           samesite="lax", secure=_is_secure(request))
