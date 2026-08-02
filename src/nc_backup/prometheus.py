"""Prometheus/OpenMetrics text exposition for the backup service.

Pure rendering: takes the metrics store, job manager and a few scalars and
produces the exposition text. No HTTP concerns — the `/metrics/prometheus`
route in `routers.metrics` is the thin surface over `render_prometheus`.
"""

from __future__ import annotations

import datetime
from typing import Any

PROM_CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"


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


class Exposition:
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


def render_prometheus(
    store: Any,
    jobs: Any,
    scheduler_up: bool,
    repo_devices: list[tuple[str, str | None]] | None = None,
    active_mounts: int = 0,
) -> str:
    exp = Exposition()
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

    render_host(exp, store)
    return exp.render()


def render_host(exp: "Exposition", store: Any) -> None:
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
