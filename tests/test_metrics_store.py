"""MetricsStore: schema/migrations, vm_state read-model, series, pruning."""

import datetime

from nc_backup.metrics.store import MetricsStore
from nc_backup.store import db_live_bytes


def _iso(**delta):
    return (
        datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC) + datetime.timedelta(**delta)
    ).isoformat()


def test_migration_is_idempotent(tmp_path):
    path = tmp_path / "m.db"
    MetricsStore(path)
    reopened = MetricsStore(path)  # re-open must not re-run migration 1
    assert reopened.vm_state() == []


def test_vm_state_disjoint_writers_do_not_clobber(tmp_path):
    store = MetricsStore(tmp_path / "m.db")
    store.upsert_discovery(
        [
            {
                "uuid": "u1",
                "cluster": "c1",
                "name": "vm1",
                "hypervisor": "hv1",
                "state": "running",
                "discovered_at": _iso(),
            }
        ]
    )
    store.upsert_last_backup(
        {
            "uuid": "u1",
            "cluster": "c1",
            "name": "vm1",
            "last_backup_at": _iso(hours=1),
            "last_backup_status": "succeeded",
            "last_backup_level": "full",
            "last_backup_job_id": "j1",
        }
    )
    row = store.get_vm("u1")
    # Last-backup write kept the discovery columns intact.
    assert row["hypervisor"] == "hv1" and row["state"] == "running"
    assert (
        row["last_backup_status"] == "succeeded" and row["last_backup_job_id"] == "j1"
    )

    # A later discovery refresh (e.g. VM moved / shut off) keeps last-backup.
    store.upsert_discovery(
        [
            {
                "uuid": "u1",
                "cluster": "c1",
                "name": "vm1",
                "hypervisor": None,
                "state": "absent",
                "discovered_at": _iso(hours=2),
            }
        ]
    )
    row = store.get_vm("u1")
    assert row["state"] == "absent" and row["hypervisor"] is None
    assert row["last_backup_status"] == "succeeded"


def test_last_backup_ok_anchor_survives_later_failures(tmp_path):
    """The last-*good*-backup anchor is what schedule-aware staleness counts
    from, so a later failed backup must not move or clear it."""
    store = MetricsStore(tmp_path / "m.db")
    good = _iso(hours=3)
    store.upsert_last_backup(
        {
            "uuid": "u1",
            "cluster": "c1",
            "name": "vm1",
            "last_backup_at": good,
            "last_backup_status": "succeeded",
            "last_backup_level": "full",
            "last_backup_job_id": "b1",
        }
    )
    store.upsert_last_backup_ok(
        {"uuid": "u1", "cluster": "c1", "name": "vm1", "last_backup_ok_at": good}
    )
    assert store.get_vm("u1")["last_backup_ok_at"] == good

    store.upsert_last_backup(
        {
            "uuid": "u1",
            "cluster": "c1",
            "name": "vm1",
            "last_backup_at": _iso(hours=1),
            "last_backup_status": "failed",
            "last_backup_level": "inc",
            "last_backup_job_id": "b2",
        }
    )
    row = store.get_vm("u1")
    assert row["last_backup_status"] == "failed" and row["last_backup_job_id"] == "b2"
    assert row["last_backup_ok_at"] == good  # anchor untouched


def test_last_restore_and_mount_writers_are_disjoint(tmp_path):
    store = MetricsStore(tmp_path / "m.db")
    store.upsert_last_backup(
        {
            "uuid": "u1",
            "cluster": "c1",
            "name": "vm1",
            "last_backup_at": _iso(hours=1),
            "last_backup_status": "succeeded",
            "last_backup_level": "full",
            "last_backup_job_id": "b1",
        }
    )
    store.upsert_last_restore(
        {
            "uuid": "u1",
            "last_restore_at": _iso(hours=2),
            "last_restore_status": "succeeded",
            "last_restore_level": "define",
            "last_restore_job_id": "r1",
        }
    )
    store.upsert_last_mount(
        {
            "uuid": "u1",
            "last_mount_at": _iso(hours=3),
            "last_mount_status": "ready",
            "last_mount_job_id": "m1",
        }
    )
    row = store.get_vm("u1")
    # Each writer owns disjoint columns; none clobbers another.
    assert row["last_backup_job_id"] == "b1"
    assert (
        row["last_restore_status"] == "succeeded" and row["last_restore_job_id"] == "r1"
    )
    assert row["last_restore_level"] == "define"
    assert row["last_mount_status"] == "ready" and row["last_mount_job_id"] == "m1"


