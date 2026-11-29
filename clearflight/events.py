"""Event bus: execution thread -> asyncio queue -> SSE push.

Highlights:
- Deliver by run_id (the old implementation broadcast to every queue and then filtered,
  which blew up as connections grew)
- All-subscriber queues (all_queues) serve run list page refreshes
- **Isolated per application**: global subscriptions must be scoped to one application,
  otherwise any member subscribing to `/system/events` sees the run events of all tenants
  (Phase-3 review issue 5). Only cross-tenant channels (ops token / system administrator)
  get the unrestricted queue with `application_id=""`.
- Queues are bounded; when full the oldest event is dropped and execution never blocks
"""
from __future__ import annotations

import asyncio
import logging
import json
import threading
from collections import deque
from typing import Any, Callable, Deque, Dict, List, Optional, Set, Tuple

_log = logging.getLogger("clearflight.events")

_MAX_QUEUE = 2000

_lock = threading.Lock()
_subscribers: Set[Callable[[Dict[str, Any]], None]] = set()
_run_queues: Dict[str, Set["asyncio.Queue[Dict[str, Any]]"]] = {}
#: Cross-tenant subscription (application_id=""): receives every event
_all_queues: Set["asyncio.Queue[Dict[str, Any]]"] = set()
#: In-application subscription: only events with a matching application_id
_app_queues: Dict[str, Set["asyncio.Queue[Dict[str, Any]]"]] = {}
#: run_id -> application_id. Events carry no tenant info, so delivery looks it up here;
#: the engine binds on run start/rerun and unbinds at the end. A miss means nothing is
#: delivered to in-application subscribers (fail-closed: drop one push rather than cross tenants).
_run_app: Dict[str, str] = {}
_loop: Optional[asyncio.AbstractEventLoop] = None

# Observability
_stats = {"published": 0, "dropped": 0}

# ---------------------------------------------------------------- replay
#
# Every published event gets a monotonic sequence number, emitted as the SSE `id:`. A client
# that reconnects sends it back as `Last-Event-ID`, and we replay what it missed out of a small
# ring buffer. Without the id line a reconnect silently lost every event in between (a run
# could sit "running" forever in the UI because the finishing event was never delivered).
#
# The buffer is deliberately small and in-memory: this stream is "make the page refresh", not
# a message queue. A browser that was away for a long time gets the current state on the next
# page load anyway.
_BUFFER_MAX = 500
_buffer: Deque[Tuple[int, str, str, Dict[str, Any]]] = deque(maxlen=_BUFFER_MAX)
_seq = 0


def bind_loop(loop: asyncio.AbstractEventLoop) -> None:
    """Bind the main event loop at FastAPI startup for safe delivery from execution threads."""
    global _loop
    _loop = loop


def bind_run(run_id: str, application_id: str) -> None:
    """Bind a run to its application (used by publish for targeted delivery)."""
    if not run_id:
        return
    with _lock:
        _run_app[run_id] = application_id or ""
        # Same as redact: this table must not grow unbounded in a long-running service
        while len(_run_app) > 512:
            _run_app.pop(next(iter(_run_app)), None)


def unbind_run(run_id: str) -> None:
    with _lock:
        _run_app.pop(run_id, None)


def app_of_run(run_id: str) -> str:
    with _lock:
        return _run_app.get(run_id, "")


def subscribe(fn: Callable[[Dict[str, Any]], None]) -> Callable[[], None]:
    """Register a synchronous callback; returns an unsubscribe function.

    Used by in-process consumers (tests, the engine) that need the event without SSE.
    """
    with _lock:
        _subscribers.add(fn)

    def _unsub() -> None:
        with _lock:
            _subscribers.discard(fn)

    return _unsub


def new_queue(run_id: Optional[str] = None,
              application_id: Optional[str] = None) -> "asyncio.Queue[Dict[str, Any]]":
    """Subscribe to events.

    - `run_id` set: only that run (the caller must verify run ownership)
    - `run_id` empty + `application_id` set: all events of that application (list page)
    - both empty: all applications — **for cross-tenant channels only**
    """
    q: "asyncio.Queue[Dict[str, Any]]" = asyncio.Queue(maxsize=_MAX_QUEUE)
    with _lock:
        if run_id:
            _run_queues.setdefault(run_id, set()).add(q)
        elif application_id:
            _app_queues.setdefault(application_id, set()).add(q)
        else:
            _all_queues.add(q)
    return q


