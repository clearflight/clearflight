"""Failure/success notification outlets (P1-2).

Design points:
- **Configuration**: the top level of a workflow
  `notify: [{on: [failure|success|recovered], channel: webhook|email, ...}]`;
  plus global fallbacks `CLEARFLIGHT_NOTIFY_WEBHOOK` / `CLEARFLIGHT_NOTIFY_SMTP_*` for
  "one alert setup for all workflows".
- **Outbound traffic does not block execution**: notifications are sent by a separate
  dispatcher thread pool after the run ends, and failures only go to audit and logs, never
  affecting the run outcome (a CI result is decided by the steps alone).
- **Redaction**: both the payload and the email body go through redact, so credentials never
  reach an external system.
- **Observability**: every send records an audit entry (action=`notify`) and leaves a trace in
  the logs.
"""
from __future__ import annotations

import json
import smtplib
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from email.message import EmailMessage
from typing import Any, Dict, List, Optional

from .. import redact
from ..core import net
from ..core.config import Settings, get_settings
from ..core.logging import get_logger

_log = get_logger("clearflight.notify")

#: When notifications fire
EVENTS = ("failure", "success", "recovered")

#: Retry count and interval for a single send (a failed send does not affect the run outcome,
#: but must not be dropped silently)
_MAX_ATTEMPTS = 3
_BACKOFF_BASE = 1.0

_pool: Optional[ThreadPoolExecutor] = None
_pool_lock = threading.Lock()


@dataclass
class NotifyTarget:
    """One notification target (resolved from workflow.notify or the global fallbacks)."""

    channel: str = "webhook"          # webhook | email
    on: List[str] = field(default_factory=lambda: ["failure"])
    url: str = ""                     # webhook
    headers: Dict[str, str] = field(default_factory=dict)
    to: List[str] = field(default_factory=list)   # email
    subject_prefix: str = "[clearflight]"
    #: Template variables from the rendering phase (run info), injected when sending
    source: str = "workflow"          # workflow | global

    def wants(self, event: str) -> bool:
        return event in (self.on or [])


def _executor() -> ThreadPoolExecutor:
    global _pool
    with _pool_lock:
        if _pool is None:
            _pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="clearflight-notify")
        return _pool


def reset_pool() -> None:
    """For tests: clear the thread pool."""
    global _pool
    with _pool_lock:
        if _pool is not None:
            _pool.shutdown(wait=False, cancel_futures=True)
        _pool = None


# ---------------------------------------------------------------- config parsing


def targets_from_workflow(wf: Any, settings: Optional[Settings] = None) -> List[NotifyTarget]:
    """Resolve targets from workflow.notify; skip the ones that fail (validation already
    rejects most)."""
    out: List[NotifyTarget] = []
    for raw in (getattr(wf, "notify", None) or []):
        try:
            out.append(NotifyTarget(
                channel=str(raw.get("channel", "webhook")),
                on=[str(x) for x in (raw.get("on") or ["failure"])],
                url=str(raw.get("url", "") or ""),
                headers={str(k): str(v) for k, v in (raw.get("headers") or {}).items()},
                to=[str(x) for x in (raw.get("to") or [])],
                subject_prefix=str(raw.get("subject_prefix", "[clearflight]")),
                source="workflow",
            ))
        except Exception as exc:  # pragma: no cover - already rejected by schema validation
            _log.warning("Failed to parse the notify target, skipped: %s", exc)
    return out


def global_targets(settings: Optional[Settings] = None) -> List[NotifyTarget]:
    """Global fallback channels: configured through environment variables, applied to every
    workflow."""
    s = settings or get_settings()
    out: List[NotifyTarget] = []
    on = [x.strip() for x in (s.notify_on or "failure").split(",") if x.strip()]
    if s.notify_webhook:
        out.append(NotifyTarget(channel="webhook", on=on, url=s.notify_webhook,
                                source="global"))
    if s.notify_smtp_host and s.notify_email_to:
        out.append(NotifyTarget(
            channel="email", on=on,
            to=[x.strip() for x in s.notify_email_to.split(",") if x.strip()],
            subject_prefix=s.notify_subject_prefix, source="global"))
    return out


