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
import datetime
from http import HTTPStatus
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import PlainTextResponse
from fastapi.sse import EventSourceResponse
from pydantic import BaseModel, ConfigDict

from .. import storage
from ..rbac import Permission
from ..security import require_perm
from .common import VmUuidFilter

router = APIRouter(
    prefix="/api/v1",
    tags=["metrics"],
    dependencies=[Depends(require_perm(Permission.METRICS_READ))],
)

_SUMMARY_KINDS = frozenset({"backup", "verify", "restore", "mount"})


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


# ---- Prometheus / OpenMetrics exposition -------------------------------------

_PROM_CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"


def _esc(value: Any) -> str:
    return str(value).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _ts_seconds(iso: str | None) -> float | None:
    if not iso:
        return None
    try:
        return datetime.datetime.fromisoformat(iso).timestamp()
    except (TypeError, ValueError):
        return None


def _chain_ts_seconds(chain: str | None) -> float | None:
    """Chain-folder name (the full's start, %Y%m%d_%H%M%S) → epoch seconds."""
    if not chain:
        return None
    try:
        return (
            datetime.datetime.strptime(chain, "%Y%m%d_%H%M%S")
            .replace(tzinfo=datetime.UTC)
            .timestamp()
        )
    except ValueError:
        return None


class _Exposition:
    """Minimal Prometheus text-format writer (bounded label sets only)."""

    def __init__(self) -> None:
        self._lines: list[str] = []

    def metric(
        self,
        name: str,
        mtype: str,
        help_text: str,
        samples: list[tuple[dict[str, Any], Any]],
    ) -> None:
        rendered: list[str] = []
        for labels, value in samples:
            if value is None:
                continue
            lbl = ",".join(
                f'{k}="{_esc(v)}"' for k, v in labels.items() if v is not None
            )
            rendered.append(f"{name}{{{lbl}}} {value}" if lbl else f"{name} {value}")
        if not rendered:
            return
        self._lines.append(f"# HELP {name} {help_text}")
        self._lines.append(f"# TYPE {name} {mtype}")
        self._lines.extend(rendered)

    def render(self) -> str:
        return "\n".join(self._lines) + "\n"