def test_repository_and_summary_series_roundtrip(tmp_path):
    store = MetricsStore(tmp_path / "m.db")
    store.record_repository(
        [
            {
                "ts": _iso(),
                "repository": "r1",
                "uuid": "u1",
                "used_bytes": 100,
                "chains": 1,
                "points": 2,
                "name": "vm1",
                "cluster": "c1",
            },
            {
                "ts": _iso(),
                "repository": "r1",
                "uuid": None,
                "used_bytes": 100,
                "total_bytes": 1000,
                "free_bytes": 900,
            },
            {
                "ts": _iso(hours=1),
                "repository": "r1",
                "uuid": "u1",
                "used_bytes": 150,
                "chains": 1,
                "points": 3,
                "name": "vm1",
                "cluster": "c1",
            },
        ]
    )
    vm_series = store.vm_repository_series("u1")
    assert [s["used_bytes"] for s in vm_series] == [100, 150]
    repo_series = store.repository_series("r1")
    assert repo_series[0]["total_bytes"] == 1000
    latest = store.latest_repository()
    assert latest[0]["repository"] == "r1" and latest[0]["free_bytes"] == 900

    # Batched all-repos view: repo-total series + latest snapshot per repository.
    all_series = store.all_repository_series()
    assert len(all_series) == 1
    r = all_series[0]
    assert r["repository"] == "r1"
    assert r["latest"] == {
        "ts": r["latest"]["ts"],
        "used_bytes": 100,
        "total_bytes": 1000,
        "free_bytes": 900,
    }
    assert [s["used_bytes"] for s in r["samples"]] == [100]  # only the uuid IS NULL row
    assert "days_until_full" in r  # None here (single point), key always present

    store.record_summary(
        {
            "job_id": "j1",
            "uuid": "u1",
            "repository": "r1",
            "level": "full",
            "ts": _iso(),
            "duration_seconds": 10.0,
            "fstype": "ext4",
            "block_io": 1,
            "net_in_bytes": 500,
            "net_out_bytes": 10,
            "disk_read_bytes": 0,
            "disk_write_bytes": 480,
            "avg_disk_write_bps": 48.0,
            "peak_disk_write_bps": 60.0,
            "avg_net_bps": 51.0,
            "peak_net_bps": 70.0,
        }
    )
    assert store.get_summary("j1")["disk_write_bytes"] == 480
    assert store.summary_series("u1")[0]["block_io"] == 1

    store.record_summary(
        {
            "job_id": "j2",
            "uuid": "u2",
            "repository": "r1",
            "level": "inc",
            "ts": _iso(hours=2),
            "duration_seconds": 5.0,
            "fstype": "nfs4",
            "block_io": 0,
            "net_in_bytes": 10,
            "net_out_bytes": 5,
            "disk_read_bytes": 0,
            "disk_write_bytes": 8,
            "avg_disk_write_bps": 1.6,
            "peak_disk_write_bps": 2.0,
            "avg_net_bps": 3.0,
            "peak_net_bps": 4.0,
        }
    )
    recent = store.recent_summaries(limit=20)
    assert [r["job_id"] for r in recent] == ["j2", "j1"]  # newest first
    assert [r["job_id"] for r in store.recent_summaries(limit=1)] == ["j2"]


def test_host_series_returns_all_scalars(tmp_path):
    store = MetricsStore(tmp_path / "m.db")
    store.record_host(
        [
            {
                "ts": _iso(),
                "cpu_percent": 12.0,
                "mem_used_bytes": 100,
                "mem_total_bytes": 400,
                "mem_cached_bytes": 40,
                "swap_total_bytes": 2048,
                "swap_used_bytes": 512,
                "load1": 0.5,
                "load5": 0.4,
                "load15": 0.3,
                "iowait_percent": 1.1,
                "procs_running": 3,
                "procs_blocked": 1,
                "ctxt_per_second": 800.0,
                "service_cpu_percent": 2.0,
                "service_rss_bytes": 4096,
                "service_fds": 10,
                "core_percents": "[10.0, 20.0]",
            }
        ]
    )
    row = store.host_series()[0]
    assert row["swap_used_bytes"] == 512 and row["load15"] == 0.3
    assert row["ctxt_per_second"] == 800.0 and row["service_fds"] == 10
    assert "core_percents" not in row  # opt-in only

    cored = store.host_series(cores=True)[0]
    assert cored["core_percents"] == [10.0, 20.0]

    # Malformed core JSON degrades to None, not an exception.
    store.record_host(
        [
            {
                "ts": _iso(hours=1),
                "cpu_percent": 5.0,
                "mem_used_bytes": 1,
                "mem_total_bytes": 2,
                "core_percents": "not-json",
            }
        ]
    )
    assert store.host_series(cores=True)[-1]["core_percents"] is None


