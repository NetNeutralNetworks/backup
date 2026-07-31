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
import json
import logging
import time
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
# Minimum spacing for per-device host detail rows (disk/net/fs — multi-row per
# tick). Scalar host_samples follow metrics_sample_seconds; this bounds the
# detail tables' growth on the fine retention tier.
_DETAIL_SECONDS = 30.0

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
        bus: Any | None = None,
        debounce_seconds: float = _DEBOUNCE_SECONDS,
    ) -> None:
        self._config = config_getter
        self._jobs = jobs
        self._metrics = metrics or (lambda: None)
        self._bus = bus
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
        """Load the newest recorded generation as the initial snapshot, and seed
        the chain cache from `chain_stats` so the first walk after a restart
        re-stats only chains whose dir mtime actually changed."""
        store = self._metrics()
        if store is None:
            return
        try:
            snapshot = store.latest_breakdown()
            # A truncated read only under-seeds the mtime cache (extra re-stats
            # on the first walk); chain_stats logs the truncation itself.
            for row in store.chain_stats()[0]:
                if row.get("mtime") is None:
                    continue
                self._chain_cache.put(
                    (row["uuid"], row["rotation"], row["chain"]),
                    row["mtime"],
                    {
                        "rotation": row["rotation"],
                        "chain": row["chain"],
                        "size_bytes": row["size_bytes"],
                        "points": row["points"],
                        "restore_points": row["restore_points"],
                        "disks": row["disks"],
                        "modified": row["modified"],
                        "mtime": row["mtime"],
                    },
                )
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
            self._snapshot, changed = await asyncio.to_thread(self._compute_and_record)
        # Loop-side publish (MetricsBus is loop-only): usage charts live-update.
        if self._bus is not None and changed:
            self._bus.publish(
                "repository", {"as_of": self._snapshot["as_of"], "rows": changed}
            )

    def _compute_and_record(self) -> tuple[dict[str, Any], list[dict[str, Any]]]:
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
        chain_rows: list[dict[str, Any]] = []  # chain_stats write-through
        seen: dict[str, set[tuple[str, str, str]]] = {}  # repo -> chains on disk
        for repo in cfg.repositories.repositories:
            vms: list[dict[str, Any]] = []
            repo_seen = seen.setdefault(repo.name, set())
            for cluster in cfg.clusters:
                for vm in cluster.vms:
                    chains = catalog.list_chains(
                        repo.dir, vm.uuid, size_cache=self._chain_cache
                    )
                    if not chains:  # only where the VM actually has data
                        continue
                    report = catalog.vm_report(repo.dir, vm.uuid, chains=chains)
                    entry = {
                        "uuid": vm.uuid,
                        "name": vm.name,
                        "cluster": cluster.name,
                        "repository": repo.name,
                        **report,
                    }
                    vms.append(entry)
                    rows.append(self._vm_row(ts, repo.name, entry))
                    self._collect_chains(
                        repo.name, vm.uuid, chains, chain_rows, repo_seen
                    )
            for orphan in catalog.list_orphans(
                repo.dir,
                configured,
                repository=repo.name,
                size_cache=self._chain_cache,
            ):
                entry = {
                    "uuid": orphan["uuid"],
                    "name": orphan["name"],
                    "cluster": orphan["cluster"],
                    "repository": repo.name,
                    "orphan": True,
                    "used_bytes": orphan["size_bytes"],
                    "chains": orphan["chains"],
                    "points": orphan["points"],
                    "newest": orphan["newest"],
                    "oldest": orphan["oldest"],
                }
                vms.append(entry)
                rows.append(self._vm_row(ts, repo.name, entry))
                # Repeat listing is cache-hits only (same generation).
                self._collect_chains(
                    repo.name,
                    orphan["uuid"],
                    catalog.list_chains(
                        repo.dir, orphan["uuid"], size_cache=self._chain_cache
                    ),
                    chain_rows,
                    repo_seen,
                )
            buckets.append({"name": repo.name, "vms": vms})
            rows.append(self._repo_total_row(ts, repo))
        changed = self._record(ts, rows)
        self._record_chains(chain_rows, seen)
        return {"repositories": buckets, "as_of": ts}, changed

    @staticmethod
    def _collect_chains(
        repository: str,
        uuid: str,
        chains: list[dict[str, Any]],
        chain_rows: list[dict[str, Any]],
        repo_seen: set[tuple[str, str, str]],
    ) -> None:
        """Accumulate chain_stats write-through rows + the reconcile key set."""
        for c in chains:
            repo_seen.add((uuid, c["rotation"], c["chain"]))
            chain_rows.append(
                {
                    "repository": repository,
                    "uuid": uuid,
                    "rotation": c["rotation"],
                    "chain": c["chain"],
                    "mtime": c.get("mtime"),
                    "size_bytes": c["size_bytes"],
                    "points": c["points"],
                    "restore_points": c["restore_points"],
                    "disks": c["disks"],
                    "modified": c["modified"],
                }
            )

    def _record_chains(
        self,
        chain_rows: list[dict[str, Any]],
        seen: dict[str, set[tuple[str, str, str]]],
    ) -> None:
        """Persist walk-owned chain_stats columns + drop rows for deleted chains."""
        store = self._metrics()
        if store is None:
            return
        try:
            store.upsert_chain_walk(chain_rows)
            for repository, repo_seen in seen.items():
                store.reconcile_chains(repository, repo_seen)
        except Exception:  # recording must never break the walk
            logger.exception("chain stats recording failed")

    @staticmethod
    def _vm_row(ts: str, repository: str, entry: dict[str, Any]) -> dict[str, Any]:
        return {
            "ts": ts,
            "repository": repository,
            "uuid": entry["uuid"],
            "name": entry.get("name"),
            "cluster": entry.get("cluster"),
            "used_bytes": entry["used_bytes"],
            "chains": entry.get("chains"),
            "points": entry.get("points"),
            "newest": entry.get("newest"),
            "oldest": entry.get("oldest"),
            "orphan": 1 if entry.get("orphan") else 0,
        }

    @staticmethod
    def _repo_total_row(ts: str, repo: Any) -> dict[str, Any]:
        usage = storage.volume_usage(repo.dir)
        return {
            "ts": ts,
            "repository": repo.name,
            "uuid": None,
            "used_bytes": usage["used_bytes"],
            "total_bytes": usage["total_bytes"],
            "free_bytes": usage["free_bytes"],
        }

    def _record(self, ts: str, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Persist the changed rows (usage differs, or heartbeat elapsed).

        Returns the changed rows for SSE fan-out."""
        store = self._metrics()
        if store is None:
            return []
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
        return changed

    # ---- background loops --------------------------------------------------

    def start(self) -> None:
        self._tasks = [
            asyncio.create_task(self._timer_loop(), name="repository-cache-timer"),
            asyncio.create_task(self._event_loop(), name="repository-cache-events"),
            asyncio.create_task(
                self._debounce_loop(), name="repository-cache-debounce"
            ),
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
        # On-demand hypervisor reachability, cached per cluster with a TTL so a
        # page view probes at most once per window (no background probing). The
        # TTL is read from config per call (system.hypervisor_status_ttl_seconds).
        self._reach: dict[str, tuple[float, dict[str, Any]]] = {}
        self._reach_lock = asyncio.Lock()

    async def cluster_reachability(self, cluster_name: str) -> dict[str, Any]:
        """Per-hypervisor libvirt reachability for a cluster, TTL-cached.

        Solicited (called when the UI shows the cluster), never from a background
        loop. Returns ``{"as_of", "hypervisors": {name: {status, error}}}``.
        """
        ttl = self._config().config.system.hypervisor_status_ttl_seconds

        def fresh(entry: tuple[float, dict[str, Any]] | None) -> bool:
            return entry is not None and ttl > 0 and time.monotonic() - entry[0] < ttl

        cached = self._reach.get(cluster_name)
        if fresh(cached):
            return cached[1]
        async with self._reach_lock:
            cached = self._reach.get(cluster_name)  # another waiter may have filled it
            if fresh(cached):
                return cached[1]
            result = await asyncio.to_thread(self._probe_reachability, cluster_name)
            self._reach[cluster_name] = (time.monotonic(), result)
            return result

    def _probe_reachability(self, cluster_name: str) -> dict[str, Any]:
        cfg = self._config()
        cluster = next((c for c in cfg.clusters if c.name == cluster_name), None)
        if cluster is None:
            return {"as_of": _now(), "hypervisors": {}}
        statuses = discovery.probe_reachability(
            cluster.hypervisors,
            cfg.config.runner.virsh_command,
            timeout=cfg.config.runner.discovery_timeout,
            ssh_dir=cfg.config.system.qemu_ssh,
            tls_dir=cfg.config.system.qemu_tls,
        )
        return {"as_of": _now(), "hypervisors": statuses}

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
            rows.append(
                {
                    "uuid": d.uuid,
                    "cluster": cluster.name,
                    "name": d.name,
                    "hypervisor": d.hypervisor,
                    "state": d.state,
                    "discovered_at": ts,
                }
            )
        # Configured VMs not found anywhere → mark absent (keep last-backup cols).
        for vm in cluster.vms:
            if vm.uuid not in found:
                rows.append(
                    {
                        "uuid": vm.uuid,
                        "cluster": cluster.name,
                        "name": vm.name,
                        "hypervisor": None,
                        "state": "absent",
                        "discovered_at": ts,
                    }
                )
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
        as_of = max(
            (r["discovered_at"] for r in rows if r["discovered_at"]), default=None
        )
        return {"domains": rows, "as_of": as_of}


class HostSampler:
    """Background sampler of backup-server load (local /proc, /sys, statvfs).

    Scalars — CPU%/iowait%/per-core, memory+swap, load average, proc counts,
    context switches, the service's own CPU/RSS/fds — are recorded to
    `host_samples` every `metrics_sample_seconds`. Per-device disk/network/
    filesystem detail is recorded at most every `_DETAIL_SECONDS` (multi-row
    per tick — the spacing bounds DB growth). Local-only and best-effort: a
    read/write failure is logged and skipped, never disturbing anything else.
    """

    def __init__(
        self,
        config_getter: Callable[[], AppConfig],
        *,
        metrics: MetricsGetter,
        bus: Any | None = None,
    ) -> None:
        self._config = config_getter
        self._metrics = metrics
        self._bus = bus  # live-sample fan-out (SSE /metrics/stream)
        self._task: asyncio.Task[None] | None = None
        self._prev_stat: dict[str, Any] | None = None
        self._prev_t = 0.0
        self._prev_service: tuple[float, float] | None = None  # (cpu_s, mono_t)
        self._last_detail = 0.0

    def start(self) -> None:
        self._task = asyncio.create_task(self._loop(), name="host-sampler")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None

    async def _loop(self) -> None:
        # Prime the deltas so the first recorded point has real percentages.
        await asyncio.to_thread(self._prime)
        while True:
            await asyncio.sleep(self._config().config.system.metrics_sample_seconds)
            try:
                await self._sample()
            except Exception:  # a bad sample must never kill the loop
                logger.exception("host sampler failed")

    def _prime(self) -> None:
        self._prev_stat = resource.read_stat_full()
        self._prev_t = time.monotonic()
        svc = resource.service_stats()
        if svc is not None:
            self._prev_service = (float(svc["cpu_seconds"]), self._prev_t)

    async def _sample(self) -> None:
        store = self._metrics()
        if store is None:
            return
        row, detail = await asyncio.to_thread(self._collect)
        if row is not None:
            await asyncio.to_thread(store.record_host, [row])
            if self._bus is not None:
                self._bus.publish("host", row)
        if detail is not None:
            await asyncio.to_thread(store.record_host_detail, *detail)
            if self._bus is not None:
                disks, nets, fs = detail
                self._bus.publish(
                    "host_detail", {"disks": disks, "nets": nets, "fs": fs}
                )

    def _collect(
        self,
    ) -> tuple[
        dict[str, Any] | None,
        tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]] | None,
    ]:
        """One reading: the scalar host row + (spaced) per-device detail rows."""
        now = time.monotonic()
        ts = _now()
        row: dict[str, Any] = {"ts": ts}
        stat = resource.read_stat_full()
        if stat is not None:
            prev, dt_wall = self._prev_stat, now - self._prev_t
            if prev is not None:
                d_total = stat["total"] - prev["total"]
                if d_total > 0:
                    d_idle = stat["idle"] - prev["idle"]
                    d_iowait = stat["iowait"] - prev["iowait"]
                    row["cpu_percent"] = _pct(d_total - d_idle - d_iowait, d_total)
                    row["iowait_percent"] = _pct(d_iowait, d_total)
                    cores = [
                        round(_pct((t1 - t0) - (i1 - i0), t1 - t0), 1)
                        if t1 > t0
                        else 0.0
                        for (t1, i1), (t0, i0) in zip(stat["cores"], prev["cores"])
                    ]
                    if cores:
                        row["core_percents"] = json.dumps(cores)
                if "ctxt" in stat and "ctxt" in prev and dt_wall > 0:
                    row["ctxt_per_second"] = (stat["ctxt"] - prev["ctxt"]) / dt_wall
            row["procs_running"] = stat.get("procs_running")
            row["procs_blocked"] = stat.get("procs_blocked")
            self._prev_stat = stat
            self._prev_t = now
        mem = resource.read_meminfo_full()
        if mem is not None:
            row.update(
                {
                    "mem_total_bytes": mem["mem_total"],
                    "mem_used_bytes": mem["mem_used"],
                    "mem_cached_bytes": mem["mem_cached"],
                    "swap_total_bytes": mem["swap_total"],
                    "swap_used_bytes": mem["swap_used"],
                }
            )
        load = resource.read_loadavg()
        if load is not None:
            row["load1"], row["load5"], row["load15"] = load
        svc = resource.service_stats()
        if svc is not None:
            row["service_rss_bytes"] = svc["rss_bytes"]
            row["service_fds"] = svc["fds"]
            if self._prev_service is not None and now > self._prev_service[1]:
                row["service_cpu_percent"] = _pct(
                    float(svc["cpu_seconds"]) - self._prev_service[0],
                    now - self._prev_service[1],
                )
            self._prev_service = (float(svc["cpu_seconds"]), now)
        detail = None
        if now - self._last_detail >= _DETAIL_SECONDS:
            self._last_detail = now
            disks = [{"ts": ts, **d} for d in resource.read_diskstats()]
            nets = [{"ts": ts, **d} for d in resource.read_netdev()]
            fs: list[dict[str, Any]] = []
            mounts = {"/"} | {
                str(r.dir) for r in self._config().repositories.repositories
            }
            for mount in sorted(mounts):
                usage = resource.read_fs_usage(mount)
                if usage is not None:
                    fs.append({"ts": ts, "mount": mount, **usage})
            detail = (disks, nets, fs)
        return (row if len(row) > 1 else None), detail


def _pct(part: float, whole: float) -> float:
    """part/whole as a clamped 0–100 percentage."""
    if whole <= 0:
        return 0.0
    return max(0.0, min(100.0, 100.0 * part / whole))