def _render_prometheus(
    store: Any,
    jobs: Any,
    scheduler_up: bool,
    repo_devices: list[tuple[str, str | None]] | None = None,
    active_mounts: int = 0,
) -> str:
    exp = _Exposition()
    exp.metric("nc_backup_up", "gauge", "The backup API is serving.", [({}, 1)])
    exp.metric(
        "nc_backup_scheduler_up",
        "gauge",
        "The backup scheduler is running.",
        [({}, 1 if scheduler_up else 0)],
    )

    live = jobs.live_counts()
    exp.metric(
        "nc_backup_jobs_running",
        "gauge",
        "Jobs currently running.",
        [({}, live.get("running", 0))],
    )
    exp.metric(
        "nc_backup_jobs_queued",
        "gauge",
        "Jobs currently queued.",
        [({}, live.get("queued", 0))],
    )
    exp.metric(
        "nc_backup_jobs_total",
        "counter",
        "Recorded jobs by kind and status.",
        [
            ({"kind": r["kind"], "status": r["status"]}, r["count"])
            for r in jobs.job_counts()
        ],
    )
    wait = jobs.queue_waits()
    if wait is not None:
        exp.metric(
            "nc_backup_job_queue_wait_seconds",
            "gauge",
            "Backup queue wait (created to started) over recent runs.",
            [
                ({"stat": "avg"}, round(wait["avg_seconds"], 3)),
                ({"stat": "max"}, round(wait["max_seconds"], 3)),
            ],
        )
    exp.metric(
        "nc_backup_vm_backup_success_ratio",
        "gauge",
        "Per-VM success ratio over the VM's recent backups.",
        [
            ({"uuid": r["uuid"]}, round(r["success_ratio"], 4))
            for r in jobs.success_rates()
            if r["success_ratio"] is not None
        ],
    )

    # Per-VM last backup / verify (vm_state read-model).
    states = store.vm_state()
    exp.metric(
        "nc_backup_vm_last_backup_timestamp_seconds",
        "gauge",
        "When the VM's last backup ended (age = time() - this).",
        [
            (
                {"uuid": r["uuid"], "cluster": r.get("cluster")},
                _ts_seconds(r.get("last_backup_at")),
            )
            for r in states
        ],
    )
    exp.metric(
        "nc_backup_vm_last_backup_success",
        "gauge",
        "1 when the VM's last backup succeeded (skipped counts as success).",
        [
            (
                {"uuid": r["uuid"]},
                1 if r.get("last_backup_status") in ("succeeded", "skipped") else 0,
            )
            for r in states
            if r.get("last_backup_status") is not None
        ],
    )
    exp.metric(
        "nc_backup_vm_last_verify_timestamp_seconds",
        "gauge",
        "When the VM's last verify (standalone or post-backup) ended.",
        [({"uuid": r["uuid"]}, _ts_seconds(r.get("last_verify_at"))) for r in states],
    )
    exp.metric(
        "nc_backup_vm_last_verify_success",
        "gauge",
        "1 when the VM's last verify passed.",
        [
            (
                {"uuid": r["uuid"]},
                1 if r.get("last_verify_status") == "succeeded" else 0,
            )
            for r in states
            if r.get("last_verify_status") is not None
        ],
    )
    exp.metric(
        "nc_backup_vm_last_restore_timestamp_seconds",
        "gauge",
        "When the VM's last restore ended.",
        [
            (
                {"uuid": r["uuid"], "cluster": r.get("cluster")},
                _ts_seconds(r.get("last_restore_at")),
            )
            for r in states
        ],
    )
    exp.metric(
        "nc_backup_vm_last_restore_success",
        "gauge",
        "1 when the VM's last restore succeeded.",
        [
            (
                {"uuid": r["uuid"]},
                1 if r.get("last_restore_status") == "succeeded" else 0,
            )
            for r in states
            if r.get("last_restore_status") is not None
        ],
    )
    exp.metric(
        "nc_backup_vm_last_mount_timestamp_seconds",
        "gauge",
        "When the VM's last file-restore mount last changed state (open/close).",
        [({"uuid": r["uuid"]}, _ts_seconds(r.get("last_mount_at"))) for r in states],
    )
    exp.metric(
        "nc_backup_vm_last_mount_success",
        "gauge",
        "1 when the VM's last mount reached ready or closed cleanly.",
        [
            (
                {"uuid": r["uuid"]},
                1 if r.get("last_mount_status") in ("ready", "closed") else 0,
            )
            for r in states
            if r.get("last_mount_status") is not None
        ],
    )

    # Repositories: newest totals + growth forecast.
    repos = store.latest_repository()
    exp.metric(
        "nc_backup_repository_used_bytes",
        "gauge",
        "Backup volume used bytes.",
        [({"repository": r["repository"]}, r["used_bytes"]) for r in repos],
    )
    exp.metric(
        "nc_backup_repository_total_bytes",
        "gauge",
        "Backup volume total bytes.",
        [({"repository": r["repository"]}, r["total_bytes"]) for r in repos],
    )
    exp.metric(
        "nc_backup_repository_free_bytes",
        "gauge",
        "Backup volume free bytes.",
        [({"repository": r["repository"]}, r["free_bytes"]) for r in repos],
    )
    if repo_devices:
        exp.metric(
            "nc_backup_repository_block_backed",
            "gauge",
            "1 when the repository is on a resolvable local block device "
            "(label carries the /sys/block device name for scraper joins).",
            [
                ({"repository": name, "device": device or ""}, 1 if device else 0)
                for name, device in repo_devices
            ],
        )
    growth: list[tuple[dict[str, Any], Any]] = []
    days_left: list[tuple[dict[str, Any], Any]] = []
    for r in repos:
        forecast = store.repository_forecast(r["repository"])
        if forecast is None:
            continue
        growth.append(
            (
                {"repository": r["repository"]},
                round(forecast["growth_bytes_per_day"], 1),
            )
        )
        if forecast["days_until_full"] is not None:
            days_left.append(
                ({"repository": r["repository"]}, round(forecast["days_until_full"], 2))
            )
    exp.metric(
        "nc_backup_repository_growth_bytes_per_day",
        "gauge",
        "Linear usage growth over the recent window.",
        growth,
    )
    exp.metric(
        "nc_backup_repository_days_until_full",
        "gauge",
        "Days until the volume fills at the current growth rate.",
        days_left,
    )

    # Per-VM storage/backup facts (compute-once chain stats + latest breakdown).
    breakdown = store.latest_breakdown()
    vm_used = [
        (
            {
                "uuid": vm["uuid"],
                "repository": repo["name"],
                "cluster": vm.get("cluster"),
            },
            vm.get("used_bytes"),
        )
        for repo in breakdown.get("repositories", [])
        for vm in repo.get("vms", [])
    ]
    exp.metric(
        "nc_backup_vm_used_bytes",
        "gauge",
        "Bytes a VM's backups occupy in a repository.",
        vm_used,
    )
    rollup = store.chain_rollup()
    for name, mtype, help_text, key in (
        ("nc_backup_vm_chains", "gauge", "Backup chains on disk.", "chains"),
        (
            "nc_backup_vm_restore_points",
            "gauge",
            "Restore points (data files) on disk.",
            "points",
        ),
        (
            "nc_backup_vm_logical_bytes",
            "gauge",
            "Logical (uncompressed) bytes across the VM's chains.",
            "logical_bytes",
        ),
        (
            "nc_backup_vm_stored_bytes",
            "gauge",
            "Stored (on-disk) data bytes across the VM's chains.",
            "stored_bytes",
        ),
        (
            "nc_backup_vm_compression_ratio",
            "gauge",
            "Logical over stored bytes across the VM's chains.",
            "compression_ratio",
        ),
    ):
        exp.metric(
            name,
            mtype,
            help_text,
            [
                (
                    {"uuid": r["uuid"], "repository": r["repository"]},
                    round(r[key], 4)
                    if key == "compression_ratio" and r[key]
                    else r[key],
                )
                for r in rollup
            ],
        )
    exp.metric(
        "nc_backup_vm_oldest_restore_point_timestamp_seconds",
        "gauge",
        "Start of the VM's oldest chain still on disk.",
        [
            (
                {"uuid": r["uuid"], "repository": r["repository"]},
                _chain_ts_seconds(r.get("oldest_chain")),
            )
            for r in rollup
        ],
    )

    # Latest per-VM backup performance (coarse summaries).
    latest = store.latest_summary_per_vm()
    for name, help_text, key, digits in (
        (
            "nc_backup_backup_duration_seconds",
            "Last backup's duration.",
            "duration_seconds",
            3,
        ),
        (
            "nc_backup_backup_avg_disk_write_bytes_per_second",
            "Last backup's average repository write rate.",
            "avg_disk_write_bps",
            1,
        ),
        (
            "nc_backup_backup_peak_disk_write_bytes_per_second",
            "Last backup's peak repository write rate.",
            "peak_disk_write_bps",
            1,
        ),
        (
            "nc_backup_backup_avg_net_bytes_per_second",
            "Last backup's average NBD transfer rate.",
            "avg_net_bps",
            1,
        ),
        (
            "nc_backup_backup_compression_ratio",
            "Last backup's own logical/stored ratio.",
            "compression_ratio",
            4,
        ),
    ):
        exp.metric(
            name,
            "gauge",
            help_text,
            [
                (
                    {"uuid": r["uuid"], "level": r.get("level")},
                    round(r[key], digits) if r.get(key) is not None else None,
                )
                for r in latest
            ],
        )

    # Latest per-VM restore performance (coarse summaries).
    latest_restore = store.latest_summary_per_vm(kind="restore")
    for name, help_text, key, digits in (
        (
            "nc_backup_restore_duration_seconds",
            "Last restore's duration.",
            "duration_seconds",
            3,
        ),
        (
            "nc_backup_restore_avg_disk_write_bytes_per_second",
            "Last restore's average disk write rate.",
            "avg_disk_write_bps",
            1,
        ),
        (
            "nc_backup_restore_peak_disk_write_bytes_per_second",
            "Last restore's peak disk write rate.",
            "peak_disk_write_bps",
            1,
        ),
        (
            "nc_backup_restore_avg_net_bytes_per_second",
            "Last restore's average NBD transfer rate.",
            "avg_net_bps",
            1,
        ),
    ):
        exp.metric(
            name,
            "gauge",
            help_text,
            [
                (
                    {"uuid": r["uuid"], "level": r.get("level")},
                    round(r[key], digits) if r.get(key) is not None else None,
                )
                for r in latest_restore
            ],
        )

    # File-restore mounts ("mapping" jobs): live count + last open duration.
    exp.metric(
        "nc_backup_mounts_active",
        "gauge",
        "File-restore mounts currently mapping or ready.",
        [({}, active_mounts)],
    )
    exp.metric(
        "nc_backup_mount_open_duration_seconds",
        "gauge",
        "Last file-restore mount's map+mount duration.",
        [
            (
                {"uuid": r["uuid"]},
                round(r["duration_seconds"], 3)
                if r.get("duration_seconds") is not None
                else None,
            )
            for r in store.latest_summary_per_vm(kind="mount")
        ],
    )

    _render_host(exp, store)
    return exp.render()


