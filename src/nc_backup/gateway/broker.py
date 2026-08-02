"""In-process pub/sub fanning live fleet events out to browser SSE clients.

Ingest publishes here after upserting an event; the `/fleet/*/stream` endpoints
subscribe, so an "all servers" view updates without the browser polling every
backend. Single event loop, so no locking. A subscriber that can't keep up has
events dropped rather than stalling ingest — the periodic reconcile backfills them.
"""

from __future__ import annotations

import asyncio

# SSE channel names (also the wire key each event is wrapped under).
_CHANNELS = ("jobs", "audit")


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