def test_summary_series_kind_filter(tmp_path):
    store = MetricsStore(tmp_path / "m.db")
    # NULL kind (legacy) + explicit backup + verify, all for u1.
    store.record_summary(
        {
            "job_id": "old",
            "uuid": "u1",
            "repository": "r1",
            "level": "full",
            "ts": _iso(),
            "duration_seconds": 1.0,
            "fstype": "ext4",
            "block_io": 1,
        }
    )  # kind omitted -> NULL
    store.record_summary(
        {
            "job_id": "b1",
            "uuid": "u1",
            "repository": "r1",
            "level": "inc",
            "kind": "backup",
            "ts": _iso(hours=1),
            "duration_seconds": 1.0,
            "fstype": "ext4",
            "block_io": 1,
        }
    )
    store.record_summary(
        {
            "job_id": "v1",
            "uuid": "u1",
            "repository": "r1",
            "level": "full",
            "kind": "verify",
            "ts": _iso(hours=2),
            "duration_seconds": 1.0,
            "fstype": "ext4",
            "block_io": 1,
        }
    )
    assert {r["job_id"] for r in store.summary_series("u1")} == {"old", "b1", "v1"}
    # NULL counts as backup.
    assert {r["job_id"] for r in store.summary_series("u1", kind="backup")} == {
        "old",
        "b1",
    }
    assert {r["job_id"] for r in store.summary_series("u1", kind="verify")} == {"v1"}
    assert {r["job_id"] for r in store.recent_summaries(kind="verify")} == {"v1"}
    assert {r["job_id"] for r in store.recent_summaries(kind="backup")} == {"old", "b1"}


def test_resource_series_and_window(tmp_path):
    store = MetricsStore(tmp_path / "m.db")
    store.append_resource(
        [
            {
                "ts": _iso(),
                "job_id": "j1",
                "uuid": "u1",
                "kind": "backup",
                "rchar": 10,
                "wchar": 5,
                "read_bytes": 0,
                "write_bytes": 4,
                "sock_rx": 9,
                "sock_tx": 1,
            },
            {
                "ts": _iso(seconds=5),
                "job_id": "j1",
                "uuid": "u1",
                "kind": "backup",
                "rchar": 20,
                "wchar": 10,
                "read_bytes": 0,
                "write_bytes": 8,
                "sock_rx": 18,
                "sock_tx": 2,
            },
        ]
    )
    assert len(store.resource_series("j1")) == 2
    assert len(store.resource_window(since=_iso(), until=_iso(hours=1))) == 2
    assert store.resource_window(since=_iso(days=1)) == []


def test_latest_breakdown_reconstructs_snapshot(tmp_path):
    store = MetricsStore(tmp_path / "m.db")
    store.record_repository(
        [
            {
                "ts": _iso(),
                "repository": "r1",
                "uuid": "u1",
                "used_bytes": 100,
                "chains": 1,
                "points": 1,
                "name": "vm1",
                "cluster": "c1",
                "newest": "n",
            },
            {
                "ts": _iso(hours=1),
                "repository": "r1",
                "uuid": "u1",
                "used_bytes": 200,
                "chains": 2,
                "points": 2,
                "name": "vm1",
                "cluster": "c1",
                "newest": "n2",
            },
            {"ts": _iso(), "repository": "r1", "uuid": None, "used_bytes": 200},
        ]
    )
    snap = store.latest_breakdown()
    vms = snap["repositories"][0]["vms"]
    assert len(vms) == 1 and vms[0]["used_bytes"] == 200  # newest wins


