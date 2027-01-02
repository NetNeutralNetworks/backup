"""Metrics / trends read API.

Serves the derived time-series recorded by `metrics.MetricsStore`: per-job
resource series (Disk + Network) for the job page, per-repository and per-VM
usage over time, per-VM backup-speed summaries, host + per-device series,
compute-once chain stats, and a windowed throughput feed for the dashboard.
All read-only; the data is disposable (never source of truth).

`GET /metrics/prometheus` renders the current state in Prometheus/OpenMetrics
text exposition for external scrapers (behind the same mTLS as every route —
present the metrics client cert minted by `nbctl pki init`).

The whole router requires `metrics.read`, held by the `metrics` cert's role and
by viewer/operator/admin — so a scrape identity reaches these routes and nothing
else.
"""

from __future__ import annotations

import asyncio
import contextlib
from http import HTTPStatus
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import PlainTextResponse
from fastapi.sse import EventSourceResponse
from pydantic import BaseModel, ConfigDict

from ..auth.rbac import Permission
from ..auth.security import require_perm
from ..metrics.prometheus import PROM_CONTENT_TYPE, render_prometheus
from ..repository import storage
from .errors import errors
from .common import Cursor, Since, Until, VmUuidFilter, effective
from .jobs import JobKind

router = APIRouter(
    prefix="/api/v1",
    tags=["metrics"],
    dependencies=[Depends(require_perm(Permission.METRICS_READ))],
    responses=errors(503),
)


class _Row(BaseModel):
    """Store-row mirror: known columns typed; a column added to the store later
    still passes through (these payloads feed gateway snapshot ingest)."""

    model_config = ConfigDict(extra="allow")


class BackupSummaryRow(_Row):
    """One `backup_summary` row (a finished job's coarse aggregate)."""

    job_id: str
    uuid: str | None
    repository: str | None
    level: str | None
    ts: str
    duration_seconds: float | None
    fstype: str | None
    block_io: int | None
    net_in_bytes: int | None
    net_out_bytes: int | None
    disk_read_bytes: int | None
    disk_write_bytes: int | None
    avg_disk_write_bps: float | None
    peak_disk_write_bps: float | None
    avg_net_bps: float | None
    peak_net_bps: float | None
    kind: str | None
    logical_bytes: int | None
    stored_bytes: int | None
    compression_ratio: float | None
    verify_seconds: float | None


class BackupSamples(BaseModel):
    samples: list[BackupSummaryRow]
    next_cursor: str | None = None  # set on a full page across VMs


class ChainStatsRow(_Row):
    repository: str
    uuid: str
    rotation: str
    chain: str
    mtime: float | None
    size_bytes: int | None
    points: int | None
    restore_points: list[str] | None
    disks: list[str] | None
    modified: str | None
    logical_bytes: int | None
    stored_bytes: int | None
    compression_ratio: float | None
    computed_at: str | None


class ChainStats(BaseModel):
    chains: list[ChainStatsRow]
    truncated: bool  # the row cap dropped the oldest chains


class HostSampleRow(_Row):
    ts: str
    cpu_percent: float | None
    mem_used_bytes: int | None
    mem_total_bytes: int | None
    mem_cached_bytes: int | None
    swap_total_bytes: int | None
    swap_used_bytes: int | None
    load1: float | None
    load5: float | None
    load15: float | None
    iowait_percent: float | None
    procs_running: int | None
    procs_blocked: int | None
    ctxt_per_second: float | None
    service_cpu_percent: float | None
    service_rss_bytes: int | None
    service_fds: int | None
    core_percents: list[float] | None = None  # only with ?cores=true


class HostSamples(BaseModel):
    samples: list[HostSampleRow]


class HostDiskRow(_Row):
    ts: str
    device: str
    read_bytes: int | None
    write_bytes: int | None
    reads: int | None
    writes: int | None
    read_time_ms: int | None
    write_time_ms: int | None
    io_time_ms: int | None
    weighted_io_time_ms: int | None
    in_flight: int | None


class HostDiskSamples(BaseModel):
    samples: list[HostDiskRow]


class HostNetRow(_Row):
    ts: str
    iface: str
    rx_bytes: int | None
    tx_bytes: int | None
    rx_packets: int | None
    tx_packets: int | None
    rx_errs: int | None
    tx_errs: int | None
    rx_drop: int | None
    tx_drop: int | None


class HostNetSamples(BaseModel):
    samples: list[HostNetRow]


