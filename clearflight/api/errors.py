"""Unified error envelope + global exception handling.

Every error response looks like:
    {"error": {"code": "not_found", "message": "...", "details": {}}, "request_id": "..."}

**Four paths must be covered** (miss one and a different format appears, breaking clients
that uniformly read `error.code`):

1. Business errors `AppError` (4xx, from the service layer)
2. Security errors `SecurityError` (401/403/429, from middleware and quotas)
3. Validation errors `RequestValidationError` (422)
4. The framework's own `HTTPException` (404 unknown path / 405 wrong method)

Path 4 was originally unhandled, so a mistyped path returned `{"detail":"Not Found"}`
(Phase-5 review issue 1).
"""
from __future__ import annotations

import traceback
from typing import Any, Dict

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from starlette.exceptions import HTTPException as StarletteHTTPException

from ..core.logging import current_request_id, get_logger
from ..core.security import SecurityError
from ..services.errors import AppError

_log = get_logger("clearflight.api")


class ErrorBody(BaseModel):
    code: str = "internal_error"
    message: str = ""
    details: Dict[str, Any] = Field(default_factory=dict)


class ErrorResponse(BaseModel):
    error: ErrorBody
    request_id: str = ""


#: HTTP status code -> stable error code. Used for the framework's own HTTPException
#: (business errors carry their own code).
_CODES = {
    400: "bad_request",
    401: "unauthorized",
    403: "forbidden",
    404: "not_found",
    405: "method_not_allowed",
    409: "conflict",
    422: "validation_error",
    429: "too_many_requests",
    500: "internal_error",
}


def _rid(request: Request | None = None) -> str:
    """Get the request_id of the current request.

    500s are handled by the outermost `ServerErrorMiddleware`, by which time the
    middleware's `finally` has already `unbind`-ed and `current_request_id()` returns
    empty. So prefer the copy the middleware wrote into `request.state` early
    (Phase-5 review issue 3).
    """
    if request is not None:
        rid = getattr(request.state, "request_id", "")
        if rid:
            return rid
    return current_request_id()


def error_payload(code: str, message: str, details: Any = None,
                  request_id: str = "") -> Dict[str, Any]:
    # Without details return {} rather than {"detail": None} - every error response would
    # then carry an always-null field and clients would have to null-check it
    # (Phase-5 review issue 4)
    if details is None:
        body: Dict[str, Any] = {}
    elif isinstance(details, dict):
        body = details
    else:
        body = {"detail": details}
    return {
        "error": {"code": code, "message": message, "details": body},
        "request_id": request_id or current_request_id(),
    }


def install_exception_handlers(app: FastAPI) -> None:
    @app.exception_handler(AppError)
    async def _app_error(request: Request, exc: AppError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status,
            content=error_payload(exc.code, str(exc), exc.details, _rid(request)),
        )

    @app.exception_handler(SecurityError)
    async def _security(request: Request, exc: SecurityError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status,
            content=error_payload(exc.code, str(exc), request_id=_rid(request)),
        )

    @app.exception_handler(RequestValidationError)
    async def _validation(request: Request, exc: RequestValidationError) -> JSONResponse:
        errors = [
            {"loc": list(e.get("loc", [])), "msg": e.get("msg", ""), "type": e.get("type", "")}
            for e in exc.errors()
        ]
        return JSONResponse(
            status_code=422,
            content=error_payload("validation_error", "Request parameter validation failed",
                                  {"errors": errors}, _rid(request)),
        )

    @app.exception_handler(StarletteHTTPException)
    async def _http(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        """Framework-level errors such as 404 / 405 also use the same envelope."""
        code = _CODES.get(exc.status_code, "http_error")
        detail = exc.detail
        message = detail if isinstance(detail, str) else str(detail or code)
        return JSONResponse(
            status_code=exc.status_code,
            content=error_payload(code, message or code, None, _rid(request)),
            headers=getattr(exc, "headers", None),
        )

    @app.exception_handler(Exception)
    async def _unhandled(request: Request, exc: Exception) -> JSONResponse:
        _log.exception("Unhandled exception %s %s", request.method, request.url.path)
        # Only "internal error" externally: str(exc) may contain SQL fragments, absolute
        # paths or driver errors, and a single 500 would reveal the table layout and the
        # deployment directory (Phase-5 review issue 2).
        # The full details are in the log line above.
        content = error_payload("internal_error", "Internal server error",
                                request_id=_rid(request))
        if _debug():
            content["error"]["details"] = {
                "exception": str(exc),
                "traceback": traceback.format_exc(limit=10),
            }
        return JSONResponse(status_code=500, content=content)


def _debug() -> bool:
    import os

    return os.environ.get("CLEARFLIGHT_DEBUG", "").strip().lower() in ("1", "true", "yes")