def _render_host(exp: "_Exposition", store: Any) -> None:
    """Host scalars + per-device detail (newest points/counters)."""
    host = store.latest_host()
    if host is not None:
        for name, help_text, key in (
            ("nc_backup_host_cpu_percent", "Host CPU busy percent.", "cpu_percent"),
            (
                "nc_backup_host_iowait_percent",
                "Host CPU iowait percent.",
                "iowait_percent",
            ),
            ("nc_backup_host_load1", "1-minute load average.", "load1"),
            ("nc_backup_host_load5", "5-minute load average.", "load5"),
            ("nc_backup_host_load15", "15-minute load average.", "load15"),
            ("nc_backup_host_mem_used_bytes", "Host memory used.", "mem_used_bytes"),
            ("nc_backup_host_mem_total_bytes", "Host memory total.", "mem_total_bytes"),
            (
                "nc_backup_host_mem_cached_bytes",
                "Host page cache + buffers.",
                "mem_cached_bytes",
            ),
            ("nc_backup_host_swap_used_bytes", "Host swap used.", "swap_used_bytes"),
            ("nc_backup_host_swap_total_bytes", "Host swap total.", "swap_total_bytes"),
            ("nc_backup_host_procs_running", "Runnable processes.", "procs_running"),
            ("nc_backup_host_procs_blocked", "I/O-blocked processes.", "procs_blocked"),
            (
                "nc_backup_host_context_switches_per_second",
                "Context switches per second.",
                "ctxt_per_second",
            ),
            (
                "nc_backup_service_cpu_percent",
                "The backup service's own CPU percent (of one core).",
                "service_cpu_percent",
            ),
            (
                "nc_backup_service_rss_bytes",
                "The backup service's resident memory.",
                "service_rss_bytes",
            ),
            (
                "nc_backup_service_open_fds",
                "The backup service's open file descriptors.",
                "service_fds",
            ),
        ):
            value = host.get(key)
            if isinstance(value, float):
                value = round(value, 2)
            exp.metric(name, "gauge", help_text, [({}, value)])
        cores = host.get("core_percents") or []
        exp.metric(
            "nc_backup_host_core_percent",
            "gauge",
            "Per-core CPU busy percent.",
            [({"core": str(i)}, pct) for i, pct in enumerate(cores)],
        )
    detail = store.latest_host_detail()
    for name, mtype, help_text, rows, label_key, key in (
        (
            "nc_backup_host_disk_read_bytes_total",
            "counter",
            "Cumulative bytes read per block device.",
            detail["disks"],
            "device",
            "read_bytes",
        ),
        (
            "nc_backup_host_disk_written_bytes_total",
            "counter",
            "Cumulative bytes written per block device.",
            detail["disks"],
            "device",
            "write_bytes",
        ),
        (
            "nc_backup_host_disk_reads_total",
            "counter",
            "Cumulative completed reads per block device.",
            detail["disks"],
            "device",
            "reads",
        ),
        (
            "nc_backup_host_disk_writes_total",
            "counter",
            "Cumulative completed writes per block device.",
            detail["disks"],
            "device",
            "writes",
        ),
        (
            "nc_backup_host_disk_io_time_ms_total",
            "counter",
            "Cumulative milliseconds doing I/O per block device.",
            detail["disks"],
            "device",
            "io_time_ms",
        ),
        (
            "nc_backup_host_disk_in_flight",
            "gauge",
            "I/Os currently in flight per block device.",
            detail["disks"],
            "device",
            "in_flight",
        ),
        (
            "nc_backup_host_net_receive_bytes_total",
            "counter",
            "Cumulative bytes received per interface.",
            detail["nets"],
            "iface",
            "rx_bytes",
        ),
        (
            "nc_backup_host_net_transmit_bytes_total",
            "counter",
            "Cumulative bytes transmitted per interface.",
            detail["nets"],
            "iface",
            "tx_bytes",
        ),
        (
            "nc_backup_host_net_receive_errors_total",
            "counter",
            "Cumulative receive errors per interface.",
            detail["nets"],
            "iface",
            "rx_errs",
        ),
        (
            "nc_backup_host_net_transmit_errors_total",
            "counter",
            "Cumulative transmit errors per interface.",
            detail["nets"],
            "iface",
            "tx_errs",
        ),
        (
            "nc_backup_host_net_receive_drops_total",
            "counter",
            "Cumulative receive drops per interface.",
            detail["nets"],
            "iface",
            "rx_drop",
        ),
        (
            "nc_backup_host_fs_total_bytes",
            "gauge",
            "Filesystem size per sampled mount.",
            detail["fs"],
            "mount",
            "total_bytes",
        ),
        (
            "nc_backup_host_fs_used_bytes",
            "gauge",
            "Filesystem used bytes per sampled mount.",
            detail["fs"],
            "mount",
            "used_bytes",
        ),
        (
            "nc_backup_host_fs_free_bytes",
            "gauge",
            "Filesystem free bytes per sampled mount.",
            detail["fs"],
            "mount",
            "free_bytes",
        ),
        (
            "nc_backup_host_fs_inodes_free",
            "gauge",
            "Free inodes per sampled mount.",
            detail["fs"],
            "mount",
            "inodes_free",
        ),
    ):
        exp.metric(
            name,
            mtype,
            help_text,
            [({label_key: row[label_key]}, row.get(key)) for row in rows],
        )


