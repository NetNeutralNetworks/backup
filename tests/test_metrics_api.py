"""Metrics read API: endpoint shapes, time filters, disabled + 404 behavior."""

from fastapi.testclient import TestClient

from nc_backup.api import create_api_app
from nc_backup.config import AppConfig

_T0 = "2026-01-01T00:00:00+00:00"
_T1 = "2026-01-01T01:00:00+00:00"


def _app(tmp_path, **system):
    return create_api_app(AppConfig(
        repositories={"repositories": [{"name": "default", "dir": str(tmp_path / "b")}]},
        config={"system": {"state_dir": str(tmp_path / "state"), **system}},
    ))


def _seed(store):
    store.record_repository([
        {"ts": _T0, "repository": "default", "uuid": "u1", "used_bytes": 100,
         "chains": 1, "points": 1, "name": "vm1", "cluster": "c1"},
        {"ts": _T0, "repository": "default", "uuid": None, "used_bytes": 100,
         "total_bytes": 1000, "free_bytes": 900},
        {"ts": _T1, "repository": "default", "uuid": "u1", "used_bytes": 150,
         "chains": 1, "points": 2, "name": "vm1", "cluster": "c1"},
    ])
    store.append_resource([
        {"ts": _T0, "job_id": "j1", "uuid": "u1", "kind": "backup",
         "rchar": 10, "wchar": 8, "read_bytes": 0, "write_bytes": 7,
         "sock_rx": 9, "sock_tx": 1},
    ])
    store.record_summary({
        "job_id": "j1", "uuid": "u1", "repository": "default", "level": "full",
        "ts": _T0, "duration_seconds": 10.0, "fstype": "ext4", "block_io": 1,
        "net_in_bytes": 9, "net_out_bytes": 1, "disk_read_bytes": 0,
        "disk_write_bytes": 7, "avg_disk_write_bps": 0.7, "peak_disk_write_bps": 1.0,
        "avg_net_bps": 1.0, "peak_net_bps": 2.0,
    })


def test_metrics_endpoints(tmp_path):
    app = _app(tmp_path)
    client = TestClient(app)
    _seed(app.state.metrics())

    latest = client.get("/api/v1/metrics/repository").json()
    assert latest[0]["repository"] == "default" and latest[0]["free_bytes"] == 900

    repo = client.get("/api/v1/metrics/repository/default").json()
    assert [s["total_bytes"] for s in repo["samples"]] == [1000]

    vm = client.get("/api/v1/metrics/repository/vms/u1").json()
    assert [s["used_bytes"] for s in vm["samples"]] == [100, 150]

    # since filter drops the earlier point.
    vm_since = client.get(
        "/api/v1/metrics/repository/vms/u1", params={"since": _T1}
    ).json()
    assert [s["used_bytes"] for s in vm_since["samples"]] == [150]

    backups = client.get("/api/v1/metrics/backups/u1").json()
    assert backups["samples"][0]["disk_write_bytes"] == 7

    recent = client.get("/api/v1/metrics/backups?limit=20").json()
    assert recent["samples"][0]["job_id"] == "j1"

    job = client.get("/api/v1/metrics/jobs/j1").json()
    assert job["block_io"] is True and job["fstype"] == "ext4"
    assert len(job["samples"]) == 1 and job["summary"]["net_in_bytes"] == 9

    window = client.get("/api/v1/metrics/throughput").json()
    assert len(window["samples"]) == 1

    app.state.metrics().record_host([
        {"ts": _T0, "cpu_percent": 20.0, "mem_used_bytes": 100, "mem_total_bytes": 400},
    ])
    host = client.get("/api/v1/metrics/host").json()
    assert host["samples"][0]["cpu_percent"] == 20.0


def test_unknown_job_is_404(tmp_path):
    app = _app(tmp_path)
    assert TestClient(app).get("/api/v1/metrics/jobs/nope").status_code == 404


def test_metrics_disabled_returns_503(tmp_path):
    app = _app(tmp_path, metrics_enabled=False)
    assert TestClient(app).get("/api/v1/metrics/repository").status_code == 503


# ---- new endpoints: prometheus, host detail, chains, forecast, success, vms --


