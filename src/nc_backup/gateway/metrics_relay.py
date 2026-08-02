"""On-demand relay of each backend's /metrics/stream to browser SSE clients.

Host and repository telemetry is high-frequency and never stored, so unlike the
always-on ingest streams the gateway holds an upstream connection only **while a
browser is watching**. Subscriptions are reference-counted per server: the first
viewer opens it, the last to leave closes it. Idle → zero upstream connections.

Each event is tagged with `server_id` and fanned out to the matching subscribers
(bounded queue, drop-on-full, so a slow client never stalls the relay). Upstream
authenticates as a fixed least-privilege metrics-read identity, re-minted on
reconnect.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable

import httpx2 as httpx

from ..util import sse_data
from .upstream import follow_sse

logger = logging.getLogger(__name__)

# follow_sse prepends the /api/v1 prefix.
_PATH = "/metrics/stream"
_BACKOFF = 5.0  # seconds between reconnect attempts


class MetricsRelay:
    def __init__(
        self,
        *,
        clients: dict[str, httpx.AsyncClient],
        mint_assertion: Callable[[str, str, str], str | None],
        servers: list[str],
        user: str,
        role: str,
        maxsize: int = 256,
    ) -> None:
        self._clients = clients
        self._mint = mint_assertion
        self._servers = list(servers)
        self._user = user
        self._role = role
        self._maxsize = maxsize
        self._subs: dict[asyncio.Queue, set[str]] = {}  # subscriber → wanted servers
        self._refcount: dict[str, int] = {}  # server → live viewers
        self._tasks: dict[str, asyncio.Task] = {}  # server → upstream task

    def subscribe(self, scope: list[str] | None) -> asyncio.Queue:
        """Register a browser subscriber; open upstreams it newly needs.

        `scope=None` means all configured servers. Must be called on the event
        loop (starts tasks)."""
        want = set(scope) if scope is not None else set(self._servers)
        want &= set(self._servers)
        q: asyncio.Queue = asyncio.Queue(maxsize=self._maxsize)
        self._subs[q] = want
        for sid in want:
            self._refcount[sid] = self._refcount.get(sid, 0) + 1
            if self._refcount[sid] == 1:  # first viewer → open the upstream
                self._tasks[sid] = asyncio.create_task(self._upstream(sid))
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        """Drop a subscriber; close any upstream that now has no viewers."""
        for sid in self._subs.pop(q, set()):
            n = self._refcount.get(sid, 0) - 1
            if n <= 0:
                self._refcount.pop(sid, None)
                task = self._tasks.pop(sid, None)
                if task is not None:
                    task.cancel()
            else:
                self._refcount[sid] = n

    def _publish(self, server_id: str, event: dict) -> None:
        for q, want in list(self._subs.items()):
            if server_id in want:
                try:
                    q.put_nowait(event)
                except asyncio.QueueFull:
                    pass  # slow client — drop rather than stall the relay

    async def _upstream(self, server_id: str) -> None:
        """Follow one backend's /metrics/stream while it has viewers; reconnect on drop."""
        client = self._clients.get(server_id)
        if client is None:
            return

        async def _on_line(line: str) -> None:
            payload = sse_data(line)
            if payload is not None:
                self._publish(server_id, {"server_id": server_id, **payload})

        await follow_sse(
            client,
            _PATH,
            mint=lambda: self._mint(server_id, self._user, self._role),
            on_line=_on_line,
            backoff=_BACKOFF,
            describe=f"metrics relay for {server_id}",
        )

    async def aclose(self) -> None:
        for task in self._tasks.values():
            task.cancel()
        for task in list(self._tasks.values()):
            try:
                await task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001 — teardown
                pass
        self._tasks.clear()
        self._subs.clear()
        self._refcount.clear()