class HostFsRow(_Row):
    ts: str
    mount: str
    total_bytes: int | None
    used_bytes: int | None
    free_bytes: int | None
    inodes_total: int | None
    inodes_free: int | None


class HostFsSamples(BaseModel):
    samples: list[HostFsRow]


class ResourceRow(_Row):
    """A running job's per-process counters (cumulative from process start)."""

    ts: str
    uuid: str | None
    rchar: int | None
    wchar: int | None
    read_bytes: int | None
    write_bytes: int | None
    sock_rx: int | None
    sock_tx: int | None
    cpu_seconds: float | None
    rss_bytes: int | None


class JobMetrics(BaseModel):
    job_id: str
    samples: list[ResourceRow]
    summary: BackupSummaryRow | None
    block_io: bool | None  # which disk stream is meaningful (see docstring)
    fstype: str | None


class ThroughputSamples(BaseModel):
    samples: list[ResourceRow]


class RepoSeriesPoint(BaseModel):
    ts: str
    used_bytes: int


class RepoLatest(BaseModel):
    ts: str
    used_bytes: int
    total_bytes: int | None
    free_bytes: int | None


class RepoSeries(BaseModel):
    repository: str
    latest: RepoLatest
    days_until_full: float | None
    samples: list[RepoSeriesPoint]


class RepoSeriesList(BaseModel):
    repositories: list[RepoSeries]


class RepoForecast(BaseModel):
    repository: str
    growth_bytes_per_day: float | None
    days_until_full: float | None
    as_of: str | None = None  # absent when there is too little data
    window_days: int | None = None


class RepoForecastList(BaseModel):
    forecasts: list[RepoForecast]


class RepoIo(BaseModel):
    repository: str
    device: str | None  # None: network-backed / unresolvable / unknown name
    source: str | None
    fstype: str | None
    block_io: bool | None
    slaves: list[str]
    samples: list[HostDiskRow]


class SuccessRate(BaseModel):
    uuid: str | None
    total: int
    succeeded: int
    success_ratio: float | None


class JobCount(BaseModel):
    kind: str | None
    status: str | None
    count: int


class QueueWait(BaseModel):
    avg_seconds: float
    max_seconds: float


class SuccessMetrics(BaseModel):
    window: int
    rates: list[SuccessRate]
    counts: list[JobCount]
    queue_wait: QueueWait | None


class SuccessBucket(BaseModel):
    ts: str  # bucket start
    total: int
    succeeded: int


class SuccessSeries(BaseModel):
    bucket: int  # bucket width, seconds
    samples: list[SuccessBucket]


class VmStateRow(_Row):
    uuid: str
    cluster: str | None
    name: str | None
    hypervisor: str | None
    state: str | None
    discovered_at: str | None
    last_backup_at: str | None
    last_backup_status: str | None
    last_backup_level: str | None
    last_backup_job_id: str | None
    last_backup_ok_at: str | None  # last succeeded/skipped backup
    last_verify_at: str | None
    last_verify_status: str | None
    last_verify_job_id: str | None
    last_restore_at: str | None
    last_restore_status: str | None
    last_restore_level: str | None
    last_restore_job_id: str | None
    last_mount_at: str | None
    last_mount_status: str | None
    last_mount_job_id: str | None


class ChainRollupRow(_Row):
    repository: str
    uuid: str
    chains: int
    points: int | None
    size_bytes: int | None
    logical_bytes: int | None
    stored_bytes: int | None
    oldest_chain: str | None
    newest_chain: str | None
    newest_modified: str | None
    compression_ratio: float | None


class VmMetrics(BaseModel):
    uuid: str
    state: VmStateRow | None
    chains: list[ChainRollupRow]
    success: SuccessRate | None


class VmMetricsList(BaseModel):
    vms: list[VmMetrics]


class VmRepoPoint(_Row):
    ts: str
    uuid: str
    repository: str
    used_bytes: int | None
    chains: int | None
    points: int | None


class VmRepoSamples(BaseModel):
    samples: list[VmRepoPoint]


def _store(request: Request) -> Any:
    store = request.app.state.metrics()
    if store is None:
        raise HTTPException(HTTPStatus.SERVICE_UNAVAILABLE, "metrics are disabled")
    return store


