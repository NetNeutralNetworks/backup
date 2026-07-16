"""MetricsStore: schema/migrations, vm_state read-model, series, pruning."""

import datetime

from nc_backup.metrics import MetricsStore


def _iso(**delta):
    return (datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
            + datetime.timedelta(**delta)).isoformat()


def test_migration_is_idempotent(tmp_path):
    path = tmp_path / "m.db"
    MetricsStore(path)
    reopened = MetricsStore(path)  # re-open must not re-run migration 1
    assert reopened.vm_state() == []


def test_vm_state_disjoint_writers_do_not_clobber(tmp_path):
    store = MetricsStore(tmp_path / "m.db")
    store.upsert_discovery([{
        "uuid": "u1", "cluster": "c1", "name": "vm1", "hypervisor": "hv1",
        "state": "running", "discovered_at": _iso(),
    }])
    store.upsert_last_backup({
        "uuid": "u1", "cluster": "c1", "name": "vm1",
        "last_backup_at": _iso(hours=1), "last_backup_status": "succeeded",
        "last_backup_level": "full", "last_backup_job_id": "j1",
    })
    row = store.get_vm("u1")
    # Last-backup write kept the discovery columns intact.
    assert row["hypervisor"] == "hv1" and row["state"] == "running"
    assert row["last_backup_status"] == "succeeded" and row["last_backup_job_id"] == "j1"

    # A later discovery refresh (e.g. VM moved / shut off) keeps last-backup.
    store.upsert_discovery([{
        "uuid": "u1", "cluster": "c1", "name": "vm1", "hypervisor": None,
        "state": "absent", "discovered_at": _iso(hours=2),
    }])
    row = store.get_vm("u1")
    assert row["state"] == "absent" and row["hypervisor"] is None
    assert row["last_backup_status"] == "succeeded"


def test_repository_and_summary_series_roundtrip(tmp_path):
    store = MetricsStore(tmp_path / "m.db")
    store.record_repository([
        {"ts": _iso(), "repository": "r1", "uuid": "u1", "used_bytes": 100,
         "chains": 1, "points": 2, "name": "vm1", "cluster": "c1"},
        {"ts": _iso(), "repository": "r1", "uuid": None, "used_bytes": 100,
         "total_bytes": 1000, "free_bytes": 900},
        {"ts": _iso(hours=1), "repository": "r1", "uuid": "u1", "used_bytes": 150,
         "chains": 1, "points": 3, "name": "vm1", "cluster": "c1"},
    ])
    vm_series = store.vm_repository_series("u1")
    assert [s["used_bytes"] for s in vm_series] == [100, 150]
    repo_series = store.repository_series("r1")
    assert repo_series[0]["total_bytes"] == 1000
    latest = store.latest_repository()
    assert latest[0]["repository"] == "r1" and latest[0]["free_bytes"] == 900

    store.record_summary({
        "job_id": "j1", "uuid": "u1", "repository": "r1", "level": "full",
        "ts": _iso(), "duration_seconds": 10.0, "fstype": "ext4", "block_io": 1,
        "net_in_bytes": 500, "net_out_bytes": 10, "disk_read_bytes": 0,
        "disk_write_bytes": 480, "avg_disk_write_bps": 48.0,
        "peak_disk_write_bps": 60.0, "avg_net_bps": 51.0, "peak_net_bps": 70.0,
    })
    assert store.get_summary("j1")["disk_write_bytes"] == 480
    assert store.summary_series("u1")[0]["block_io"] == 1

    store.record_summary({
        "job_id": "j2", "uuid": "u2", "repository": "r1", "level": "inc",
        "ts": _iso(hours=2), "duration_seconds": 5.0, "fstype": "nfs4", "block_io": 0,
        "net_in_bytes": 10, "net_out_bytes": 5, "disk_read_bytes": 0,
        "disk_write_bytes": 8, "avg_disk_write_bps": 1.6,
        "peak_disk_write_bps": 2.0, "avg_net_bps": 3.0, "peak_net_bps": 4.0,
    })
    recent = store.recent_summaries(limit=20)
    assert [r["job_id"] for r in recent] == ["j2", "j1"]  # newest first
    assert [r["job_id"] for r in store.recent_summaries(limit=1)] == ["j2"]


