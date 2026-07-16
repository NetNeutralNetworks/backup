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