async def _samples(request: Request, method: str, *args: Any, **kwargs: Any) -> Any:
    """`{"samples": ...}` from a MetricsStore series method, run off the loop.

    Signatures stay explicit on each route so FastAPI still derives the query
    parameters and OpenAPI schema from them; only the shared body lives here.
    """
    store = _store(request)
    return {
        "samples": await asyncio.to_thread(
            lambda: getattr(store, method)(*args, **kwargs)
        )
    }


@router.get("/metrics/backups", response_model=BackupSamples)
async def backup_metrics(
    request: Request,
    uuid: VmUuidFilter = None,
    kind: JobKind | None = None,
    since: Since = None,
    until: Until = None,
    limit: int = Query(20, ge=1, le=500, description="Max rows (newest first)."),
    cursor: Cursor = None,
) -> dict[str, Any]:
    """Return the newest `limit` summaries across VMs, or the full series
    for one `uuid`. Across VMs a full page carries `next_cursor`: pass it
    back for the next (older) page."""
    store = _store(request)
    if uuid:
        samples = await asyncio.to_thread(
            lambda: store.summary_series(uuid, since=since, until=until, kind=kind)
        )
        return {"samples": samples}
    after = cursor.rpartition("|") if cursor is not None else None
    samples = await asyncio.to_thread(
        lambda: store.recent_summaries(
            limit,
            kind=kind,
            since=since,
            until=until,
            after=(after[0], after[2]) if after else None,
        )
    )
    next_cursor = None
    if len(samples) == limit:  # there may be more
        next_cursor = f"{samples[-1]['ts']}|{samples[-1]['job_id']}"
    return {"samples": samples, "next_cursor": next_cursor}


@router.get("/metrics/chains", response_model=ChainStats)
async def chains_metrics(
    request: Request, uuid: VmUuidFilter = None, repository: str | None = None
) -> dict[str, Any]:
    """Compute-once chain stats (sizes, restore points, logical/stored bytes +
    compression) — a DB read, never a walk. All VMs in one payload (serves
    gateway snapshot ingest); `uuid`/`repository` narrow the result.
    `truncated=true` means the row cap dropped the oldest chains."""
    store = _store(request)
    chains, truncated = await asyncio.to_thread(
        lambda: store.chain_stats(uuid=uuid, repository=repository)
    )
    return {"chains": chains, "truncated": truncated}


# exclude_unset: `core_percents` is present only with ?cores=true.
@router.get(
    "/metrics/host", response_model=HostSamples, response_model_exclude_unset=True
)
async def host_metrics(
    request: Request,
    since: Since = None,
    until: Until = None,
    cores: bool = False,
) -> dict[str, Any]:
    """Backup-server load scalars over time (CPU/mem/swap/load/procs/service).

    `?cores=true` adds the per-core CPU list to each sample (larger payload).
    """
    return await _samples(request, "host_series", since=since, until=until, cores=cores)


@router.get("/metrics/host/disks", response_model=HostDiskSamples)
async def host_disk_metrics(
    request: Request,
    device: str | None = None,
    since: Since = None,
    until: Until = None,
) -> dict[str, Any]:
    """Per-block-device cumulative I/O counters over time."""
    return await _samples(request, "host_disk_series", device, since=since, until=until)


@router.get("/metrics/host/fs", response_model=HostFsSamples)
async def host_fs_metrics(
    request: Request,
    mount: str | None = None,
    since: Since = None,
    until: Until = None,
) -> dict[str, Any]:
    """Per-mount filesystem usage + inodes over time."""
    return await _samples(request, "host_fs_series", mount, since=since, until=until)


@router.get("/metrics/host/nets", response_model=HostNetSamples)
async def host_net_metrics(
    request: Request,
    iface: str | None = None,
    since: Since = None,
    until: Until = None,
) -> dict[str, Any]:
    """Per-interface cumulative traffic/error counters over time."""
    return await _samples(request, "host_net_series", iface, since=since, until=until)


@router.get("/metrics/jobs", response_model=JobMetrics)
async def job_metrics(request: Request, job_id: str) -> dict[str, Any]:
    """A job's fine resource series (within 6 mo) plus its coarse summary.

    `block_io`/`fstype` tell the client which disk streams are meaningful:
    physical `read_bytes`/`write_bytes` on a local repo, else the syscall
    approximation. Network is `sock_rx`/`sock_tx`. An unknown job (or one
    without metrics) returns empty samples and a null summary.
    """
    store = _store(request)
    samples, summary = await asyncio.gather(
        asyncio.to_thread(store.resource_series, job_id),
        asyncio.to_thread(store.get_summary, job_id),
    )
    return {
        "job_id": job_id,
        "samples": samples,
        "summary": summary,
        "block_io": bool(summary["block_io"]) if summary else None,
        "fstype": summary["fstype"] if summary else None,
    }


