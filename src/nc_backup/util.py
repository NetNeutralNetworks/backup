"""Tiny helpers shared across otherwise-unrelated modules."""

from __future__ import annotations

import asyncio
import contextlib
import datetime
import json
import subprocess
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from typing import Any

Runner = Callable[[list[str]], "subprocess.CompletedProcess[str]"]

# Concurrent hypervisor probes per sweep (discovery, hostkey scans).
MAX_PROBES = 8


def utcnow_iso() -> str:
    """Current UTC time as an ISO-8601 string (the timestamp format stored
    throughout the job/metrics/cache databases)."""
    return datetime.datetime.now(datetime.UTC).isoformat()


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
