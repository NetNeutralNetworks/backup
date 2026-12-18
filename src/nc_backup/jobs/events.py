"""`JobManager`'s live output, as a mixin: a job's lines, commands and status
for its subscribers, and the lifecycle and audit streams."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator
from typing import Any, TextIO

from ..util import offer_drop_oldest, replay_then_follow
from ..util import utcnow_iso as _now
from .engine import (
    redact_argv,
)
from .job import TERMINAL, Event, Job, stored_commands

logger = logging.getLogger(__name__)

# Per-subscriber buffer bounds. A stalled SSE reader gets the oldest events
# dropped instead of growing its queue without limit.
_SUBSCRIBER_BUFFER = 2048
_EVENT_BUFFER = 256


class JobEventsMixin:
    """`JobManager`'s pub/sub. Not usable on its own."""

    def _add_command(self, job: Job, phase: str, argv: list[str]) -> dict[str, Any]:
        """Record + broadcast an executed command (kept separate from output).

        Returns the recorded entry — `_exec_phase` stamps `duration_seconds`
        onto it in place when the phase exits (job.commands holds the same dict).
        """
        entry: dict[str, Any] = {
            "phase": phase,
            "argv": redact_argv(argv),
            "started_at": _now(),
        }
        self._publish(job, "command", entry)
        return entry

    def _emit_event(self, event_type: str, job: Job) -> None:
        summary = job.summary()
        if not self._config().config.api.expose_commands:
            summary.pop("commands", None)
        payload = {"type": event_type, "job": summary}
        for queue in list(self._events):
            offer_drop_oldest(queue, payload)

    def _emit_audit(self, row: dict[str, Any]) -> None:
        """Fan an audit row out to /audit/stream subscribers (thread-safe).

        record_audit runs in a sync handler (threadpool), so schedule the actual
        enqueue on the event loop — asyncio.Queue is not thread-safe.
        """
        loop = self._loop
        if loop is None:  # no loop yet ⇒ no subscribers possible
            return
        payload = {"type": "audit", "row": row}
        loop.call_soon_threadsafe(self._fanout_audit, payload)

    def _fanout_audit(self, payload: dict[str, Any]) -> None:
        for queue in list(self._audit_events):
            offer_drop_oldest(queue, payload)

    # ---- pub/sub -----------------------------------------------------------

    def _say(self, job: Job, log_file: TextIO | None, line: str) -> None:
        """A line of nc-backup's own in the job's log and stream."""
        if log_file is not None:
            log_file.write(line + "\n")
        self._publish(job, "line", line)

    def _publish(self, job: Job, kind: str, data: Any) -> None:
        if kind == "line":
            job.lines.append(data)
        elif kind == "command":
            job.commands.append(data)
        elif kind == "progress":
            # Overwrite, don't accumulate — it's an in-place redraw.
            job.progress = data
        for queue in list(job.subscribers):
            offer_drop_oldest(queue, (kind, data))

    async def event_stream(self, job: Job) -> AsyncIterator[Event]:
        """Replay the buffered lines then follow live until terminal.

        The snapshot-then-register is done without awaiting, so it is atomic
        against `_publish` on the single event loop — no lines are missed or
        duplicated.
        """
        backlog: list[Event] = [("command", c) for c in job.commands]
        backlog += [("line", line) for line in job.lines]
        if job.progress is not None:  # current bar frame, once
            backlog.append(("progress", job.progress))
        # aclosing: unsubscribe when the consumer stops, not at generator GC.
        async with contextlib.aclosing(
            replay_then_follow(
                backlog=backlog,
                status=job.status,
                terminal=TERMINAL,
                subscribers=job.subscribers,
                maxsize=_SUBSCRIBER_BUFFER,
            )
        ) as events:
            async for event in events:
                yield event

    async def replay(self, job_id: str) -> AsyncIterator[Event]:
        """Re-emit a finished job's stored log + terminal status (from disk).

        Runs on the event loop (SSE generator), so the store read and the
        whole-log read are offloaded.
        """
        store = await asyncio.to_thread(self._job_store)
        record = await asyncio.to_thread(store.get, job_id) if store else None
        if record is None:
            return
        for command in stored_commands(record):
            yield ("command", command)
        log_path = self._log_path(record["uuid"], job_id)
        if log_path is not None and log_path.exists():
            text = await asyncio.to_thread(log_path.read_text, encoding="utf-8")
            for line in text.splitlines():
                yield ("line", line)
        yield ("status", record["status"])

    def read_log(self, job_id: str) -> str | None:
        """Full log text for a job — from memory (live) or the stored file."""
        job = self._jobs.get(job_id)
        if job is not None:
            return "\n".join(job.lines)
        store = self._job_store()
        record = store.get(job_id) if store else None
        if record is None:
            return None
        log_path = self._log_path(record["uuid"], job_id)
        if log_path is not None and log_path.exists():
            return log_path.read_text(encoding="utf-8")
        return ""

    async def events(self) -> AsyncIterator[dict[str, Any]]:
        """Subscribe to the global job lifecycle stream (queued/started/finished)."""
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=_EVENT_BUFFER)
        self._events.add(queue)
        try:
            while True:
                yield await queue.get()
        finally:
            self._events.discard(queue)

    async def audit_events(self) -> AsyncIterator[dict[str, Any]]:
        """Subscribe to the audit-log stream (one event per new audit row)."""
        self._loop = asyncio.get_running_loop()  # ensure fan-out can reach us
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=_EVENT_BUFFER)
        self._audit_events.add(queue)
        try:
            while True:
                yield await queue.get()
        finally:
            self._audit_events.discard(queue)
