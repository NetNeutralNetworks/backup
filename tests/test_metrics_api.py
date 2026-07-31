"""Metrics read API: endpoint shapes, time filters, disabled + 404 behavior."""

from fastapi.testclient import TestClient

from nc_backup.api import create_api_app
from nc_backup.config import AppConfig

_T0 = "2026-01-01T00:00:00+00:00"
_T1 = "2026-01-01T01:00:00+00:00"
_U1 = "11111111-1111-1111-1111-111111111111"  # a valid uuid (params are validated)


def _app(tmp_path, **system):
    return create_api_app(
        AppConfig(
            repositories={
                "repositories": [{"name": "default", "dir": str(tmp_path / "b")}]
            },
            config={"system": {"state_dir": str(tmp_path / "state"), **system}},
        )
    )


def _seed(store):
    store.record_repository(
        [
            {
                "ts": _T0,
                "repository": "default",
                "uuid": _U1,
                "used_bytes": 100,
                "chains": 1,
                "points": 1,
                "name": "vm1",
                "cluster": "c1",
            },
            {
                "ts": _T0,
                "repository": "default",
                "uuid": None,
                "used_bytes": 100,
                "total_bytes": 1000,
                "free_bytes": 900,
            },
            {
                "ts": _T1,
                "repository": "default",
                "uuid": _U1,
                "used_bytes": 150,
                "chains": 1,
                "points": 2,
                "name": "vm1",
                "cluster": "c1",
            },
        ]
    )
    store.append_resource(
        [
            {
                "ts": _T0,
                "job_id": "j1",
                "uuid": _U1,
                "kind": "backup",
                "rchar": 10,
                "wchar": 8,
                "read_bytes": 0,
                "write_bytes": 7,
                "sock_rx": 9,
                "sock_tx": 1,
            },
        ]
    )
    store.record_summary(
        {
            "job_id": "j1",
            "uuid": _U1,
            "repository": "default",
            "level": "full",
            "ts": _T0,
            "duration_seconds": 10.0,
            "fstype": "ext4",
            "block_io": 1,
            "net_in_bytes": 9,
            "net_out_bytes": 1,
            "disk_read_bytes": 0,
            "disk_write_bytes": 7,
            "avg_disk_write_bps": 0.7,
            "peak_disk_write_bps": 1.0,
            "avg_net_bps": 1.0,
            "peak_net_bps": 2.0,
        }
    )


def test_metrics_endpoints(tmp_path):
    app = _app(tmp_path)
    client = TestClient(app)
    _seed(app.state.metrics())

    # Narrowed form of the batched endpoint: one repository by name.
    repo = client.get(
        "/api/v1/metrics/repositories/series", params={"repository": "default"}
    ).json()["repositories"][0]
    assert repo["repository"] == "default"
    assert repo["latest"]["total_bytes"] == 1000
    # Unknown names filter to empty, not 404.
    assert client.get(
        "/api/v1/metrics/repositories/series", params={"repository": "nope"}
    ).json() == {"repositories": []}

    # Batched all-repos endpoint (one call per server for the fleet view).
    batch = client.get("/api/v1/metrics/repositories/series").json()
    assert len(batch["repositories"]) == 1
    r = batch["repositories"][0]
    assert r["repository"] == "default"
    assert r["latest"]["free_bytes"] == 900
    assert [s["used_bytes"] for s in r["samples"]] == [100]  # repo-total rows only
    assert "days_until_full" in r

    vm = client.get("/api/v1/metrics/repositories/vms", params={"uuid": _U1}).json()
    assert [s["used_bytes"] for s in vm["samples"]] == [100, 150]

    # since keeps in-window points and prepends the newest pre-window sample
    # (the anchor: the value in force entering the window).
    vm_since = client.get(
        "/api/v1/metrics/repositories/vms", params={"uuid": _U1, "since": _T1}
    ).json()
    assert [s["used_bytes"] for s in vm_since["samples"]] == [100, 150]
    assert vm_since["samples"][0]["ts"] == _T0

    backups = client.get("/api/v1/metrics/backups", params={"uuid": _U1}).json()
    assert backups["samples"][0]["disk_write_bytes"] == 7

    recent = client.get("/api/v1/metrics/backups?limit=20").json()
    assert recent["samples"][0]["job_id"] == "j1"

    job = client.get("/api/v1/metrics/jobs", params={"job_id": "j1"}).json()
    assert job["block_io"] is True and job["fstype"] == "ext4"
    assert len(job["samples"]) == 1 and job["summary"]["net_in_bytes"] == 9

    window = client.get("/api/v1/metrics/throughput").json()
    assert len(window["samples"]) == 1

    app.state.metrics().record_host(
        [
            {
                "ts": _T0,
                "cpu_percent": 20.0,
                "mem_used_bytes": 100,
                "mem_total_bytes": 400,
            },
        ]
    )
    host = client.get("/api/v1/metrics/host").json()
    assert host["samples"][0]["cpu_percent"] == 20.0