@router.get(
    "/metrics/prometheus",
    response_class=PlainTextResponse,
    response_model=None,
    responses={
        200: {
            "description": "Prometheus/OpenMetrics text exposition.",
            "content": {"text/plain": {"schema": {"type": "string"}}},
        }
    },
)
async def prometheus_metrics(request: Request) -> Response:
    """Current state in Prometheus/OpenMetrics text exposition."""
    store = _store(request)
    jobs = request.app.state.jobs
    scheduler = request.app.state.scheduler
    repos = request.app.state.config.repositories.repositories
    active_mounts = sum(
        1
        for m in request.app.state.mounts.list()
        if m.get("status") in ("mapping", "ready")
    )

    def render() -> str:
        repo_devices = [(r.name, storage.backing_device(r.dir).device) for r in repos]
        return render_prometheus(
            store,
            jobs,
            bool(scheduler and scheduler.running),
            repo_devices,
            active_mounts,
        )

    text = await asyncio.to_thread(render)
    return Response(text, media_type=PROM_CONTENT_TYPE)


@router.get("/metrics/repositories/series", response_model=RepoSeriesList)
async def repositories_series(
    request: Request,
    repository: str | None = None,
    since: Since = None,
    until: Until = None,
) -> dict[str, Any]:
    """Repositories' usage-over-time + latest + forecast in one payload.

    All repositories by default (one call per server for the gateway's
    cross-server view); `?repository=` narrows to one. Unknown names filter to
    an empty list."""
    store = _store(request)
    repositories = await asyncio.to_thread(
        lambda: store.all_repository_series(since=since, until=until)
    )
    if repository is not None:
        repositories = [r for r in repositories if r["repository"] == repository]
    return {"repositories": repositories}


@router.get("/metrics/repositories/forecast", response_model=RepoForecastList)
async def repositories_forecast(
    request: Request, repository: str | None = None
) -> dict[str, Any]:
    """Growth/day + days-until-full per repository from its recent usage trend.

    All repositories by default; `?repository=` narrows to one (unknown names
    filter to an empty list). Rows with too little data carry nulls."""
    store = _store(request)
    names = [r.name for r in request.app.state.config.repositories.repositories]
    if repository is not None:
        names = [n for n in names if n == repository]
    forecasts = [
        await asyncio.to_thread(lambda n=name: store.repository_forecast(n))
        or {"repository": name, "days_until_full": None, "growth_bytes_per_day": None}
        for name in names
    ]
    return {"forecasts": forecasts}


@router.get("/metrics/repositories/io", response_model=RepoIo)
async def repositories_io(
    request: Request,
    repository: str,
    since: Since = None,
    until: Until = None,
) -> dict[str, Any]:
    """Block-device I/O counters for the disk backing a repository.

    Resolves the repository's `dir` to its /sys/block device and returns that
    device's cumulative counters (same shape as /metrics/host/disks; the client
    derives rates). The device is host-wide, so samples include any non-
    repository traffic on a shared disk. Network-backed repositories (NFS/…),
    unresolvable mounts, and unknown names return no device and an empty series.
    """
    store = _store(request)
    repos = request.app.state.config.repositories.repositories
    repo = next((r for r in repos if r.name == repository), None)
    if repo is None:
        return {
            "repository": repository,
            "device": None,
            "source": None,
            "fstype": None,
            "block_io": None,
            "slaves": [],
            "samples": [],
        }
    info = await asyncio.to_thread(storage.backing_device, repo.dir)
    samples: list[dict[str, Any]] = []
    if info.device is not None:
        samples = await asyncio.to_thread(
            lambda: store.host_disk_series(info.device, since=since, until=until)
        )
    return {
        "repository": repository,
        "device": info.device,
        "source": info.source,
        "fstype": info.fstype,
        "block_io": info.block_io,
        "slaves": list(info.slaves),
        "samples": samples,
    }