def test_prune_drops_tiers_but_keeps_vm_state(tmp_path):
    store = MetricsStore(tmp_path / "m.db")
    store.upsert_discovery(
        [
            {
                "uuid": "u1",
                "cluster": "c1",
                "name": "vm1",
                "hypervisor": "hv1",
                "state": "running",
                "discovered_at": _iso(),
            }
        ]
    )
    store.append_resource(
        [
            {
                "ts": _iso(),
                "job_id": "j1",
                "uuid": "u1",
                "kind": "backup",
                "rchar": 1,
                "wchar": 1,
                "read_bytes": 0,
                "write_bytes": 0,
                "sock_rx": 1,
                "sock_tx": 0,
            }
        ]
    )
    store.append_resource(
        [
            {
                "ts": _iso(days=400),
                "job_id": "j2",
                "uuid": "u1",
                "kind": "backup",
                "rchar": 1,
                "wchar": 1,
                "read_bytes": 0,
                "write_bytes": 0,
                "sock_rx": 1,
                "sock_tx": 0,
            }
        ]
    )
    store.record_repository(
        [{"ts": _iso(), "repository": "r1", "uuid": "u1", "used_bytes": 1}]
    )
    store.record_repository(
        [{"ts": _iso(days=400), "repository": "r1", "uuid": "u1", "used_bytes": 2}]
    )

    store.prune(fine_before=_iso(days=200), meta_before=_iso(days=400))
    # Rows older than the cutoff are dropped; newer ones kept. j1 (day 0) and
    # the day-0 repo sample are old; j2 (day 400) and the day-400 repo sample new.
    assert store.resource_series("j1") == []
    assert [s["job_id"] for s in store.resource_series("j2")] == ["j2"]
    assert [s["used_bytes"] for s in store.vm_repository_series("u1")] == [2]
    # vm_state is never pruned.
    assert store.get_vm("u1")["hypervisor"] == "hv1"


def test_resource_samples_carry_cpu_and_rss(tmp_path):
    store = MetricsStore(tmp_path / "m.db")
    store.append_resource(
        [
            {
                "ts": _iso(),
                "job_id": "j1",
                "uuid": "u1",
                "kind": "backup",
                "rchar": 10,
                "wchar": 5,
                "read_bytes": 0,
                "write_bytes": 4,
                "sock_rx": 9,
                "sock_tx": 1,
                "cpu_seconds": 2.5,
                "rss_bytes": 1024,
            },
        ]
    )
    row = store.resource_series("j1")[0]
    assert row["cpu_seconds"] == 2.5 and row["rss_bytes"] == 1024
    assert store.resource_window()[0]["cpu_seconds"] == 2.5


def test_host_series_and_prune(tmp_path):
    store = MetricsStore(tmp_path / "m.db")
    store.record_host(
        [
            {
                "ts": _iso(),
                "cpu_percent": 12.5,
                "mem_used_bytes": 100,
                "mem_total_bytes": 200,
            },
            {
                "ts": _iso(days=400),
                "cpu_percent": 40.0,
                "mem_used_bytes": 150,
                "mem_total_bytes": 200,
            },
        ]
    )
    series = store.host_series()
    assert [s["cpu_percent"] for s in series] == [12.5, 40.0]
    # Host samples are fine-grained → pruned with the fine tier.
    store.prune(fine_before=_iso(days=200), meta_before=None)
    assert [s["cpu_percent"] for s in store.host_series()] == [40.0]


def test_prune_none_cutoff_keeps_everything(tmp_path):
    store = MetricsStore(tmp_path / "m.db")
    store.append_resource(
        [
            {
                "ts": _iso(),
                "job_id": "j1",
                "uuid": "u1",
                "kind": "backup",
                "rchar": 1,
                "wchar": 1,
                "read_bytes": 0,
                "write_bytes": 0,
                "sock_rx": 1,
                "sock_tx": 0,
            }
        ]
    )
    store.prune(fine_before=None, meta_before=None)
    assert len(store.resource_series("j1")) == 1


# ---- migration 3: chain stats, verify, host detail, forecast ----------------


def _walk_row(**over):
    row = {
        "repository": "r1",
        "uuid": "u1",
        "rotation": "20260101_000000",
        "chain": "20260101_000000",
        "mtime": 1.0,
        "size_bytes": 300,
        "points": 3,
        "restore_points": ["virtnbdbackup.0", "virtnbdbackup.1"],
        "disks": ["vda"],
        "modified": _iso(),
    }
    row.update(over)
    return row


