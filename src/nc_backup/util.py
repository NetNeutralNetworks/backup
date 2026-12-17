"""Tiny helpers shared across otherwise-unrelated modules."""

from __future__ import annotations

import asyncio
import contextlib
import datetime
import json
import subprocess
from collections.abc import AsyncIterator, Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from starlette.middleware.gzip import DEFAULT_EXCLUDED_CONTENT_TYPES

Runner = Callable[[list[str]], "subprocess.CompletedProcess[str]"]

# GZipMiddleware's settings in both services: JSON, text and the UI's files are
# compressed. Event streams are not (Starlette's own list), nor are downloads,
# which would lose their length.
GZIP_OPTIONS: dict[str, Any] = {
    "minimum_size": 1024,
    "compresslevel": 6,
    "exclude_content_types": (
        *DEFAULT_EXCLUDED_CONTENT_TYPES,
        "application/octet-stream",
    ),
}

# Concurrent hypervisor probes per sweep (discovery, hostkey scans).
MAX_PROBES = 8


def utcnow_iso() -> str:
    """Current UTC time as an ISO-8601 string (the timestamp format stored
    throughout the job/metrics/cache databases)."""
    return datetime.datetime.now(datetime.UTC).isoformat()


def iso_to_epoch(value: Any) -> float | None:
    """Parse an ISO timestamp to a UTC epoch, or None if unparseable.

    Naive values are read as UTC — every timestamp this system stores is UTC, so
    reading one as local time would silently shift it.
    """
    if not value:
        return None
    try:
        dt = datetime.datetime.fromisoformat(str(value))
    except TypeError, ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.UTC)
    return dt.timestamp()


def make_runner(timeout: float | None) -> Runner:
    """A subprocess runner with a fixed timeout: captured text output, no raise."""

    def run(argv: list[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            argv, capture_output=True, text=True, timeout=timeout, check=False
        )

    return run


def escape_like(value: str) -> str:
    """Escape SQL LIKE wildcards for use with `ESCAPE '\\'`."""
    return value.replace("\\", "\\\\").replace("%", r"\%").replace("_", r"\_")


def sse_data(line: str) -> dict | None:
    """Decode an SSE `data:` line's JSON payload; None for any other line."""
    if not line.startswith("data:"):
        return None
    try:
        return json.loads(line.removeprefix("data:").strip())
    except json.JSONDecodeError:
        return None


def probe_map(items: Sequence[Any], probe: Callable[[Any], Any]) -> list[Any]:
    """Run `probe` for every item concurrently, results in input order.

    Each probe spawns (slow, possibly timing-out) subprocesses against a
    hypervisor, so one unreachable host costs one timeout for the whole sweep
    instead of serializing behind every reachable one.
    """
    if len(items) <= 1:
        return [probe(x) for x in items]
    with ThreadPoolExecutor(max_workers=min(MAX_PROBES, len(items))) as pool:
        return list(pool.map(probe, items))


async def replay_then_follow(
    *,
    backlog: list[tuple[str, Any]],
    status: str,
    terminal: frozenset[str] | tuple[str, ...],
    subscribers: set[asyncio.Queue[Any]],
    maxsize: int,
) -> AsyncIterator[tuple[str, Any]]:
    """Replay `backlog`, then follow live events until a terminal status.

    Shared by a job's and a mount's output stream. The snapshot the caller passes
    and the subscriber registration here both happen before the first await, so on
    the single event loop they are atomic against a concurrent publish — no event
    is missed or duplicated.
    """
    queue: asyncio.Queue[Any] = asyncio.Queue(maxsize=maxsize)
    finished = status in terminal
    if finished:
        backlog = [*backlog, ("status", status)]
    else:
        subscribers.add(queue)
    try:
        for event in backlog:
            yield event
        if finished:
            return
        while True:
            event = await queue.get()
            yield event
            if event[0] == "status" and event[1] in terminal:
                return
    finally:
        subscribers.discard(queue)


def offer_drop_oldest(queue: asyncio.Queue[Any], item: Any) -> None:
    """Non-blocking enqueue; drop the oldest entry on overflow so a stalled
    subscriber (e.g. an SSE client) never blocks the producer."""
    while True:
        try:
            queue.put_nowait(item)
            return
        except asyncio.QueueFull:
            with contextlib.suppress(asyncio.QueueEmpty):
                queue.get_nowait()