def _check_kind(kind: str | None) -> None:
    if kind is not None and kind not in _SUMMARY_KINDS:
        raise HTTPException(
            HTTPStatus.UNPROCESSABLE_ENTITY,
            f"kind must be one of {sorted(_SUMMARY_KINDS)}",
        )


@router.get("/metrics/backups", response_model=BackupSamples)
async def backup_metrics(
    request: Request,
    uuid: VmUuidFilter = None,
    kind: str | None = None,
    since: str | None = None,
    until: str | None = None,
    limit: int = Query(20, ge=1, le=500, description="Max rows (newest first)."),
) -> dict[str, Any]:
    """Backup-performance summaries. Without `uuid`: the newest `limit` across
    all VMs (backup-performance table; `until` unused). With `?uuid=`: that
    VM's full series over time (backup-speed trend; `limit` unused)."""
    store = _store(request)
    _check_kind(kind)
    if uuid:
        samples = await asyncio.to_thread(
            lambda: store.summary_series(uuid, since=since, until=until, kind=kind)
        )
    else:
        samples = await asyncio.to_thread(
            lambda: store.recent_summaries(limit, kind=kind, since=since)
        )
    return {"samples": samples}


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
    since: str | None = None,
    until: str | None = None,
    cores: bool = False,
) -> dict[str, Any]:
    """Backup-server load scalars over time (CPU/mem/swap/load/procs/service).

    `?cores=true` adds the per-core CPU list to each sample (larger payload).
    """
    store = _store(request)
    samples = await asyncio.to_thread(
        lambda: store.host_series(since=since, until=until, cores=cores)
    )
    return {"samples": samples}


