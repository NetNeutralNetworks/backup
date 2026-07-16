"""Background-refreshed snapshot of the per-VM storage breakdown.

The Storage view needs used-bytes / chain-count / newest per configured VM,
which means stat-walking every file of every chain. On a high-latency backup
volume (NFS / spinning disks) that walk takes seconds, and doing it in-band on
every request both starves the event loop (many stat-churning threads vs the
one asyncio loop thread, under a single GIL) and floods the volume's IOPS
against running backups.

This module moves that walk off the request path: a single background task
recomputes the breakdown on a slow timer and whenever a backup finishes
(debounced), reusing an mtime-keyed `ChainSizeCache` so unchanged chains are
never re-stat'd. The endpoint just returns the last snapshot — instantly, and
without ever fanning out threads.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime
import logging
from collections.abc import Callable
from typing import Any

from . import catalog
from .config import AppConfig

logger = logging.getLogger(__name__)

# Terminal job event: the only lifecycle transition that can change on-disk
# usage (a backup wrote data / retention pruned chains).
_FINISHED = "job.finished"
# Wait this long after the first finish before walking, so a burst of backups
# finishing together triggers a single refresh rather than one walk each.
_DEBOUNCE_SECONDS = 3.0


class StorageCache:
    """Holds and background-refreshes the `?vms=true` storage breakdown."""

    def __init__(
        self,
        config_getter: Callable[[], AppConfig],
        jobs: Any,
        *,
        debounce_seconds: float = _DEBOUNCE_SECONDS,
    ) -> None:
        self._config = config_getter
        self._jobs = jobs
        self._debounce = debounce_seconds
        self._snapshot: dict[str, Any] | None = None
        self._chain_cache = catalog.ChainSizeCache()
        self._lock = asyncio.Lock()  # single-flight: one walk at a time
        self._wake = asyncio.Event()  # set by a finished job -> debounced refresh
        self._tasks: list[asyncio.Task[None]] = []

    # ---- reads -------------------------------------------------------------

    async def get(self, *, refresh: bool = False) -> dict[str, Any]:
        """The latest snapshot; computes one inline if cold (or `refresh`)."""
        if refresh or self._snapshot is None:
            await self.refresh()
        if self._snapshot is not None:
            return self._snapshot
        return {"repositories": [], "as_of": None}

    # ---- refresh -----------------------------------------------------------

    async def refresh(self) -> None:
        """Recompute the snapshot once. Concurrent calls coalesce to one walk."""
        # Capture the current snapshot before contending for the lock. A plain
        # `if locked()` check-then-acquire has a gap: two callers that both
        # arrive before either acquires would each run a full walk. Instead,
        # once we hold the lock, if the snapshot changed while we waited another
        # caller already walked — reuse it rather than walking the volume again.
        before = self._snapshot
        async with self._lock:
            if self._snapshot is not before:
                return
            self._snapshot = await asyncio.to_thread(self._compute)

    def _compute(self) -> dict[str, Any]:
        """Walk every repository once (single-threaded, in a worker thread).

        One bucket per repository; a VM appears under each repository where it
        holds chains (its backups may span repositories). Orphans (uuids in no
        cluster) are listed per repository too.
        """
        cfg = self._config()
        self._chain_cache.begin()  # new generation; drop deleted chains
        configured = {v.uuid for c in cfg.clusters for v in c.vms}
        buckets: list[dict[str, Any]] = []
        for repo in cfg.repositories.repositories:
            vms: list[dict[str, Any]] = []
            for cluster in cfg.clusters:
                for vm in cluster.vms:
                    report = catalog.vm_report(
                        repo.dir, vm.uuid, size_cache=self._chain_cache
                    )
                    if report["chains"]:  # only where the VM actually has data
                        vms.append({
                            "uuid": vm.uuid, "name": vm.name, "cluster": cluster.name,
                            "repository": repo.name, **report,
                        })
            for orphan in catalog.list_orphans(repo.dir, configured, repository=repo.name):
                vms.append({
                    "uuid": orphan["uuid"], "name": orphan["name"],
                    "cluster": orphan["cluster"], "repository": repo.name,
                    "orphan": True, "used_bytes": orphan["size_bytes"],
                    "chains": orphan["chains"], "points": orphan["points"],
                    "newest": orphan["newest"],
                })
            buckets.append({"name": repo.name, "vms": vms})
        return {
            "repositories": buckets,
            "as_of": datetime.datetime.now(datetime.UTC).isoformat(),
        }

    # ---- background loops --------------------------------------------------

    def start(self) -> None:
        """Launch the timer, the job-event consumer and the debounce worker."""
        self._tasks = [
            asyncio.create_task(self._timer_loop(), name="storage-cache-timer"),
            asyncio.create_task(self._event_loop(), name="storage-cache-events"),
            asyncio.create_task(self._debounce_loop(), name="storage-cache-debounce"),
        ]

    async def stop(self) -> None:
        for task in self._tasks:
            task.cancel()
        for task in self._tasks:
            with contextlib.suppress(asyncio.CancelledError):
                await task
        self._tasks = []

    async def _safe_refresh(self) -> None:
        try:
            await self.refresh()
        except Exception:  # a bad walk must never kill the loop
            logger.exception("storage cache refresh failed")

    async def _timer_loop(self) -> None:
        await self._safe_refresh()  # warm the cache at startup
        while True:
            await asyncio.sleep(self._config().config.system.storage_refresh_seconds)
            await self._safe_refresh()

    async def _event_loop(self) -> None:
        """Flag a refresh whenever a job finishes (backups change usage)."""
        async for event in self._jobs.events():
            if event.get("type") == _FINISHED:
                self._wake.set()

    async def _debounce_loop(self) -> None:
        while True:
            await self._wake.wait()
            await asyncio.sleep(self._debounce)  # let a burst accumulate
            self._wake.clear()
            await self._safe_refresh()