def test_chain_stats_reports_truncation(tmp_path, monkeypatch):
    """Over the row cap: newest rows kept, truncated flag raised — never a
    silent drop."""
    import nc_backup.metrics.store as metrics_mod

    store = MetricsStore(tmp_path / "m.db")
    store.upsert_chain_walk(
        [
            _walk_row(rotation=f"2026010{i}_000000", chain=f"2026010{i}_000000")
            for i in range(3)
        ]
    )
    monkeypatch.setattr(metrics_mod, "_MAX_SERIES", 2)
    rows, truncated = store.chain_stats()
    assert truncated is True
    assert [r["rotation"] for r in rows] == ["20260102_000000", "20260101_000000"]


def test_chain_stats_disjoint_writers(tmp_path):
    store = MetricsStore(tmp_path / "m.db")
    store.upsert_chain_walk([_walk_row()])
    store.upsert_chain_sizes(
        {
            "repository": "r1",
            "uuid": "u1",
            "rotation": "20260101_000000",
            "chain": "20260101_000000",
            "logical_bytes": 900,
            "stored_bytes": 300,
            "compression_ratio": 3.0,
            "computed_at": _iso(),
        }
    )
    row = store.get_chain("r1", "u1", "20260101_000000", "20260101_000000")
    assert row["size_bytes"] == 300 and row["logical_bytes"] == 900
    assert row["restore_points"] == ["virtnbdbackup.0", "virtnbdbackup.1"]

    # A walk refresh (new increment landed) keeps the finalize-owned columns.
    store.upsert_chain_walk([_walk_row(mtime=2.0, size_bytes=320, points=4)])
    row = store.get_chain("r1", "u1", "20260101_000000", "20260101_000000")
    assert row["size_bytes"] == 320 and row["mtime"] == 2.0
    assert row["logical_bytes"] == 900 and row["compression_ratio"] == 3.0


def test_chain_rollup_and_reconcile(tmp_path):
    store = MetricsStore(tmp_path / "m.db")
    store.upsert_chain_walk(
        [
            _walk_row(),
            _walk_row(
                rotation="20260201_000000",
                chain="20260201_000000",
                size_bytes=100,
                points=1,
                restore_points=[],
                disks=["vda"],
            ),
        ]
    )
    store.upsert_chain_sizes(
        {
            "repository": "r1",
            "uuid": "u1",
            "rotation": "20260101_000000",
            "chain": "20260101_000000",
            "logical_bytes": 900,
            "stored_bytes": 300,
            "compression_ratio": 3.0,
            "computed_at": _iso(),
        }
    )
    roll = store.chain_rollup()
    assert len(roll) == 1
    r = roll[0]
    assert r["chains"] == 2 and r["points"] == 4 and r["size_bytes"] == 400
    assert r["oldest_chain"] == "20260101_000000"
    assert r["newest_chain"] == "20260201_000000"
    # Ratio recomputed from summed byte totals (NULLs ignored by SUM).
    assert r["compression_ratio"] == 3.0

    # Reconcile drops rows the walk no longer sees (chain deleted on disk).
    store.reconcile_chains("r1", {("u1", "20260201_000000", "20260201_000000")})
    chains, truncated = store.chain_stats(uuid="u1")
    assert [c["chain"] for c in chains] == ["20260201_000000"]
    assert truncated is False


def test_last_verify_upsert_is_disjoint(tmp_path):
    store = MetricsStore(tmp_path / "m.db")
    store.upsert_last_backup(
        {
            "uuid": "u1",
            "cluster": "c1",
            "name": "vm1",
            "last_backup_at": _iso(),
            "last_backup_status": "succeeded",
            "last_backup_level": "full",
            "last_backup_job_id": "j1",
        }
    )
    store.upsert_last_verify(
        {
            "uuid": "u1",
            "cluster": "c1",
            "name": "vm1",
            "last_verify_at": _iso(hours=1),
            "last_verify_status": "succeeded",
            "last_verify_job_id": "j2",
        }
    )
    row = store.get_vm("u1")
    assert row["last_backup_job_id"] == "j1"
    assert row["last_verify_job_id"] == "j2"
    assert row["last_verify_status"] == "succeeded"


