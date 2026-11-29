"""One SSE stream implementation for every endpoint that pushes events.

Both `/runs/{id}/events` and `/system/events` do the same five things: subscribe, replay what
the client missed, keep the connection alive through idle periods, skip duplicates, and drop
the subscription on the way out. Keeping that in one place means a fix (like event ids and
`Last-Event-ID` replay) cannot land on one endpoint and miss the other.

Why replay at all: `EventSource` reconnects on its own after a network blip and sends the last
`id:` it saw. Without ids it got the events published *after* reconnecting only, and a run
whose "finished" event happened in that gap stayed "running" in the UI until someone reloaded.
"""
from __future__ import annotations

import asyncio
from typing import Any, Dict, Optional

from fastapi import Request
from fastapi.responses import StreamingResponse

from ..events import drop_queue, last_event_id, replay, sse_format

#: Idle keepalive interval. Proxies commonly cut an idle stream at 30-60s.
KEEPALIVE_SECONDS = 15.0

SSE_HEADERS = {
    "Cache-Control": "no-cache, no-transform",
    "Connection": "keep-alive",
    "X-Accel-Buffering": "no",
}


def stream(request: Request,
           q: "asyncio.Queue[Dict[str, Any]]",
           *,
           run_id: Optional[str] = None,
           application_id: Optional[str] = None,
           hello: Optional[Dict[str, Any]] = None) -> StreamingResponse:
    """Wrap a subscription queue into an SSE response."""
    # Replay first, then the synthetic greeting: the client sees the missed history in order
    # and only then "you are connected".
    last = replay(q, last_event_id(request), run_id=run_id, application_id=application_id)
    if hello:
        q.put_nowait(hello)

    async def gen():
        nonlocal last
        # The preamble goes out before anything is awaited. Starlette sends the response head
        # together with the first body chunk, so a stream that starts by waiting on the queue
        # holds the headers back for the whole keepalive interval (15s): `EventSource` stays in
        # `connecting` that entire time and the page shows "disconnected, reconnecting…" on
        # every visit (UI-05). One comment line costs nothing and opens the connection at once.
        yield "retry: 3000\n\n"
        yield ": connected\n\n"
        try:
            while True:
                if await request.is_disconnected():
                    break
                try:
                    event = await asyncio.wait_for(q.get(), timeout=KEEPALIVE_SECONDS)
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
                    continue
                # An event published between subscribing and replaying is in both places;
                # the id makes the duplicate harmless.
                seq = int(event.get("seq") or 0)
                if seq and seq <= last:
                    continue
                if seq:
                    last = seq
                yield sse_format(event)
        finally:
            drop_queue(q, run_id, application_id)

    return StreamingResponse(gen(), media_type="text/event-stream", headers=SSE_HEADERS)
