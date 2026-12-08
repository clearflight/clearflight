"""Structured logging: JSON line format + request_id / run_id context + file rotation.

- Console stays human-readable (dev), files are always JSON (easy to collect)
- contextvars carry request_id / run_id / step_id, no need to pass them through every layer
- Rotation: RotatingFileHandler (bytes + backup count)
"""
from __future__ import annotations

import contextvars
import json
import logging
import logging.handlers
import os
import sys
import threading
import time
from typing import Any, Dict, Optional

from .config import Settings, get_settings

REQUEST_ID: contextvars.ContextVar[str] = contextvars.ContextVar("clearflight_request_id", default="")
RUN_ID: contextvars.ContextVar[str] = contextvars.ContextVar("clearflight_run_id", default="")
ACTOR: contextvars.ContextVar[str] = contextvars.ContextVar("clearflight_actor", default="")

#: Per-request mutable flags.
#:
#: Deliberately a *mutable* object rather than one contextvar per flag: the middleware sets it on
#: the request task, a sync endpoint runs in a worker thread with a **copy** of the context, and a
#: copy still points at the same dict. A boolean contextvar would be lost on the way back, the dict
#: is not. This is what lets an audit write deep in a service tell the middleware "this request is
#: already described" without querying the audit table (2.9.3 review 🟡9).
REQUEST_FLAGS: contextvars.ContextVar[Optional[Dict[str, Any]]] = contextvars.ContextVar(
    "clearflight_request_flags", default=None)


def begin_request_flags() -> Dict[str, Any]:
    """Start a fresh flag set for this request and return it."""
    flags: Dict[str, Any] = {"semantic_audit": False}
    REQUEST_FLAGS.set(flags)
    return flags


def mark_semantic_audit() -> None:
    """Note that a semantic audit row (not the `METHOD /path` fallback) was written."""
    flags = REQUEST_FLAGS.get()
    if flags is not None:
        flags["semantic_audit"] = True


def semantic_audit_recorded() -> bool:
    flags = REQUEST_FLAGS.get()
    return bool(flags and flags.get("semantic_audit"))


_LOCK = threading.Lock()
_CONFIGURED = False

_RESERVED = {
    "args", "asctime", "created", "exc_info", "exc_text", "filename", "funcName",
    "levelname", "levelno", "lineno", "module", "msecs", "message", "msg", "name",
    "pathname", "process", "processName", "relativeCreated", "stack_info", "thread",
    "threadName", "taskName",
}


# ------------------------------------------------------------------ formatting


class JsonFormatter(logging.Formatter):
    """One-line JSON. extra fields are promoted to the top level."""

    def format(self, record: logging.LogRecord) -> str:
        payload: Dict[str, Any] = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(record.created))
            + f".{int(record.msecs):03d}Z",
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        rid = REQUEST_ID.get()
        if rid:
            payload["request_id"] = rid
        run_id = RUN_ID.get()
        if run_id:
            payload["run_id"] = run_id
        actor = ACTOR.get()
        if actor:
            payload["actor"] = actor
        for key, value in record.__dict__.items():
            if key in _RESERVED or key in payload:
                continue
            try:
                json.dumps(value)
                payload[key] = value
            except (TypeError, ValueError):
                payload[key] = repr(value)
        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False)


class ConsoleFormatter(logging.Formatter):
    """Console: time level [request_id] logger: msg"""

    COLORS = {
        "DEBUG": "\033[90m", "INFO": "\033[36m", "WARNING": "\033[33m",
        "ERROR": "\033[31m", "CRITICAL": "\033[35m",
    }
    RESET = "\033[0m"

    def __init__(self, color: bool = True):
        super().__init__()
        self.color = color

    def format(self, record: logging.LogRecord) -> str:
        ts = time.strftime("%H:%M:%S", time.localtime(record.created))
        rid = REQUEST_ID.get()
        tag = f" [{rid[:8]}]" if rid else ""
        run = RUN_ID.get()
        if run:
            tag += f" ({run})"
        lvl = record.levelname
        if self.color:
            lvl = f"{self.COLORS.get(record.levelname, '')}{lvl}{self.RESET}"
        base = f"{ts} {lvl}{tag} {record.name}: {record.getMessage()}"
        if record.exc_info:
            base += "\n" + self.formatException(record.exc_info)
        return base