def _summary(job_id, uuid, ts, **over):
    row = {
        "job_id": job_id,
        "uuid": uuid,
        "repository": "r1",
        "level": "full",
        "ts": ts,
        "duration_seconds": 10.0,
        "fstype": "ext4",
        "block_io": 1,
        "net_in_bytes": 1,
        "net_out_bytes": 1,
        "disk_read_bytes": 0,
        "disk_write_bytes": 1,
        "avg_disk_write_bps": 1.0,
        "peak_disk_write_bps": 1.0,
        "avg_net_bps": 1.0,
        "peak_net_bps": 1.0,
    }
    row.update(over)
    return row


def test_latest_summary_per_vm_kinds(tmp_path):
    store = MetricsStore(tmp_path / "m.db")
    store.record_summary(_summary("j1", "u1", _iso()))  # legacy NULL kind
    store.record_summary(
        _summary("j2", "u1", _iso(hours=1), kind="backup", compression_ratio=2.0)
    )
    store.record_summary(_summary("j3", "u1", _iso(hours=2), kind="verify"))
    backups = store.latest_summary_per_vm()
    assert [r["job_id"] for r in backups] == ["j2"]  # newest backup, not verify
    assert backups[0]["compression_ratio"] == 2.0
    verifies = store.latest_summary_per_vm(kind="verify")
    assert [r["job_id"] for r in verifies] == ["j3"]


def test_host_detail_record_series_latest_and_prune(tmp_path):
    store = MetricsStore(tmp_path / "m.db")
    store.record_host_detail(
        [
            {
                "ts": _iso(),
                "device": "sda",
                "read_bytes": 1,
                "write_bytes": 2,
                "reads": 1,
                "writes": 1,
                "read_time_ms": 1,
                "write_time_ms": 1,
                "io_time_ms": 1,
                "weighted_io_time_ms": 1,
                "in_flight": 0,
            },
            {
                "ts": _iso(days=400),
                "device": "sda",
                "read_bytes": 10,
                "write_bytes": 20,
                "reads": 2,
                "writes": 2,
                "read_time_ms": 2,
                "write_time_ms": 2,
                "io_time_ms": 2,
                "weighted_io_time_ms": 2,
                "in_flight": 1,
            },
        ],
        [
            {
                "ts": _iso(),
                "iface": "eth0",
                "rx_bytes": 1,
                "tx_bytes": 2,
                "rx_packets": 1,
                "tx_packets": 1,
                "rx_errs": 0,
                "tx_errs": 0,
                "rx_drop": 0,
                "tx_drop": 0,
            }
        ],
        [
            {
                "ts": _iso(),
                "mount": "/",
                "total_bytes": 10,
                "used_bytes": 5,
                "free_bytes": 5,
                "inodes_total": 100,
                "inodes_free": 90,
            }
        ],
    )
    assert [s["write_bytes"] for s in store.host_disk_series("sda")] == [2, 20]
    assert store.host_net_series("eth0")[0]["rx_bytes"] == 1
    assert store.host_fs_series("/")[0]["used_bytes"] == 5
    latest = store.latest_host_detail()
    assert latest["disks"][0]["write_bytes"] == 20  # newest row per device
    assert latest["nets"][0]["iface"] == "eth0"
    assert latest["fs"][0]["mount"] == "/"
    # Detail tables are fine-grained → pruned with the fine tier.
    store.prune(fine_before=_iso(days=200), meta_before=None)
    assert [s["write_bytes"] for s in store.host_disk_series("sda")] == [20]
    assert store.host_net_series() == []


def test_latest_host_decodes_core_percents(tmp_path):
    store = MetricsStore(tmp_path / "m.db")
    store.record_host(
        [
            {
                "ts": _iso(),
                "cpu_percent": 10.0,
                "mem_used_bytes": 1,
                "mem_total_bytes": 2,
                "core_percents": "[5.0, 15.0]",
                "load1": 0.1,
                "swap_used_bytes": 0,
            }
        ]
    )
    host = store.latest_host()
    assert host["core_percents"] == [5.0, 15.0] and host["load1"] == 0.1