@router.get("/metrics/host/disks", response_model=HostDiskSamples)
async def host_disk_metrics(
    request: Request,
    device: str | None = None,
    since: str | None = None,
    until: str | None = None,
) -> dict[str, Any]:
    """Per-block-device cumulative I/O counters over time."""
    store = _store(request)
    samples = await asyncio.to_thread(
        lambda: store.host_disk_series(device, since=since, until=until)
    )
    return {"samples": samples}


@router.get("/metrics/host/fs", response_model=HostFsSamples)
async def host_fs_metrics(
    request: Request,
    mount: str | None = None,
    since: str | None = None,
    until: str | None = None,
) -> dict[str, Any]:
    """Per-mount filesystem usage + inodes over time."""
    store = _store(request)
    samples = await asyncio.to_thread(
        lambda: store.host_fs_series(mount, since=since, until=until)
    )
    return {"samples": samples}


@router.get("/metrics/host/nets", response_model=HostNetSamples)
async def host_net_metrics(
    request: Request,
    iface: str | None = None,
    since: str | None = None,
    until: str | None = None,
) -> dict[str, Any]:
    """Per-interface cumulative traffic/error counters over time."""
    store = _store(request)
    samples = await asyncio.to_thread(
        lambda: store.host_net_series(iface, since=since, until=until)
    )
    return {"samples": samples}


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
        return _render_prometheus(
            store,
            jobs,
            bool(scheduler and scheduler.running),
            repo_devices,
            active_mounts,
        )

    text = await asyncio.to_thread(render)
    return Response(text, media_type=_PROM_CONTENT_TYPE)