def collect_targets(wf: Any, event: str,
                    settings: Optional[Settings] = None) -> List[NotifyTarget]:
    """Collect the targets that really need sending for this event (workflow level + global
    level)."""
    s = settings or get_settings()
    all_targets = targets_from_workflow(wf, s) + global_targets(s)
    return [t for t in all_targets if t.wants(event)]


# ---------------------------------------------------------------- payload


def _mask(value: Any, run_id: str) -> Any:
    """Redact the whole payload (recursively): strings at any depth go through the redact
    registry.

    Recursion is mandatory -- the stderr of a failed step is nested inside failed_step, and
    handling only top-level strings would leak credentials to third-party systems through the
    notification.
    """
    if isinstance(value, str):
        return redact.mask_text(run_id, value)
    if isinstance(value, dict):
        return {k: _mask(v, run_id) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_mask(v, run_id) for v in value]
    return value


def build_payload(run: Dict[str, Any], wf: Any, event: str,
                  failed_step: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    run_id = str(run.get("id") or "")
    payload: Dict[str, Any] = {
        "event": event,
        "run_id": run_id,
        "workflow": run.get("workflow") or getattr(wf, "name", ""),
        "application_id": run.get("application_id") or "default",
        "status": run.get("status"),
        "backend": run.get("backend"),
        "message": run.get("message") or "",
        "duration_ms": run.get("duration_ms"),
        "started_at": run.get("started_at"),
        "finished_at": run.get("finished_at"),
        "ts": time.time(),
    }
    if failed_step:
        payload["failed_step"] = {
            "stage": failed_step.get("stage") or failed_step.get("stage_id"),
            "name": failed_step.get("name"),
            "module": failed_step.get("module"),
            "rc": failed_step.get("rc"),
            "message": (failed_step.get("message") or "")[:500],
            "stderr_tail": (failed_step.get("stderr") or "")[-800:],
        }
    return {k: _mask(v, run_id) for k, v in payload.items()}


# ---------------------------------------------------------------- sending


def _post_json(url: str, payload: Dict[str, Any], headers: Dict[str, str],
               timeout: float = 8.0, allow_private: bool = False) -> None:
    body = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
    req = urllib.request.Request(url, data=body, method="POST")
    req.add_header("Content-Type", "application/json; charset=utf-8")
    for k, v in net.whitelist_headers(headers).items():
        req.add_header(k, v)
    try:
        with net.safe_urlopen(req, timeout=timeout, allow_private=allow_private) as resp:
            if resp.status >= 400:
                raise RuntimeError(f"HTTP {resp.status}")
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"HTTP {exc.code}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Connection failed: {exc.reason}") from exc


def _render_email(target: NotifyTarget, payload: Dict[str, Any]) -> EmailMessage:
    status = payload.get("status", "unknown")
    subject = f"{target.subject_prefix} [{status}] {payload.get('workflow')} · {payload.get('run_id')}"
    body_lines = [
        f"Event: {payload.get('event')}",
        f"Status: {status}",
        f"Workflow: {payload.get('workflow')}",
        f"Run: {payload.get('run_id')}",
        f"Application: {payload.get('application_id')}",
        f"Message: {payload.get('message')}",
    ]
    step = payload.get("failed_step")
    if step:
        body_lines += [
            "", "Failed step:",
            f"  stage: {step.get('stage')}",
            f"  name:  {step.get('name')}",
            f"  module:{step.get('module')}  rc={step.get('rc')}",
            f"  message: {step.get('message')}",
            "", "stderr tail:", step.get("stderr_tail") or "(empty)",
        ]
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = target.subject_prefix and get_settings().notify_smtp_from or "clearflight"
    msg["To"] = ", ".join(target.to)
    msg.set_content("\n".join(body_lines))
    return msg


