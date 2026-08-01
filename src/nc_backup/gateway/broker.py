"""In-process pub/sub that fans live fleet events out to browser SSE clients.

The ingest loops already follow each backend's `/jobs/stream` and `/audit/stream`
to keep the cache current; after upserting an event they also `publish()` it here,
and the gateway's `/fleet/jobs/stream` / `/fleet/audit/stream` endpoints subscribe
so an "all servers" view updates live without polling every backend from the
browser.

Single event loop, so no locking. A subscriber that can't keep up has events
dropped (bounded queue, `put_nowait`) rather than stalling ingest — the periodic
reconcile backfills anything a slow client missed, so the cache stays correct.
"""

from __future__ import annotations

import asyncio

# SSE channel names (also the wire key each event is wrapped under).
JOBS = "jobs"
AUDIT = "audit"
_CHANNELS = (JOBS, AUDIT)


class EventBroker:
    def __init__(self, maxsize: int = 256) -> None:
        self._subs: dict[str, set[asyncio.Queue]] = {c: set() for c in _CHANNELS}
        self._maxsize = maxsize

    def subscribe(self, channel: str) -> asyncio.Queue:
        """Register a subscriber queue for `channel` (raises on an unknown one)."""
        q: asyncio.Queue = asyncio.Queue(maxsize=self._maxsize)
        self._subs[channel].add(q)
        return q

    def unsubscribe(self, channel: str, q: asyncio.Queue) -> None:
        self._subs.get(channel, set()).discard(q)

    def publish(self, channel: str, server_id: str, payload: dict) -> None:
        """Fan `(server_id, payload)` to every subscriber; drop for a full queue.

        Must be called from the event loop thread (uses `put_nowait`)."""
        for q in list(self._subs.get(channel, ())):
            try:
                q.put_nowait((server_id, payload))
            except asyncio.QueueFull:
                pass  # slow consumer — reconcile will backfill what it missed