@router.get("/metrics/repositories/series", response_model=RepoSeriesList)
async def repositories_series(
    request: Request,
    repository: str | None = None,
    since: str | None = None,
    until: str | None = None,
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
    since: str | None = None,
    until: str | None = None,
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
    """SSE push of freshly recorded samples, as they land in the store.

    Events: `host` (scalar host row every sample tick), `host_detail`
    (per-device disk/net/fs rows, spaced), `resource` (a running job's
    per-process counters), `repository` (changed usage rows after a walk),
    `summary` (a finished job's coarse aggregate). Charts subscribe here
    instead of polling.
    """
    _store(request)  # 503 when metrics are disabled
    async for event in request.app.state.metrics_bus.subscribe():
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
    since: str | None = None,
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
    request: Request, since: str | None = None, until: str | None = None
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
    (VM page header)."""
    store = _store(request)
    jobs = request.app.state.jobs
    states, rollup, rates = await asyncio.gather(
        asyncio.to_thread(lambda: store.vm_state(uuid=uuid)),
        asyncio.to_thread(lambda: store.chain_rollup(uuid=uuid)),
        asyncio.to_thread(lambda: jobs.success_rates(uuid=uuid)),
    )
    state_by = {s["uuid"]: s for s in states}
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
    since: str | None = None,
    until: str | None = None,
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