def test_unknown_job_is_empty(tmp_path):
    app = _app(tmp_path)
    body = TestClient(app).get("/api/v1/metrics/jobs", params={"job_id": "nope"}).json()
    assert body["samples"] == [] and body["summary"] is None


def test_metrics_disabled_returns_503(tmp_path):
    app = _app(tmp_path, metrics_enabled=False)
    assert TestClient(app).get("/api/v1/metrics/repositories/series").status_code == 503


# ---- new endpoints: prometheus, host detail, chains, forecast, success, vms --


def _seed_extended(store):
    _seed(store)
    store.record_repository(
        [
            {
                "ts": _T1,
                "repository": "default",
                "uuid": None,
                "used_bytes": 200,
                "total_bytes": 1000,
                "free_bytes": 800,
            },
        ]
    )
    store.upsert_last_backup(
        {
            "uuid": _U1,
            "cluster": "c1",
            "name": "vm1",
            "last_backup_at": _T1,
            "last_backup_status": "succeeded",
            "last_backup_level": "full",
            "last_backup_job_id": "j1",
        }
    )
    store.upsert_last_verify(
        {
            "uuid": _U1,
            "cluster": "c1",
            "name": "vm1",
            "last_verify_at": _T1,
            "last_verify_status": "succeeded",
            "last_verify_job_id": "j1",
        }
    )
    store.upsert_chain_walk(
        [
            {
                "repository": "default",
                "uuid": _U1,
                "rotation": "20260101_000000",
                "chain": "20260101_000000",
                "mtime": 1.0,
                "size_bytes": 100,
                "points": 2,
                "restore_points": ["virtnbdbackup.0"],
                "disks": ["vda"],
                "modified": _T0,
            }
        ]
    )
    store.upsert_chain_sizes(
        {
            "repository": "default",
            "uuid": _U1,
            "rotation": "20260101_000000",
            "chain": "20260101_000000",
            "logical_bytes": 300,
            "stored_bytes": 100,
            "compression_ratio": 3.0,
            "computed_at": _T1,
        }
    )
    store.record_host(
        [
            {
                "ts": _T1,
                "cpu_percent": 15.0,
                "mem_used_bytes": 100,
                "mem_total_bytes": 400,
                "load1": 0.5,
                "core_percents": "[10.0, 20.0]",
            }
        ]
    )
    store.record_host_detail(
        [
            {
                "ts": _T1,
                "device": "sda",
                "read_bytes": 1,
                "write_bytes": 2,
                "reads": 1,
                "writes": 1,
                "read_time_ms": 0,
                "write_time_ms": 0,
                "io_time_ms": 0,
                "weighted_io_time_ms": 0,
                "in_flight": 0,
            }
        ],
        [
            {
                "ts": _T1,
                "iface": "eth0",
                "rx_bytes": 3,
                "tx_bytes": 4,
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
                "ts": _T1,
                "mount": "/",
                "total_bytes": 10,
                "used_bytes": 5,
                "free_bytes": 5,
                "inodes_total": 10,
                "inodes_free": 9,
            }
        ],
    )