def test_resource_series_and_window(tmp_path):
    store = MetricsStore(tmp_path / "m.db")
    store.append_resource([
        {"ts": _iso(), "job_id": "j1", "uuid": "u1", "kind": "backup",
         "rchar": 10, "wchar": 5, "read_bytes": 0, "write_bytes": 4,
         "sock_rx": 9, "sock_tx": 1},
        {"ts": _iso(seconds=5), "job_id": "j1", "uuid": "u1", "kind": "backup",
         "rchar": 20, "wchar": 10, "read_bytes": 0, "write_bytes": 8,
         "sock_rx": 18, "sock_tx": 2},
    ])
    assert len(store.resource_series("j1")) == 2
    assert len(store.resource_window(since=_iso(), until=_iso(hours=1))) == 2
    assert store.resource_window(since=_iso(days=1)) == []


def test_latest_breakdown_reconstructs_snapshot(tmp_path):
    store = MetricsStore(tmp_path / "m.db")
    store.record_repository([
        {"ts": _iso(), "repository": "r1", "uuid": "u1", "used_bytes": 100,
         "chains": 1, "points": 1, "name": "vm1", "cluster": "c1", "newest": "n"},
        {"ts": _iso(hours=1), "repository": "r1", "uuid": "u1", "used_bytes": 200,
         "chains": 2, "points": 2, "name": "vm1", "cluster": "c1", "newest": "n2"},
        {"ts": _iso(), "repository": "r1", "uuid": None, "used_bytes": 200},
    ])
    snap = store.latest_breakdown()
    vms = snap["repositories"][0]["vms"]
    assert len(vms) == 1 and vms[0]["used_bytes"] == 200  # newest wins


def test_prune_drops_tiers_but_keeps_vm_state(tmp_path):
    store = MetricsStore(tmp_path / "m.db")
    store.upsert_discovery([{
        "uuid": "u1", "cluster": "c1", "name": "vm1", "hypervisor": "hv1",
        "state": "running", "discovered_at": _iso(),
    }])
    store.append_resource([{"ts": _iso(), "job_id": "j1", "uuid": "u1",
                            "kind": "backup", "rchar": 1, "wchar": 1,
                            "read_bytes": 0, "write_bytes": 0,
                            "sock_rx": 1, "sock_tx": 0}])
    store.append_resource([{"ts": _iso(days=400), "job_id": "j2", "uuid": "u1",
                            "kind": "backup", "rchar": 1, "wchar": 1,
                            "read_bytes": 0, "write_bytes": 0,
                            "sock_rx": 1, "sock_tx": 0}])
    store.record_repository([{"ts": _iso(), "repository": "r1", "uuid": "u1",
                              "used_bytes": 1}])
    store.record_repository([{"ts": _iso(days=400), "repository": "r1",
                              "uuid": "u1", "used_bytes": 2}])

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
    store.append_resource([
        {"ts": _iso(), "job_id": "j1", "uuid": "u1", "kind": "backup",
         "rchar": 10, "wchar": 5, "read_bytes": 0, "write_bytes": 4,
         "sock_rx": 9, "sock_tx": 1, "cpu_seconds": 2.5, "rss_bytes": 1024},
    ])
    row = store.resource_series("j1")[0]
    assert row["cpu_seconds"] == 2.5 and row["rss_bytes"] == 1024
    assert store.resource_window()[0]["cpu_seconds"] == 2.5


def test_host_series_and_prune(tmp_path):
    store = MetricsStore(tmp_path / "m.db")
    store.record_host([
        {"ts": _iso(), "cpu_percent": 12.5, "mem_used_bytes": 100, "mem_total_bytes": 200},
        {"ts": _iso(days=400), "cpu_percent": 40.0, "mem_used_bytes": 150, "mem_total_bytes": 200},
    ])
    series = store.host_series()
    assert [s["cpu_percent"] for s in series] == [12.5, 40.0]
    # Host samples are fine-grained → pruned with the fine tier.
    store.prune(fine_before=_iso(days=200), meta_before=None)
    assert [s["cpu_percent"] for s in store.host_series()] == [40.0]


def test_prune_none_cutoff_keeps_everything(tmp_path):
    store = MetricsStore(tmp_path / "m.db")
    store.append_resource([{"ts": _iso(), "job_id": "j1", "uuid": "u1",
                            "kind": "backup", "rchar": 1, "wchar": 1,
                            "read_bytes": 0, "write_bytes": 0,
                            "sock_rx": 1, "sock_tx": 0}])
    store.prune(fine_before=None, meta_before=None)
    assert len(store.resource_series("j1")) == 1