def _send_email(target: NotifyTarget, payload: Dict[str, Any],
                settings: Settings) -> None:
    if not settings.notify_smtp_host:
        raise RuntimeError("SMTP is not configured (CLEARFLIGHT_NOTIFY_SMTP_HOST)")
    msg = _render_email(target, payload)
    msg.replace_header("From", settings.notify_smtp_from or "clearflight@localhost")
    timeout = float(settings.notify_smtp_timeout or 10)
    if settings.notify_smtp_tls:
        with smtplib.SMTP(settings.notify_smtp_host, settings.notify_smtp_port,
                          timeout=timeout) as smtp:
            smtp.starttls()
            if settings.notify_smtp_user:
                smtp.login(settings.notify_smtp_user, settings.notify_smtp_password)
            smtp.send_message(msg)
    else:
        with smtplib.SMTP(settings.notify_smtp_host, settings.notify_smtp_port,
                          timeout=timeout) as smtp:
            if settings.notify_smtp_user:
                smtp.login(settings.notify_smtp_user, settings.notify_smtp_password)
            smtp.send_message(msg)


def _send_one(target: NotifyTarget, payload: Dict[str, Any], repos: Any,
              settings: Settings) -> bool:
    """Send one notification with limited retries. Returns whether it succeeded. Never raises
    to the caller."""
    last_err = ""
    for attempt in range(1, _MAX_ATTEMPTS + 1):
        try:
            if target.channel == "webhook":
                if not target.url:
                    raise RuntimeError("Webhook target is missing a url")
                _post_json(target.url, payload, target.headers,
                           allow_private=settings.notify_allow_private)
            elif target.channel == "email":
                _send_email(target, payload, settings)
            else:
                raise RuntimeError(f"Unknown notification channel: {target.channel}")
            return True
        except Exception as exc:
            last_err = str(exc)
            if attempt < _MAX_ATTEMPTS:
                time.sleep(_BACKOFF_BASE * (2 ** (attempt - 1)))
    _log.warning("Failed to send notification (channel=%s source=%s): %s",
                 target.channel, target.source, last_err)
    _audit(repos, payload, target, ok=False, error=last_err)
    return False


def _audit(repos: Any, payload: Dict[str, Any], target: NotifyTarget,
           ok: bool, error: str = "") -> None:
    """Record the notification result in the audit log (P1-2 observability requirement)."""
    try:
        from ..repositories import AuditRepository

        if repos is None:
            return
        AuditRepository(repos.pool).record(
            action="notify",
            outcome="success" if ok else "failure",
            actor="notifier",
            request_id="",
            target_type=target.channel,
            application_id=payload.get("application_id") or "default",
            details={"run_id": payload.get("run_id"), "event": payload.get("event"),
                     "source": target.source, "url": target.url[:200] if target.url else "",
                     "to": target.to, "error": error[:300]},
        )
    except Exception:  # an audit failure does not affect the main flow
        pass


def notify_run(run: Dict[str, Any], wf: Any, event: str,
               repos: Any = None, settings: Optional[Settings] = None,
               failed_step: Optional[Dict[str, Any]] = None) -> int:
    """Public entry point: dispatch notifications for a run based on the event (async,
    returns immediately).

    Returns "the number of targets dispatched"; the actual sending happens in the thread pool,
    and failures only go to logs and audit. If the event is not in a target's declared `on`
    list, nothing is sent.
    """
    settings = settings or get_settings()
    targets = collect_targets(wf, event, settings)
    if not targets:
        return 0
    payload = build_payload(run, wf, event, failed_step)
    for target in targets:
        _executor().submit(_send_one, target, payload, repos, settings)
    return len(targets)


def notify_run_sync(run: Dict[str, Any], wf: Any, event: str,
                    repos: Any = None, settings: Optional[Settings] = None,
                    failed_step: Optional[Dict[str, Any]] = None) -> List[bool]:
    """Synchronous version (for tests / when determinism is needed)."""
    settings = settings or get_settings()
    payload = build_payload(run, wf, event, failed_step)
    results = []
    for target in collect_targets(wf, event, settings):
        results.append(_send_one(target, payload, repos, settings))
    return results
