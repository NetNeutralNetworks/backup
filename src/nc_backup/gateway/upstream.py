"""Following a backend's SSE endpoint, with reconnect.

Shared by the fleet ingest (jobs/audit) and the metrics relay: both authenticate
with a freshly minted assertion, stream until the connection drops, and retry.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable

import httpx2 as httpx

from ..auth.security import ASSERTION_HEADER

logger = logging.getLogger(__name__)

_API = "/api/v1"


async def follow_sse(
    client: httpx.AsyncClient,
    path: str,
    *,
    mint: Callable[[], str | None],
    on_line: Callable[[str], Awaitable[None]],
    backoff: float,
    describe: str,
    on_connect: Callable[[bool], None] | None = None,
) -> None:
    """Stream `path` line by line into `on_line`, reconnecting forever.

    The assertion is re-minted per attempt so a reconnect never presents an
    expired one; `None` means no signing key, so back off and retry rather than
    hammering a backend we cannot authenticate to. `on_connect` toggles a
    liveness flag for the UI. Cancellation propagates; every other error is a
    reconnect.
    """
    while True:
        try:
            token = mint()
            if token is None:
                await asyncio.sleep(backoff)
                continue
            async with client.stream(
                "GET",
                _API + path,
                headers={ASSERTION_HEADER: token, "accept": "text/event-stream"},
                timeout=httpx.Timeout(30.0, read=None),
            ) as resp:
                resp.raise_for_status()
                if on_connect is not None:
                    on_connect(True)
                async for line in resp.aiter_lines():
                    await on_line(line)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — reconnect on any drop
            logger.debug("%s dropped: %s", describe, exc)
        finally:
            if on_connect is not None:
                on_connect(False)
        await asyncio.sleep(backoff)