def test_prometheus_exposition(tmp_path):
    app = _app(tmp_path)
    client = TestClient(app)
    _seed_extended(app.state.metrics())

    resp = client.get("/api/v1/metrics/prometheus")
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/plain; version=0.0.4")
    body = resp.text
    assert "# TYPE nc_backup_up gauge\nnc_backup_up 1" in body
    assert 'nc_backup_repository_used_bytes{repository="default"} 200' in body
    assert f'nc_backup_vm_last_backup_success{{uuid="{_U1}"}} 1' in body
    assert f'nc_backup_vm_last_verify_success{{uuid="{_U1}"}} 1' in body
    assert (
        f'nc_backup_vm_compression_ratio{{uuid="{_U1}",repository="default"}} 3.0'
        in body
    )
    assert f'nc_backup_vm_restore_points{{uuid="{_U1}",repository="default"}} 2' in body
    assert "nc_backup_host_cpu_percent 15.0" in body
    assert 'nc_backup_host_core_percent{core="1"} 20.0' in body
    assert 'nc_backup_host_disk_written_bytes_total{device="sda"} 2' in body
    assert 'nc_backup_host_fs_used_bytes{mount="/"} 5' in body
    assert "nc_backup_jobs_running 0" in body
    # Every HELP has a TYPE (loose format sanity, no stray label chars).
    helps = [ln.split()[2] for ln in body.splitlines() if ln.startswith("# HELP")]
    types = [ln.split()[2] for ln in body.splitlines() if ln.startswith("# TYPE")]
    assert helps == types


def test_prometheus_restore_and_mount_series(tmp_path):
    app = _app(tmp_path)
    client = TestClient(app)
    store = app.state.metrics()
    store.upsert_last_restore(
        {
            "uuid": _U1,
            "cluster": "c1",
            "name": "vm1",
            "last_restore_at": _T1,
            "last_restore_status": "succeeded",
            "last_restore_level": "define",
            "last_restore_job_id": "r1",
        }
    )
    store.upsert_last_mount(
        {
            "uuid": _U1,
            "last_mount_at": _T1,
            "last_mount_status": "ready",
            "last_mount_job_id": "m1",
        }
    )
    store.record_summary(
        {
            "job_id": "r1",
            "uuid": _U1,
            "ts": _T1,
            "kind": "restore",
            "level": "define",
            "duration_seconds": 12.0,
        }
    )
    store.record_summary(
        {
            "job_id": "m1",
            "uuid": _U1,
            "ts": _T1,
            "kind": "mount",
            "duration_seconds": 3.5,
        }
    )
    body = client.get("/api/v1/metrics/prometheus").text
    assert f'nc_backup_vm_last_restore_success{{uuid="{_U1}"}} 1' in body
    assert (
        f'nc_backup_restore_duration_seconds{{uuid="{_U1}",level="define"}} 12.0'
        in body
    )
    assert f'nc_backup_vm_last_mount_success{{uuid="{_U1}"}} 1' in body
    assert f'nc_backup_mount_open_duration_seconds{{uuid="{_U1}"}} 3.5' in body
    assert "nc_backup_mounts_active 0" in body


def test_prometheus_disabled_is_503(tmp_path):
    app = _app(tmp_path, metrics_enabled=False)
    assert TestClient(app).get("/api/v1/metrics/prometheus").status_code == 503
    assert TestClient(app).get("/api/v1/metrics/success").status_code == 503