def drop_queue(q: "asyncio.Queue[Dict[str, Any]]", run_id: Optional[str] = None,
               application_id: Optional[str] = None) -> None:
    with _lock:
        if run_id:
            bucket = _run_queues.get(run_id)
            if bucket is not None:
                bucket.discard(q)
                if not bucket:
                    _run_queues.pop(run_id, None)
        if application_id:
            abucket = _app_queues.get(application_id)
            if abucket is not None:
                abucket.discard(q)
                if not abucket:
                    _app_queues.pop(application_id, None)
        _all_queues.discard(q)


def queue_stats() -> Dict[str, Any]:
    with _lock:
        return {
            "runs": {k: len(v) for k, v in _run_queues.items()},
            "all": len(_all_queues),
            "apps": {k: len(v) for k, v in _app_queues.items()},
            **_stats,
        }


def _put_safe(q: "asyncio.Queue[Dict[str, Any]]", event: Dict[str, Any]) -> None:
    if q.full():
        try:
            q.get_nowait()
            _stats["dropped"] += 1
        except Exception:
            return
    try:
        q.put_nowait(event)
    except Exception as exc:   # queue closed / event loop already exited
        _log.debug("Event delivery failed (%s): %r", event.get("type", "?"), exc)


def publish(event: Dict[str, Any]) -> None:
    """Publish an event: synchronous callbacks run immediately; asyncio queues
    get targeted delivery by run_id + application."""
    with _lock:
        subs = list(_subscribers)
    for fn in subs:
        try:
            fn(event)
        except Exception as exc:  # pragma: no cover - subscriber errors must not affect execution
            # Execution is unaffected, but subscribers are pages/SSE; a silent failure means the
            # frontend never updates
            _log.warning("Event subscriber failed (%s): %r", event.get("type", "?"), exc)

    loop = _loop
    if loop is None or loop.is_closed():
        return

    run_id = event.get("run_id") or ""

    def _put() -> None:
        global _seq
        _stats["published"] += 1
        with _lock:
            # Look up the tenant now: events do not carry it, so resolve it from run_id (empty on miss)
            app_id = event.get("application_id")
            if app_id is None and run_id:
                app_id = _run_app.get(run_id, "")
            _seq += 1
            event["seq"] = _seq
            _buffer.append((_seq, app_id or "", run_id, event))
            targets: List["asyncio.Queue[Dict[str, Any]]"] = []
            if run_id:
                targets.extend(_run_queues.get(run_id, ()))
            targets.extend(_all_queues)
            if app_id:
                targets.extend(_app_queues.get(app_id, ()))
        for q in targets:
            _put_safe(q, event)

    try:
        loop.call_soon_threadsafe(_put)
    except RuntimeError:  # pragma: no cover
        pass


def sse_format(event: Dict[str, Any]) -> str:
    """Format as an SSE frame (with `id:` so EventSource can resume)."""
    name = event.get("type", "message")
    payload = json.dumps(event, ensure_ascii=False, default=str)
    seq = event.get("seq")
    head = f"id: {seq}\n" if seq else ""
    return f"{head}event: {name}\ndata: {payload}\n\n"


def last_event_id(request: Any) -> int:
    """The `Last-Event-ID` a reconnecting EventSource sends, as an int (0 when absent/garbage)."""
    try:
        raw = request.headers.get("last-event-id") or ""
        return max(0, int(str(raw).strip()))
    except (TypeError, ValueError):
        return 0


def replay(q: "asyncio.Queue[Dict[str, Any]]", since: int,
           run_id: Optional[str] = None,
           application_id: Optional[str] = None) -> int:
    """Push the events a client missed into its queue; returns the highest id replayed.

    Scope rules match `new_queue`: by run, by application, or everything (cross-tenant).
    """
    if since <= 0:
        return 0
    with _lock:
        items = list(_buffer)
    top = 0
    for seq, app, rid, event in items:
        if seq <= since:
            continue
        if run_id and rid != run_id:
            continue
        if not run_id and application_id and app != application_id:
            continue
        _put_safe(q, event)
        top = max(top, seq)
    return top


def emit(run_id: str, type_: str, **fields: Any) -> None:
    publish({"run_id": run_id, "type": type_, **fields})
