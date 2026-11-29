"""Domain errors shared by the service layer and the API."""


class AppError(Exception):
    """Business error carrying HTTP semantics."""

    status = 400
    code = "bad_request"

    def __init__(self, message: str, code: str = "", status: int = 0, details: dict | None = None):
        super().__init__(message)
        if code:
            self.code = code
        if status:
            self.status = status
        self.details = details or {}


class NotFound(AppError):
    status = 404
    code = "not_found"


class BadRequest(AppError):
    status = 400
    code = "bad_request"


class Conflict(AppError):
    status = 409
    code = "conflict"


class Unauthorized(AppError):
    status = 401
    code = "unauthorized"


class Forbidden(AppError):
    status = 403
    code = "forbidden"


class PolicyViolation(AppError):
    """Violates platform release policy. 422 rather than 400: the request itself is valid;
    it was rejected by a governance rule."""

    status = 422
    code = "policy_violation"


class FieldValidation(AppError):
    """A request body is structurally valid but its values do not satisfy the schema.

    422 (not 400) and `details["errors"]` has the same shape as FastAPI's validation
    errors (`loc` / `msg` / `type`), so the front end can attach each message to the field
    it belongs to instead of showing one red line for the whole form.
    """

    status = 422
    code = "validation_error"

    def __init__(self, errors: list, message: str = "Request validation failed"):
        super().__init__(message, details={"errors": errors})


class UnsupportedMediaType(AppError):
    """The request was understood, the resource exists, but its content cannot be handled
    in the requested form (e.g. previewing a binary artifact as text)."""

    status = 415
    code = "unsupported_media_type"


class TooManyRequests(AppError):
    status = 429
    code = "too_many_requests"


class ServiceUnavailable(AppError):
    """A required component is unavailable (e.g. no token-signing key could be resolved),
    so the request cannot be served right now."""

    status = 503
    code = "service_unavailable"


class Internal(AppError):
    status = 500
    code = "internal_error"