def test_host_detail_chain_and_success_endpoints(tmp_path):
    app = _app(tmp_path)
    client = TestClient(app)
    _seed_extended(app.state.metrics())

    disks = client.get("/api/v1/metrics/host/disks", params={"device": "sda"}).json()
    assert disks["samples"][0]["write_bytes"] == 2
    assert (
        client.get("/api/v1/metrics/host/disks", params={"device": "none"}).json()[
            "samples"
        ]
        == []
    )
    nets = client.get("/api/v1/metrics/host/nets").json()
    assert nets["samples"][0]["iface"] == "eth0"
    fs = client.get("/api/v1/metrics/host/fs").json()
    assert fs["samples"][0]["mount"] == "/"

    chains = client.get("/api/v1/metrics/chains", params={"uuid": _U1}).json()
    assert chains["chains"][0]["restore_points"] == ["virtnbdbackup.0"]
    assert chains["chains"][0]["compression_ratio"] == 3.0
    # Unknown uuid filters to empty, no 404 — same shape either way; a
    # malformed uuid is rejected by validation.
    assert client.get(
        "/api/v1/metrics/chains",
        params={"uuid": "99999999-9999-9999-9999-999999999999"},
    ).json() == {"chains": [], "truncated": False}
    assert (
        client.get("/api/v1/metrics/chains", params={"uuid": "nope"}).status_code == 422
    )

    success = client.get("/api/v1/metrics/success").json()
    assert success["window"] == 20
    assert "rates" in success and "counts" in success

    vm = client.get("/api/v1/metrics/vms", params={"uuid": _U1}).json()["vms"][0]
    assert vm["state"]["last_backup_status"] == "succeeded"
    assert vm["chains"][0]["compression_ratio"] == 3.0

    # Unfiltered = every VM in one payload (gateway snapshot ingest).
    bulk_chains = client.get("/api/v1/metrics/chains").json()["chains"]
    assert [c["uuid"] for c in bulk_chains] == [_U1]
    vms = client.get("/api/v1/metrics/vms").json()["vms"]
    assert [v["uuid"] for v in vms] == [_U1]
    assert vms[0] == vm


def test_host_series_broadened_and_cores(tmp_path):
    app = _app(tmp_path)
    client = TestClient(app)
    app.state.metrics().record_host(
        [
            {
                "ts": _T1,
                "cpu_percent": 15.0,
                "mem_used_bytes": 100,
                "mem_total_bytes": 400,
                "mem_cached_bytes": 50,
                "swap_total_bytes": 2048,
                "swap_used_bytes": 512,
                "load1": 0.5,
                "load5": 0.4,
                "load15": 0.3,
                "iowait_percent": 1.2,
                "procs_running": 2,
                "procs_blocked": 0,
                "ctxt_per_second": 900.0,
                "service_cpu_percent": 3.0,
                "service_rss_bytes": 4096,
                "service_fds": 12,
                "core_percents": "[10.0, 20.0]",
            }
        ]
    )
    s = client.get("/api/v1/metrics/host").json()["samples"][0]
    assert s["swap_used_bytes"] == 512 and s["load1"] == 0.5
    assert s["iowait_percent"] == 1.2 and s["procs_running"] == 2
    assert s["service_fds"] == 12 and "core_percents" not in s

    cored = client.get("/api/v1/metrics/host", params={"cores": "true"}).json()
    assert cored["samples"][0]["core_percents"] == [10.0, 20.0]


def test_backups_kind_filter(tmp_path):
    app = _app(tmp_path)
    client = TestClient(app)
    store = app.state.metrics()
    _seed(store)  # j1 is a NULL-kind backup row
    store.record_summary(
        {
            "job_id": "v1",
            "uuid": _U1,
            "repository": "default",
            "level": "full",
            "kind": "verify",
            "ts": _T1,
            "duration_seconds": 5.0,
            "fstype": "ext4",
            "block_io": 1,
        }
    )
    all_rows = client.get(f"/api/v1/metrics/backups?uuid={_U1}").json()["samples"]
    assert {r["job_id"] for r in all_rows} == {"j1", "v1"}
    # NULL kind counts as backup; verify is excluded.
    backups = client.get(
        "/api/v1/metrics/backups", params={"uuid": _U1, "kind": "backup"}
    ).json()["samples"]
    assert {r["job_id"] for r in backups} == {"j1"}
    verifies = client.get(
        "/api/v1/metrics/backups", params={"uuid": _U1, "kind": "verify"}
    ).json()["samples"]
    assert {r["job_id"] for r in verifies} == {"v1"}
    assert (
        client.get(
            "/api/v1/metrics/backups", params={"uuid": _U1, "kind": "bogus"}
        ).status_code
        == 422
    )
    assert (
        client.get("/api/v1/metrics/backups", params={"kind": "bogus"}).status_code
        == 422
    )