def test_repository_forecast(tmp_path):
    store = MetricsStore(tmp_path / "m.db")
    now = datetime.datetime.now(datetime.UTC)
    day = datetime.timedelta(days=1)
    store.record_repository(
        [
            {
                "ts": (now - 2 * day).isoformat(),
                "repository": "r1",
                "uuid": None,
                "used_bytes": 100,
                "total_bytes": 1000,
                "free_bytes": 900,
            },
            {
                "ts": now.isoformat(),
                "repository": "r1",
                "uuid": None,
                "used_bytes": 300,
                "total_bytes": 1000,
                "free_bytes": 700,
            },
            {
                "ts": (now - 2 * day).isoformat(),
                "repository": "flat",
                "uuid": None,
                "used_bytes": 100,
                "total_bytes": 1000,
                "free_bytes": 900,
            },
            {
                "ts": now.isoformat(),
                "repository": "flat",
                "uuid": None,
                "used_bytes": 100,
                "total_bytes": 1000,
                "free_bytes": 900,
            },
        ]
    )
    f = store.repository_forecast("r1")
    assert round(f["growth_bytes_per_day"]) == 100
    assert round(f["days_until_full"]) == 7
    flat = store.repository_forecast("flat")
    assert flat["days_until_full"] is None
    assert store.repository_forecast("missing") is None


# ---- baseline schema vs migration chain (drift guard) ------------------------


def test_schema_matches_replayed_migrations(tmp_path):
    """_SCHEMA (fresh fast path) and the delta chain must produce the same DB."""
    import sqlite3

    from nc_backup.metrics import store as metrics_mod
    from test_store import _fingerprint

    fresh = MetricsStore(tmp_path / "fresh.db")
    conn = sqlite3.connect(tmp_path / "replay.db")
    for i, step in enumerate(metrics_mod._MIGRATIONS):
        conn.executescript(f"BEGIN;\n{step};\nPRAGMA user_version = {i + 1};\nCOMMIT;")
    assert _fingerprint(fresh._conn) == _fingerprint(conn)
    assert (
        fresh._conn.execute("PRAGMA user_version").fetchone()[0] == metrics_mod._VERSION
    )


def test_v2_db_upgrades_in_place_with_data(tmp_path):
    """A deployed pre-migration-3 metrics.db keeps its rows through upgrade."""
    import sqlite3

    from nc_backup.metrics import store as metrics_mod

    path = tmp_path / "m.db"
    conn = sqlite3.connect(path)
    for i, step in enumerate(metrics_mod._MIGRATIONS[:2]):  # v2: pre chain_stats
        conn.executescript(f"BEGIN;\n{step};\nPRAGMA user_version = {i + 1};\nCOMMIT;")
    conn.execute(
        "INSERT INTO host_samples (ts, cpu_percent) VALUES ('2026-01-01', 5.0)"
    )
    conn.commit()
    conn.close()
    store = MetricsStore(path)
    assert store.host_series()[0]["cpu_percent"] == 5.0  # data survived
    assert store.chain_stats() == ([], False)  # new table exists and is queryable


def test_trim_enforces_size_cap_dropping_oldest(tmp_path):
    store = MetricsStore(tmp_path / "m.db")
    store.upsert_discovery(
        [
            {
                "uuid": "u1",
                "cluster": "c1",
                "name": "vm1",
                "hypervisor": "hv1",
                "state": "running",
                "discovered_at": _iso(),
            }
        ]
    )
    # A few hundred fine samples per day-offset, oldest first.
    for day in range(200):
        store.append_resource(
            [
                {
                    "ts": _iso(days=day),
                    "job_id": f"j{day}",
                    "uuid": "u1",
                    "kind": "backup",
                    "rchar": 1,
                    "wchar": 1,
                    "read_bytes": 0,
                    "write_bytes": 0,
                    "sock_rx": 1,
                    "sock_tx": 0,
                }
                for _ in range(40)
            ]
        )
        store.record_repository(
            [
                {
                    "ts": _iso(days=day),
                    "repository": "r1",
                    "uuid": "u1",
                    "used_bytes": day,
                }
            ]
        )

    before = db_live_bytes(store._conn)
    cap = before // 2
    assert store.trim(cap) > 0
    assert db_live_bytes(store._conn) <= cap
    # Oldest fine samples gone, newest kept, current state untouched.
    assert store.resource_series("j0") == []
    assert [s["job_id"] for s in store.resource_series("j199")][:1] == ["j199"]
    assert store.get_vm("u1")["hypervisor"] == "hv1"


def test_trim_is_a_noop_when_unlimited(tmp_path):
    store = MetricsStore(tmp_path / "m.db")
    store.record_repository(
        [{"ts": _iso(), "repository": "r1", "uuid": "u1", "used_bytes": 1}]
    )
    assert store.trim(0) == 0
    assert [s["used_bytes"] for s in store.vm_repository_series("u1")] == [1]
