"""Background-refreshed per-VM repository breakdown, projected over the store.

The Repositories view needs used-bytes / chain-count / newest per configured
VM, which means stat-walking every file of every chain. On a high-latency
backup volume (NFS / spinning disks) that walk takes seconds, and doing it
in-band on every request both starves the event loop and floods the volume's
IOPS against running backups.

So a single background task recomputes the breakdown on a slow timer and
whenever a backup finishes (debounced), reusing an mtime-keyed `ChainSizeCache`
so unchanged chains are never re-stat'd. Each walk is also recorded (change-
deduped) as a `repository_samples` generation in the metrics store, so the view
survives a restart (rehydrated from the newest generation — no cold walk) and
usage trends fall out for free. The endpoint just returns the last snapshot.

`DiscoveryCache` is the sibling for VM discovery: it refreshes the per-VM
`vm_state` read-model (which hypervisor holds each UUID, its name + run-state)
on its own timer so the VMs list is one read-model lookup instead of a live
`virsh` fan-out per request.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime
import logging
from collections.abc import Callable
from typing import Any

from . import catalog, discovery, resource, storage
from .config import AppConfig

logger = logging.getLogger(__name__)

# Terminal job event: the only lifecycle transition that can change on-disk
# usage (a backup wrote data / retention pruned chains).
_FINISHED = "job.finished"
# Wait this long after the first finish before walking, so a burst of backups
# finishing together triggers a single refresh rather than one walk each.
_DEBOUNCE_SECONDS = 3.0
# Re-record a usage sample even when unchanged if the last one is older than
# this, so a flat series still has periodic points (keeps it sparse otherwise).
_HEARTBEAT_SECONDS = 86400.0

# Returns the MetricsStore, or None when metrics are disabled/unavailable.
MetricsGetter = Callable[[], Any]


def _now() -> str:
    return datetime.datetime.now(datetime.UTC).isoformat()


class RepositoryCache:
    """Holds and background-refreshes the `?vms=true` repository breakdown."""

    def __init__(
        self,
        config_getter: Callable[[], AppConfig],
        jobs: Any,
        *,
        metrics: MetricsGetter | None = None,
        debounce_seconds: float = _DEBOUNCE_SECONDS,
    ) -> None:
        self._config = config_getter
        self._jobs = jobs
        self._metrics = metrics or (lambda: None)
        self._debounce = debounce_seconds
        self._snapshot: dict[str, Any] | None = None
        self._chain_cache = catalog.ChainSizeCache()
        self._lock = asyncio.Lock()  # single-flight: one walk at a time
        self._wake = asyncio.Event()  # set by a finished job -> debounced refresh
        self._tasks: list[asyncio.Task[None]] = []
        # Change-dedupe state: (repository, uuid|None) -> (used_bytes, last_ts).
        self._recorded: dict[tuple[str, str | None], tuple[int, float]] = {}

    # ---- reads -------------------------------------------------------------

    async def get(self, *, refresh: bool = False) -> dict[str, Any]:
        """The latest snapshot; rehydrates from the store or walks if cold."""
        if self._snapshot is None and not refresh:
            self._rehydrate()
        if refresh or self._snapshot is None:
            await self.refresh()
        if self._snapshot is not None:
            return self._snapshot
        return {"repositories": [], "as_of": None}

    def _rehydrate(self) -> None:
        """Load the newest recorded generation as the initial snapshot."""
        store = self._metrics()
        if store is None:
            return
        try:
            snapshot = store.latest_breakdown()
        except Exception:  # a bad rehydrate must never block the first request
            logger.exception("repository cache rehydrate failed")
            return
        if snapshot.get("as_of"):
            self._snapshot = snapshot

    # ---- refresh -----------------------------------------------------------

    async def refresh(self) -> None:
        """Recompute the snapshot once. Concurrent calls coalesce to one walk."""
        before = self._snapshot
        async with self._lock:
            if self._snapshot is not before:
                return
            self._snapshot = await asyncio.to_thread(self._compute_and_record)

    def _compute_and_record(self) -> dict[str, Any]:
        """Walk every repository once, record deduped samples, return the snapshot.

        Runs single-threaded in a worker thread. One bucket per repository; a VM
        appears under each repository where it holds chains. Orphans (uuids in no
        cluster) are listed per repository too.
        """
        cfg = self._config()
        self._chain_cache.begin()  # new generation; drop deleted chains
        configured = {v.uuid for c in cfg.clusters for v in c.vms}
        ts = _now()
        buckets: list[dict[str, Any]] = []
        rows: list[dict[str, Any]] = []  # candidate metrics rows (pre-dedupe)
        for repo in cfg.repositories.repositories:
            vms: list[dict[str, Any]] = []
            repo_used = 0
            for cluster in cfg.clusters:
                for vm in cluster.vms:
                    report = catalog.vm_report(
                        repo.dir, vm.uuid, size_cache=self._chain_cache
                    )
                    if report["chains"]:  # only where the VM actually has data
                        entry = {
                            "uuid": vm.uuid, "name": vm.name, "cluster": cluster.name,
                            "repository": repo.name, **report,
                        }
                        vms.append(entry)
                        repo_used += report["used_bytes"]
                        rows.append(self._vm_row(ts, repo.name, entry))
            for orphan in catalog.list_orphans(repo.dir, configured, repository=repo.name):
                entry = {
                    "uuid": orphan["uuid"], "name": orphan["name"],
                    "cluster": orphan["cluster"], "repository": repo.name,
                    "orphan": True, "used_bytes": orphan["size_bytes"],
                    "chains": orphan["chains"], "points": orphan["points"],
                    "newest": orphan["newest"],
                }
                vms.append(entry)
                repo_used += orphan["size_bytes"]
                rows.append(self._vm_row(ts, repo.name, entry))
            buckets.append({"name": repo.name, "vms": vms})
            rows.append(self._repo_total_row(ts, repo))
        self._record(ts, rows)
        return {"repositories": buckets, "as_of": ts}

    @staticmethod
    def _vm_row(ts: str, repository: str, entry: dict[str, Any]) -> dict[str, Any]:
        return {
            "ts": ts, "repository": repository, "uuid": entry["uuid"],
            "name": entry.get("name"), "cluster": entry.get("cluster"),
            "used_bytes": entry["used_bytes"], "chains": entry.get("chains"),
            "points": entry.get("points"), "newest": entry.get("newest"),
            "orphan": 1 if entry.get("orphan") else 0,
        }

    @staticmethod
    def _repo_total_row(ts: str, repo: Any) -> dict[str, Any]:
        usage = storage.volume_usage(repo.dir)
        return {
            "ts": ts, "repository": repo.name, "uuid": None,
            "used_bytes": usage["used_bytes"], "total_bytes": usage["total_bytes"],
            "free_bytes": usage["free_bytes"],
        }

    def _record(self, ts: str, rows: list[dict[str, Any]]) -> None:
        """Persist the changed rows (usage differs, or heartbeat elapsed)."""
        store = self._metrics()
        if store is None:
            return
        now = datetime.datetime.fromisoformat(ts).timestamp()
        changed: list[dict[str, Any]] = []
        for row in rows:
            key = (row["repository"], row["uuid"])
            used = row["used_bytes"]
            prev = self._recorded.get(key)
            if prev is None or prev[0] != used or (now - prev[1]) >= _HEARTBEAT_SECONDS:
                changed.append(row)
                self._recorded[key] = (used, now)
        try:
            store.record_repository(changed)
        except Exception:  # recording must never break the walk
            logger.exception("repository sample recording failed")

    # ---- background loops --------------------------------------------------

    def start(self) -> None:
        self._tasks = [
            asyncio.create_task(self._timer_loop(), name="repository-cache-timer"),
            asyncio.create_task(self._event_loop(), name="repository-cache-events"),
            asyncio.create_task(self._debounce_loop(), name="repository-cache-debounce"),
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
            logger.exception("repository cache refresh failed")

    async def _timer_loop(self) -> None:
        self._rehydrate()  # instant view on startup; refresh below reconciles
        await self._safe_refresh()
        while True:
            await asyncio.sleep(self._config().config.system.repository_refresh_seconds)
            await self._safe_refresh()

    async def _event_loop(self) -> None:
        async for event in self._jobs.events():
            if event.get("type") == _FINISHED:
                self._wake.set()

    async def _debounce_loop(self) -> None:
        while True:
            await self._wake.wait()
            await asyncio.sleep(self._debounce)  # let a burst accumulate
            self._wake.clear()
            await self._safe_refresh()


class DiscoveryCache:
    """On-demand per-VM discovery read-model (`vm_state`).

    Locates which hypervisor currently defines each configured UUID (and its
    name + run-state) via `virsh`, and upserts that into `vm_state`, so the VMs
    list reads the last-known state instantly (surviving a restart) instead of
    fanning out `virsh` on every request.

    Discovery is refreshed only **on demand** — a cold read, an explicit
    `?refresh=true`, or opportunistically when a backup locates the VM. The
    service never probes hypervisors in the background (matching the rest of the
    system, which connects over SSH/TLS only when a request needs it), so a
    freshly started service — e.g. before its SSH key is set up — makes no
    unsolicited connections. Display-only: a backup always locates the VM live
    and never trusts this snapshot for routing.
    """

    def __init__(
        self,
        config_getter: Callable[[], AppConfig],
        *,
        metrics: MetricsGetter,
    ) -> None:
        self._config = config_getter
        self._metrics = metrics
        self._lock = asyncio.Lock()

    async def refresh_cluster(self, cluster_name: str) -> list[str]:
        """Live `virsh` fan-out for one cluster; upsert vm_state. Returns errors."""
        store = self._metrics()
        if store is None:
            return []
        async with self._lock:
            rows, errors = await asyncio.to_thread(self._probe_cluster, cluster_name)
        if rows:
            await asyncio.to_thread(store.upsert_discovery, rows)
        return errors

    def _probe_cluster(
        self, cluster_name: str
    ) -> tuple[list[dict[str, Any]], list[str]]:
        """Live `virsh` fan-out for one cluster → (vm_state rows, errors)."""
        cfg = self._config()
        cluster = next((c for c in cfg.clusters if c.name == cluster_name), None)
        if cluster is None:
            return [], []
        ts = _now()
        domains, errors = discovery.list_domains(
            cluster.hypervisors,
            cfg.config.runner.virsh_command,
            timeout=cfg.config.runner.discovery_timeout,
            ssh_dir=cfg.config.system.qemu_ssh,
            tls_dir=cfg.config.system.qemu_tls,
        )
        found = {d.uuid: d for d in domains}
        rows: list[dict[str, Any]] = []
        for d in domains:
            rows.append({
                "uuid": d.uuid, "cluster": cluster.name, "name": d.name,
                "hypervisor": d.hypervisor, "state": d.state, "discovered_at": ts,
            })
        # Configured VMs not found anywhere → mark absent (keep last-backup cols).
        for vm in cluster.vms:
            if vm.uuid not in found:
                rows.append({
                    "uuid": vm.uuid, "cluster": cluster.name, "name": vm.name,
                    "hypervisor": None, "state": "absent", "discovered_at": ts,
                })
        return rows, errors

    async def get(self, cluster_name: str) -> dict[str, Any]:
        """`vm_state` rows for a cluster; refreshes inline if the snapshot is cold."""
        store = self._metrics()
        if store is None:
            return {"domains": [], "as_of": None}
        rows = store.vm_state(cluster_name)
        if not rows:
            await self.refresh_cluster(cluster_name)
            rows = store.vm_state(cluster_name)
        as_of = max((r["discovered_at"] for r in rows if r["discovered_at"]), default=None)
        return {"domains": rows, "as_of": as_of}


class HostSampler:
    """Background sampler of backup-server CPU% and memory (local /proc only).

    Reads `/proc/stat` + `/proc/meminfo` on a timer and records `host_samples`,
    so the Metrics page can show the server's load over time. Local-only (no
    network — unlike hypervisor discovery), and best-effort: a read/write failure
    is logged and skipped, never disturbing anything else.
    """

    def __init__(
        self,
        config_getter: Callable[[], AppConfig],
        *,
        metrics: MetricsGetter,
    ) -> None:
        self._config = config_getter
        self._metrics = metrics
        self._task: asyncio.Task[None] | None = None
        self._prev_cpu: tuple[int, int] | None = None

    def start(self) -> None:
        self._task = asyncio.create_task(self._loop(), name="host-sampler")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None

    async def _loop(self) -> None:
        # Prime the CPU delta so the first recorded point is a real percentage.
        self._prev_cpu = await asyncio.to_thread(resource.read_cpu_times)
        while True:
            await asyncio.sleep(self._config().config.system.metrics_sample_seconds)
            try:
                await self._sample()
            except Exception:  # a bad sample must never kill the loop
                logger.exception("host sampler failed")

    async def _sample(self) -> None:
        store = self._metrics()
        if store is None:
            return
        cpu = await asyncio.to_thread(resource.read_cpu_times)
        mem = await asyncio.to_thread(resource.read_meminfo)
        cpu_pct: float | None = None
        if cpu is not None and self._prev_cpu is not None:
            d_total = cpu[0] - self._prev_cpu[0]
            d_idle = cpu[1] - self._prev_cpu[1]
            if d_total > 0:
                cpu_pct = max(0.0, min(100.0, 100.0 * (d_total - d_idle) / d_total))
        if cpu is not None:
            self._prev_cpu = cpu
        if cpu_pct is None and mem is None:
            return
        row = {
            "ts": _now(),
            "cpu_percent": cpu_pct,
            "mem_used_bytes": mem[1] if mem else None,
            "mem_total_bytes": mem[0] if mem else None,
        }
        await asyncio.to_thread(store.record_host, [row])