def test_repository_io_endpoint(tmp_path, monkeypatch):
    from nc_backup import storage

    app = _app(tmp_path)
    client = TestClient(app)
    app.state.metrics().record_host_detail(
        [
            {
                "ts": _T1,
                "device": "sda",
                "read_bytes": 100,
                "write_bytes": 200,
                "reads": 5,
                "writes": 6,
                "read_time_ms": 0,
                "write_time_ms": 0,
                "io_time_ms": 0,
                "weighted_io_time_ms": 0,
                "in_flight": 0,
            }
        ],
        [],
        [],
    )
    monkeypatch.setattr(
        storage,
        "backing_device",
        lambda path, **kw: storage.DeviceInfo("ext4", True, "/dev/sda", "sda", ()),
    )
    resp = client.get(
        "/api/v1/metrics/repositories/io", params={"repository": "default"}
    ).json()
    assert resp["device"] == "sda" and resp["block_io"] is True
    assert resp["samples"][0]["write_bytes"] == 200

    # Unknown repository is an empty structure, not a 404.
    nope = client.get(
        "/api/v1/metrics/repositories/io", params={"repository": "nope"}
    ).json()
    assert nope["device"] is None and nope["samples"] == []

    monkeypatch.setattr(
        storage,
        "backing_device",
        lambda path, **kw: storage.DeviceInfo("nfs", False, "srv:/e", None, ()),
    )
    off = client.get(
        "/api/v1/metrics/repositories/io", params={"repository": "default"}
    ).json()
    assert off["device"] is None and off["block_io"] is False
    assert off["samples"] == []


def test_success_series_endpoint(tmp_path):
    app = _app(tmp_path)
    client = TestClient(app)
    _store = app.state.metrics()  # enable metrics (503 guard)
    jobs = app.state.jobs
    store = jobs._job_store()
    for i, (day, status) in enumerate(
        [
            ("2026-01-01", "succeeded"),
            ("2026-01-01", "failed"),
            ("2026-01-02", "succeeded"),
        ]
    ):
        store.upsert(
            {
                "id": f"j{i}",
                "uuid": _U1,
                "kind": "backup",
                "status": status,
                "created_at": f"{day}T12:00:00+00:00",
                "commands": "[]",
            }
        )
    out = client.get("/api/v1/metrics/success/series", params={"bucket": 86400}).json()
    assert out["bucket"] == 86400
    buckets = {s["ts"][:10]: (s["total"], s["succeeded"]) for s in out["samples"]}
    assert buckets["2026-01-01"] == (2, 1)
    assert buckets["2026-01-02"] == (1, 1)
    # bucket is clamped into [3600, 604800].
    clamped = client.get("/api/v1/metrics/success/series", params={"bucket": 1}).json()
    assert clamped["bucket"] == 3600


def test_forecast_endpoint(tmp_path):
    import datetime

    app = _app(tmp_path)
    client = TestClient(app)
    store = app.state.metrics()
    now = datetime.datetime.now(datetime.UTC)
    day = datetime.timedelta(days=1)
    store.record_repository(
        [
            {
                "ts": (now - 2 * day).isoformat(),
                "repository": "default",
                "uuid": None,
                "used_bytes": 100,
                "total_bytes": 1000,
                "free_bytes": 900,
            },
            {
                "ts": now.isoformat(),
                "repository": "default",
                "uuid": None,
                "used_bytes": 300,
                "total_bytes": 1000,
                "free_bytes": 700,
            },
        ]
    )
    f = client.get(
        "/api/v1/metrics/repositories/forecast", params={"repository": "default"}
    ).json()["forecasts"][0]
    assert round(f["growth_bytes_per_day"]) == 100
    assert round(f["days_until_full"]) == 7
    # Unknown repository filters to an empty list, not a 404.
    empty = client.get(
        "/api/v1/metrics/repositories/forecast", params={"repository": "nothing"}
    ).json()
    assert empty["forecasts"] == []