def _seed_extended(store):
    _seed(store)
    store.record_repository([
        {"ts": _T1, "repository": "default", "uuid": None, "used_bytes": 200,
         "total_bytes": 1000, "free_bytes": 800},
    ])
    store.upsert_last_backup({
        "uuid": "u1", "cluster": "c1", "name": "vm1",
        "last_backup_at": _T1, "last_backup_status": "succeeded",
        "last_backup_level": "full", "last_backup_job_id": "j1",
    })
    store.upsert_last_verify({
        "uuid": "u1", "cluster": "c1", "name": "vm1",
        "last_verify_at": _T1, "last_verify_status": "succeeded",
        "last_verify_job_id": "j1",
    })
    store.upsert_chain_walk([{
        "repository": "default", "uuid": "u1", "rotation": "20260101_000000",
        "chain": "20260101_000000", "mtime": 1.0, "size_bytes": 100, "points": 2,
        "restore_points": ["virtnbdbackup.0"], "disks": ["vda"], "modified": _T0,
    }])
    store.upsert_chain_sizes({
        "repository": "default", "uuid": "u1", "rotation": "20260101_000000",
        "chain": "20260101_000000", "logical_bytes": 300, "stored_bytes": 100,
        "compression_ratio": 3.0, "computed_at": _T1,
    })
    store.record_host([{
        "ts": _T1, "cpu_percent": 15.0, "mem_used_bytes": 100,
        "mem_total_bytes": 400, "load1": 0.5, "core_percents": "[10.0, 20.0]",
    }])
    store.record_host_detail(
        [{"ts": _T1, "device": "sda", "read_bytes": 1, "write_bytes": 2,
          "reads": 1, "writes": 1, "read_time_ms": 0, "write_time_ms": 0,
          "io_time_ms": 0, "weighted_io_time_ms": 0, "in_flight": 0}],
        [{"ts": _T1, "iface": "eth0", "rx_bytes": 3, "tx_bytes": 4,
          "rx_packets": 1, "tx_packets": 1, "rx_errs": 0, "tx_errs": 0,
          "rx_drop": 0, "tx_drop": 0}],
        [{"ts": _T1, "mount": "/", "total_bytes": 10, "used_bytes": 5,
          "free_bytes": 5, "inodes_total": 10, "inodes_free": 9}],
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
    assert 'nc_backup_vm_last_backup_success{uuid="u1"} 1' in body
    assert 'nc_backup_vm_last_verify_success{uuid="u1"} 1' in body
    assert 'nc_backup_vm_compression_ratio{uuid="u1",repository="default"} 3.0' in body
    assert 'nc_backup_vm_restore_points{uuid="u1",repository="default"} 2' in body
    assert "nc_backup_host_cpu_percent 15.0" in body
    assert 'nc_backup_host_core_percent{core="1"} 20.0' in body
    assert 'nc_backup_host_disk_written_bytes_total{device="sda"} 2' in body
    assert 'nc_backup_host_fs_used_bytes{mount="/"} 5' in body
    assert "nc_backup_jobs_running 0" in body
    # Every HELP has a TYPE (loose format sanity, no stray label chars).
    helps = [l.split()[2] for l in body.splitlines() if l.startswith("# HELP")]
    types = [l.split()[2] for l in body.splitlines() if l.startswith("# TYPE")]
    assert helps == types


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
    assert client.get("/api/v1/metrics/host/disks",
                      params={"device": "none"}).json()["samples"] == []
    nets = client.get("/api/v1/metrics/host/nets").json()
    assert nets["samples"][0]["iface"] == "eth0"
    fs = client.get("/api/v1/metrics/host/fs").json()
    assert fs["samples"][0]["mount"] == "/"

    chains = client.get("/api/v1/metrics/chains/u1").json()
    assert chains["chains"][0]["restore_points"] == ["virtnbdbackup.0"]
    assert chains["chains"][0]["compression_ratio"] == 3.0

    success = client.get("/api/v1/metrics/success").json()
    assert success["window"] == 20
    assert "rates" in success and "counts" in success

    vm = client.get("/api/v1/metrics/vms/u1").json()
    assert vm["state"]["last_backup_status"] == "succeeded"
    assert vm["chains"][0]["compression_ratio"] == 3.0


def test_forecast_endpoint(tmp_path):
    import datetime

    app = _app(tmp_path)
    client = TestClient(app)
    store = app.state.metrics()
    now = datetime.datetime.now(datetime.UTC)
    day = datetime.timedelta(days=1)
    store.record_repository([
        {"ts": (now - 2 * day).isoformat(), "repository": "default", "uuid": None,
         "used_bytes": 100, "total_bytes": 1000, "free_bytes": 900},
        {"ts": now.isoformat(), "repository": "default", "uuid": None,
         "used_bytes": 300, "total_bytes": 1000, "free_bytes": 700},
    ])
    f = client.get("/api/v1/metrics/repository/default/forecast").json()
    assert round(f["growth_bytes_per_day"]) == 100
    assert round(f["days_until_full"]) == 7
    empty = client.get("/api/v1/metrics/repository/nothing/forecast").json()
    assert empty["days_until_full"] is None