# ------------------------------------------------------------------ configuration


def configure_logging(settings: Optional[Settings] = None, force: bool = False) -> None:
    global _CONFIGURED
    settings = settings or get_settings()
    with _LOCK:
        if _CONFIGURED and not force:
            return
        level_name = os.environ.get("CLEARFLIGHT_LOG_LEVEL", "INFO").upper()
        level = getattr(logging, level_name, logging.INFO)
        json_mode = os.environ.get("CLEARFLIGHT_LOG_FORMAT", "console").lower() == "json"

        root = logging.getLogger()
        for h in list(root.handlers):
            root.removeHandler(h)
        root.setLevel(level)

        stream = logging.StreamHandler(sys.stdout)
        stream.setFormatter(JsonFormatter() if json_mode
                            else ConsoleFormatter(color=sys.stdout.isatty()))
        root.addHandler(stream)

        try:
            settings.logs_dir.mkdir(parents=True, exist_ok=True)
            fh = logging.handlers.RotatingFileHandler(
                settings.logs_dir / "clearflight.log",
                maxBytes=max(settings.log_rotate_bytes, 64 * 1024),
                backupCount=max(settings.log_rotate_count, 1),
                encoding="utf-8",
            )
            fh.setFormatter(JsonFormatter())
            root.addHandler(fh)
        except OSError as exc:  # pragma: no cover
            root.warning("Log file unavailable: %s", exc)

        for noisy in ("uvicorn.access", "httpx", "httpcore", "asyncio"):
            logging.getLogger(noisy).propagate = False
            logging.getLogger(noisy).setLevel(max(level, logging.WARNING))
        _CONFIGURED = True

        # DEBUG logging is a footgun in a secrets-bearing service: exception tracebacks and
        # the fuller request detail it enables can expose credentials, tokens and step output.
        # The operator chose it, so we do not refuse -- but a warning must be unmissable.
        if level <= logging.DEBUG:
            root.warning(
                "CLEARFLIGHT_LOG_LEVEL=DEBUG is enabled; logs may contain secrets, tokens and "
                "credential material. Use INFO or WARNING outside of troubleshooting.")


def get_logger(name: str) -> logging.Logger:
    if not _CONFIGURED:
        # This often happens at **import time** (get_logger at module top level). If the
        # config is broken, import must not blow up -- otherwise even the config summary's friendly
        # error never runs. The real startup path (CLI _boot / create_app) calls configure
        # explicitly and lets the error out.
        try:
            configure_logging()
        except Exception:              # noqa: BLE001 - intentional fallback
            pass
    return logging.getLogger(name)


# ------------------------------------------------------------------ context


def bind(request_id: str = "", run_id: str = "", actor: str = "") -> Dict[str, Any]:
    """Write context into contextvars and return the token set to pass to unbind."""
    tokens = {}
    if request_id:
        tokens["request_id"] = REQUEST_ID.set(request_id)
    if run_id:
        tokens["run_id"] = RUN_ID.set(run_id)
    if actor:
        tokens["actor"] = ACTOR.set(actor)
    return tokens


def unbind(tokens: Dict[str, Any]) -> None:
    for key, token in tokens.items():
        if key == "request_id":
            REQUEST_ID.reset(token)
        elif key == "run_id":
            RUN_ID.reset(token)
        elif key == "actor":
            ACTOR.reset(token)


def new_request_id() -> str:
    import uuid

    return uuid.uuid4().hex[:16]


def current_request_id() -> str:
    return REQUEST_ID.get()
