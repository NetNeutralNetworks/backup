"""`JobManager`'s durable side, as a mixin: the history DB with its job rows,
audit log and one-off requests, and each job's log file."""

from __future__ import annotations

import asyncio
import json
import logging
import pathlib
import sqlite3
from collections.abc import Callable
from typing import Any

from ..config import (
    state_dir,
)
from ..store import JobStore
from .job import Job, stored_commands

logger = logging.getLogger(__name__)


class JobHistoryMixin:
    """`JobManager`'s history DB and job logs. Not usable on its own."""

    def _job_store(self) -> JobStore | None:
        with self._store_init_lock:
            if not self._store_initialized:
                self._store_initialized = True
                db_path = state_dir() / "history.db"
                try:
                    db_path.parent.mkdir(parents=True, exist_ok=True)
                    self._store = JobStore(db_path)
                    # A prior crash left jobs "active" — surface it, or the
                    # interrupted runs would only be discoverable in history.
                    interrupted = self._store.recover_orphans()
                    if interrupted:
                        logger.warning(
                            "marked %d job(s) from a previous run as interrupted",
                            interrupted,
                        )
                except (OSError, sqlite3.Error) as exc:
                    logger.error(
                        "job store unavailable at %s: %s; history disabled",
                        db_path,
                        exc,
                    )
                    if self._store is not None:
                        self._store.close()
                    self._store = None
        return self._store

    @property
    def store(self) -> JobStore | None:
        """The history DB; None when it can't be opened."""
        return self._job_store()

    def record_audit(
        self,
        actor: str,
        mechanism: str,
        action: str,
        target: str | None = None,
        detail: str | None = None,
    ) -> None:
        """Append an audit row (no-op if the history DB is unavailable)."""
        store = self._job_store()
        if store is None:
            return
        try:
            row = store.record_audit(actor, mechanism, action, target, detail)
        except Exception:  # pragma: no cover - audit must never break an action
            logger.exception("could not record audit row for %s", action)
            return
        self._emit_audit(row)  # best-effort live fan-out to /audit/stream

    def list_audit(self, **kwargs: Any) -> list[dict[str, Any]]:
        store = self._job_store()
        return store.list_audit(**kwargs) if store is not None else []

    # ---- one-off (future) backups -----------------------------------------
    # Thin pass-throughs so the scheduler/router reach persistence through the
    # JobManager (the single owner of the store) rather than the store directly.

    def add_oneoff(self, *rows: dict[str, Any]) -> None:
        store = self._job_store()
        if store is None:
            raise RuntimeError("history store unavailable; cannot schedule backups")
        store.add_oneoff(*rows)

    def list_oneoff(
        self, *, status: str | None = None, limit: int | None = 200
    ) -> list[dict[str, Any]]:
        store = self._job_store()
        return store.list_oneoff(status=status, limit=limit) if store else []

    def get_oneoff(self, oneoff_id: str) -> dict[str, Any] | None:
        store = self._job_store()
        return store.get_oneoff(oneoff_id) if store else None

    def claim_oneoff(self, oneoff_id: str) -> bool:
        store = self._job_store()
        return bool(store and store.claim_oneoff(oneoff_id))

    def set_oneoff_status(
        self, oneoff_id: str, status: str, *, job_id: str | None = None
    ) -> None:
        store = self._job_store()
        if store is not None:
            store.set_oneoff_status(oneoff_id, status, job_id=job_id)

    def cancel_oneoff(self, oneoff_id: str) -> bool:
        store = self._job_store()
        return bool(store and store.cancel_oneoff(oneoff_id))

    # ---- lookups -----------------------------------------------------------

    def get(self, job_id: str) -> Job | None:
        """The live in-memory Job (for streaming/cancel), or None."""
        return self._jobs.get(job_id)

    def record(self, job_id: str) -> dict[str, Any] | None:
        """A job summary from memory (live) or the store (history); None if unknown."""
        job = self._jobs.get(job_id)
        if job is not None:
            return job.summary()
        store = self._job_store()
        if store is None:
            return None
        row = store.get(job_id)
        if row is not None:
            row["commands"] = stored_commands(row)
        return row

    def live_counts(self) -> dict[str, int]:
        """This process's live jobs by state (running/queued gauges)."""
        counts = {"running": 0, "queued": 0, "cancelling": 0}
        for job in self._jobs.values():
            if job.status in counts:
                counts[job.status] += 1
        return counts

    # Store aggregates surfaced for the metrics endpoints (the JobStore is
    # internal to the manager; these run one GROUP-BY each, no history pull).

    def job_counts(self) -> list[dict[str, Any]]:
        store = self._job_store()
        return store.counts_by_status() if store is not None else []

    def success_rates(
        self, kind: str = "backup", window: int = 20, uuid: str | None = None
    ) -> list[dict[str, Any]]:
        store = self._job_store()
        return store.vm_success_rates(kind, window, uuid) if store is not None else []

    def success_series(
        self,
        kind: str = "backup",
        *,
        since: str | None = None,
        bucket: int = 86400,
    ) -> list[dict[str, Any]]:
        store = self._job_store()
        return (
            store.success_series(kind, since=since, bucket=bucket)
            if store is not None
            else []
        )

    def queue_waits(self, kind: str = "backup") -> dict[str, float] | None:
        store = self._job_store()
        return store.queue_wait_seconds(kind) if store is not None else None

    def history(self, **filters: Any) -> list[dict[str, Any]]:
        """Newest-first job history (from the store; in-memory fallback)."""
        store = self._job_store()
        if store is not None:
            rows = store.query(**filters)
            for row in rows:  # lean list — commands only in per-job detail
                row.pop("commands", None)
            return rows
        jobs = sorted(self._jobs.values(), key=lambda j: j.created_at, reverse=True)
        limit = filters.get("limit") or 50
        summaries = [j.summary() for j in jobs[:limit]]
        for s in summaries:
            s.pop("commands", None)
        return summaries

    def _log_path(self, uuid: str, job_id: str) -> pathlib.Path | None:
        # Logs are operational artifacts kept under state_dir (like the job DB),
        # so a historical read locates them by uuid+job_id without knowing which
        # repository the job wrote to.
        return state_dir() / "logs" / uuid / f"{job_id}.log"

    async def _persist_job(
        self, job: Job, *, recurring: tuple[str, str] | None = None
    ) -> None:
        """Write the job's current state to the store, off the event loop. The row
        is snapshotted inside the single writer thread, so however concurrent
        persists interleave, a stale snapshot can never overwrite a newer one."""
        await self.persist_row(
            lambda: job.summary() | {"requested_level": job.requested_level},
            recurring=recurring,
        )

    async def _persist_jobs(self, jobs: list[Job]) -> None:
        """Write several new jobs in one transaction: all or none."""

        def write() -> None:
            store = self._job_store()
            if store is None:
                return
            rows = [j.summary() | {"requested_level": j.requested_level} for j in jobs]
            for row in rows:
                row["commands"] = json.dumps(row.get("commands") or [])
            store.upsert_many(rows)

        await asyncio.get_running_loop().run_in_executor(self._store_writer, write)

    async def persist_row(
        self,
        snapshot: Callable[[], dict[str, Any]],
        *,
        recurring: tuple[str, str] | None = None,
    ) -> None:
        """Persist an arbitrary history row (e.g. a mount) via the same single
        writer + store as jobs, so it lands in `/jobs` history and survives a
        restart. `snapshot` is called inside the writer thread for a fresh view."""

        def write() -> None:
            store = self._job_store()
            if store is None:
                return
            row = snapshot()
            row["commands"] = json.dumps(row.get("commands") or [])
            store.upsert(row, recurring=recurring)

        await asyncio.get_running_loop().run_in_executor(self._store_writer, write)

    async def persist_log(self, uuid: str, job_id: str, text: str) -> None:
        """Write the full on-disk log for an arbitrary history row (e.g. a mount)
        to the same per-VM logs dir backup/restore jobs use, so `read_log` and
        the `replay` stream serve it — and it survives eviction/restart like any
        other job's output. Best-effort: a write failure must never fail a mount."""

        def write() -> None:
            path = self._log_path(uuid, job_id)
            if path is None:
                return
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text, encoding="utf-8")
            except OSError as exc:  # pragma: no cover - best effort
                logger.warning("could not write log for %s: %s", job_id, exc)

        await asyncio.get_running_loop().run_in_executor(self._store_writer, write)

    # ---- metrics -----------------------------------------------------------

    def prune_history(self, before_ts: str) -> int:
        """Prune job rows older than `before_ts` and remove their on-disk logs."""
        store = self._job_store()
        if store is None:
            return 0
        ids = store.prune(before_ts)
        for job_id in ids:
            # The log path is keyed by uuid+job_id; the row is gone, so glob the
            # per-uuid log dirs for this id and unlink any match.
            log_root = state_dir() / "logs"
            for path in log_root.glob(f"*/{job_id}.log"):
                path.unlink(missing_ok=True)
        return len(ids)