@router.get("/metrics/stream", response_class=EventSourceResponse)
async def metrics_stream(request: Request) -> Any:
    """SSE push of freshly recorded samples, so charts subscribe instead of polling.

    Events: `host` (scalar row per sample tick), `host_detail` (per-device
    disk/net/fs rows, spaced), `resource` (a running job's per-process counters),
    `repository` (changed usage rows after a walk), `summary` (a finished job).
    """
    _store(request)  # metrics off -> 503, consistent with the other routes
    async with contextlib.aclosing(request.app.state.metrics_bus.subscribe()) as events:
        async for event in events:
            yield event


@router.get("/metrics/success", response_model=SuccessMetrics)
async def success_metrics(request: Request, window: int = 20) -> dict[str, Any]:
    """Success-rate aggregates: per-VM recent ratio, kind/status counts, and
    recent queue wait. Served from history.db aggregates (no history pull)."""
    _store(request)  # metrics off → 503, consistent with the other routes
    jobs = request.app.state.jobs
    window = max(1, min(window, 100))
    rates, counts, wait = await asyncio.gather(
        asyncio.to_thread(lambda: jobs.success_rates(window=window)),
        asyncio.to_thread(jobs.job_counts),
        asyncio.to_thread(jobs.queue_waits),
    )
    return {"window": window, "rates": rates, "counts": counts, "queue_wait": wait}


@router.get("/metrics/success/series", response_model=SuccessSeries)
async def success_series(
    request: Request,
    since: Since = None,
    bucket: int = 86400,
) -> dict[str, Any]:
    """Backup success counts bucketed over time (dashboard success-rate trend).

    `bucket` is the window width in seconds (clamped 3600–604800)."""
    _store(request)  # metrics off → 503, consistent with the other routes
    bucket = max(3600, min(bucket, 604800))
    jobs = request.app.state.jobs
    samples = await asyncio.to_thread(
        lambda: jobs.success_series(since=since, bucket=bucket)
    )
    return {"bucket": bucket, "samples": samples}


@router.get("/metrics/throughput", response_model=ThroughputSamples)
async def throughput_window(
    request: Request, since: Since = None, until: Until = None
) -> dict[str, Any]:
    """Resource samples across all jobs in a time window (dashboard + per-job
    CPU/memory aggregation)."""
    store = _store(request)
    samples = await asyncio.to_thread(
        lambda: store.resource_window(since=since, until=until)
    )
    return {"samples": samples}


@router.get("/metrics/vms", response_model=VmMetricsList)
async def vms_metrics(request: Request, uuid: VmUuidFilter = None) -> dict[str, Any]:
    """VM read-model headers: state (last backup/verify) + chain rollup +
    success rate per uuid, no filesystem walk. All VMs in one payload (three
    aggregate queries — serves gateway snapshot ingest); `uuid` narrows to one
    (VM page header). A protected VM is named as configured, as its jobs are:
    a CloudStack VM's name is not its domain's."""
    store = _store(request)
    jobs = request.app.state.jobs
    clusters = effective(request.app.state).clusters
    names = {vm.uuid: vm.name for c in clusters for vm in c.vms if vm.name}
    states, rollup, rates = await asyncio.gather(
        asyncio.to_thread(lambda: store.vm_state(uuid=uuid)),
        asyncio.to_thread(lambda: store.chain_rollup(uuid=uuid)),
        asyncio.to_thread(lambda: jobs.success_rates(uuid=uuid)),
    )
    state_by = {
        s["uuid"]: {**s, "name": names.get(s["uuid"], s["name"])} for s in states
    }
    success_by = {r["uuid"]: r for r in rates}
    chains_by: dict[str, list[dict[str, Any]]] = {}
    for r in rollup:
        chains_by.setdefault(r["uuid"], []).append(r)
    return {
        "vms": [
            {
                "uuid": u,
                "state": state_by.get(u),
                "chains": chains_by.get(u, []),
                "success": success_by.get(u),
            }
            for u in sorted(state_by | chains_by | success_by)
        ]
    }


@router.get("/metrics/repositories/vms", response_model=VmRepoSamples)
async def repositories_vm_series(
    request: Request,
    uuid: VmUuidFilter = None,
    repository: str | None = None,
    since: Since = None,
    until: Until = None,
) -> dict[str, Any]:
    """Per-VM usage-over-time rows within repositories (tagged uuid +
    repository). `?uuid=` serves the VM page, `?repository=` the repository
    page; unfiltered is every VM in every repository."""
    store = _store(request)
    samples = await asyncio.to_thread(
        lambda: store.vm_repository_series(
            uuid, repository=repository, since=since, until=until
        )
    )
    return {"samples": samples}
