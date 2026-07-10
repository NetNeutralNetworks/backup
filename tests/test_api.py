import pathlib
import time

from fastapi.testclient import TestClient

from nc_backup.api import create_app
from nc_backup.config import AppConfig, load_config


def test_health():
    client = TestClient(create_app())
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_status_defaults():
    client = TestClient(create_app())
    data = client.get("/api/v1/status").json()
    assert data["service"] == "nc-backup"
    assert "version" in data
    assert data["config_loaded"] is False
    assert data["backup_dir"] is None
    assert data["scheduler"] == {"enabled": True, "running": False, "next_runs": {}}
    # Single transport: HTTPS with mandatory mTLS.
    assert data["listeners"]["mtls"] is True
    assert data["listeners"]["https"] == {"host": "localhost", "port": 8443}
    assert data["listeners"]["admin_cn"] == "nc-backup-admin"


def test_status_shows_scheduler_running(tmp_path):
    cfg = AppConfig(
        backup={"dir": str(tmp_path / "b")},
        clusters=[
            {
                "name": "c1",
                "hypervisors": [{"name": "hv1", "fqdn": "h"}],
                "vms": [{"uuid": "u-1", "type": "copy", "schedule": "0 0 * * *"}],
            }
        ],
    )
    with TestClient(create_app(config=cfg, config_path=tmp_path / "config.yaml")) as c:
        s = c.get("/api/v1/status").json()["scheduler"]
        assert s["enabled"] is True and s["running"] is True
        assert "u-1" in s["next_runs"]


def test_status_reports_config():
    app = create_app(
        config=AppConfig(backup={"dir": "/mnt/backup"}),
        config_path=pathlib.Path("/etc/ncubed/backup/config.yaml"),
        config_loaded=True,
    )
    data = TestClient(app).get("/api/v1/status").json()
    assert data["config_loaded"] is True
    assert data["backup_dir"] == "/mnt/backup"  # flat status summary key
    assert data["config_file"] == "/etc/ncubed/backup/config.yaml"


def test_get_config_redacts_secrets():
    app = create_app(
        config=AppConfig(
            backup={"dir": "/b"},
            notifications={
                "enabled": True,
                "provider": {
                    "type": "jira_service_management",
                    "api_key": "super-secret",
                },
            },
        )
    )
    data = TestClient(app).get("/api/v1/config").json()
    assert data["notifications"]["provider"]["api_key"] == "***"
    assert data["backup"]["dir"] == "/b"


def test_put_config_persists_and_reloads(tmp_path):
    cfg_path = tmp_path / "config.yaml"
    app = create_app(config=AppConfig(), config_path=cfg_path)
    client = TestClient(app)

    new = {
        "backup": {"dir": "/data/backups"},
        "clusters": [
            {
                "name": "c1",
                "hypervisors": [{"name": "hv1", "fqdn": "hv1.example.com"}],
                "vms": [{"uuid": "u-1", "schedule": "0 0 * * *"}],
            }
        ],
    }
    resp = client.put("/api/v1/config", json=new)
    assert resp.status_code == 200
    assert resp.json()["backup"]["dir"] == "/data/backups"

    # Written to disk and reloadable.
    assert cfg_path.exists()
    reloaded = load_config(cfg_path)
    assert str(reloaded.backup.dir) == "/data/backups"
    assert reloaded.clusters[0].vms[0].uuid == "u-1"

    # Reflected on subsequent GET.
    assert client.get("/api/v1/config").json()["backup"]["dir"] == "/data/backups"


def test_put_config_rejects_invalid(tmp_path):
    app = create_app(config=AppConfig(), config_path=tmp_path / "config.yaml")
    resp = TestClient(app).put("/api/v1/config", json={"unknown_field": 1})
    assert resp.status_code == 422


def test_put_config_without_path_is_400():
    app = create_app(config=AppConfig(), config_path=None)
    resp = TestClient(app).put("/api/v1/config", json={"backup": {"dir": "/x"}})
    assert resp.status_code == 400


def test_get_config_section():
    app = create_app(config=AppConfig(backup={"dir": "/b"}))
    resp = TestClient(app).get("/api/v1/config/backup")
    assert resp.status_code == 200
    assert resp.json()["dir"] == "/b"


def test_get_config_section_unknown_is_404():
    resp = TestClient(create_app()).get("/api/v1/config/bogus")
    assert resp.status_code == 404


def test_put_config_section_full_write_preserves_others(tmp_path):
    cfg_path = tmp_path / "config.yaml"
    app = create_app(
        config=AppConfig(
            notifications={
                "enabled": True,
                "provider": {"type": "jira_service_management", "api_key": "keepme"},
            }
        ),
        config_path=cfg_path,
    )
    client = TestClient(app)

    # Replace only the `backup` section.
    resp = client.put(
        "/api/v1/config/backup",
        json={"dir": "/data", "retention": {"count": 3, "unit": "weeks"}},
    )
    assert resp.status_code == 200
    assert resp.json()["dir"] == "/data"

    reloaded = load_config(cfg_path)
    assert str(reloaded.backup.dir) == "/data"
    assert reloaded.backup.retention.unit == "weeks"
    # The untouched notifications secret is preserved on disk.
    assert reloaded.notifications.provider.api_key == "keepme"


def test_put_config_section_clusters_list(tmp_path):
    app = create_app(config=AppConfig(), config_path=tmp_path / "c.yaml")
    resp = TestClient(app).put(
        "/api/v1/config/clusters",
        json=[{"name": "c1", "vms": [{"uuid": "u-1"}]}],
    )
    assert resp.status_code == 200
    assert resp.json()[0]["name"] == "c1"


def test_put_config_section_notifications_redacts(tmp_path):
    app = create_app(config=AppConfig(), config_path=tmp_path / "c.yaml")
    resp = TestClient(app).put(
        "/api/v1/config/notifications",
        json={
            "enabled": True,
            "provider": {"type": "jira_service_management", "api_key": "s3cret"},
        },
    )
    assert resp.status_code == 200
    assert resp.json()["provider"]["api_key"] == "***"


def test_put_config_section_invalid_is_422(tmp_path):
    app = create_app(config=AppConfig(), config_path=tmp_path / "c.yaml")
    resp = TestClient(app).put("/api/v1/config/backup", json={"unknown": 1})
    assert resp.status_code == 422


def test_put_config_section_unknown_is_404(tmp_path):
    app = create_app(config=AppConfig(), config_path=tmp_path / "c.yaml")
    resp = TestClient(app).put("/api/v1/config/bogus", json={})
    assert resp.status_code == 404


# ---- clusters / hypervisors / VMs CRUD ------------------------------------


def _crud_client(tmp_path):
    cfg = tmp_path / "config.yaml"
    return TestClient(create_app(config=AppConfig(), config_path=cfg)), cfg


def test_cluster_crud_and_persistence(tmp_path):
    client, cfg = _crud_client(tmp_path)

    assert client.post("/api/v1/clusters", json={"name": "c1"}).status_code == 201
    assert [c["name"] for c in client.get("/api/v1/clusters").json()] == ["c1"]
    assert client.get("/api/v1/clusters/c1").status_code == 200

    # replace (name must match URL)
    assert client.put("/api/v1/clusters/c1", json={"name": "other"}).status_code == 400
    assert client.put("/api/v1/clusters/c1", json={"name": "c1"}).status_code == 200

    assert client.delete("/api/v1/clusters/c1").status_code == 204
    assert client.get("/api/v1/clusters/c1").status_code == 404

    # persisted to disk
    assert load_config(cfg).clusters == []


def test_cluster_duplicate_is_409(tmp_path):
    client, _ = _crud_client(tmp_path)
    client.post("/api/v1/clusters", json={"name": "c1"})
    assert client.post("/api/v1/clusters", json={"name": "c1"}).status_code == 409


def test_hypervisor_crud_and_missing_parent(tmp_path):
    client, _ = _crud_client(tmp_path)
    client.post("/api/v1/clusters", json={"name": "c1"})

    assert (
        client.post(
            "/api/v1/clusters/c1/hypervisors", json={"name": "hv1", "fqdn": "hv1.x"}
        ).status_code
        == 201
    )
    assert (
        client.post(
            "/api/v1/clusters/c1/hypervisors", json={"name": "hv1", "fqdn": "y"}
        ).status_code
        == 409
    )
    assert client.get("/api/v1/clusters/c1/hypervisors/hv1").status_code == 200
    assert client.delete("/api/v1/clusters/c1/hypervisors/hv1").status_code == 204
    # missing parent cluster
    assert client.get("/api/v1/clusters/nope/hypervisors").status_code == 404


def test_vm_uuid_globally_unique(tmp_path):
    client, _ = _crud_client(tmp_path)
    client.post("/api/v1/clusters", json={"name": "c1"})
    client.post("/api/v1/clusters", json={"name": "c2"})

    assert (
        client.post("/api/v1/clusters/c1/vms", json={"uuid": "u-1"}).status_code == 201
    )
    # same uuid in a different cluster is rejected
    assert (
        client.post("/api/v1/clusters/c2/vms", json={"uuid": "u-1"}).status_code == 409
    )


def test_vm_update_and_delete(tmp_path):
    client, _ = _crud_client(tmp_path)
    client.post("/api/v1/clusters", json={"name": "c1"})
    client.post("/api/v1/clusters/c1/vms", json={"uuid": "u-1", "type": "auto"})

    assert (
        client.put("/api/v1/clusters/c1/vms/other", json={"uuid": "other"}).status_code
        == 404
    )
    assert (
        client.put("/api/v1/clusters/c1/vms/u-1", json={"uuid": "x"}).status_code == 400
    )
    ok = client.put("/api/v1/clusters/c1/vms/u-1", json={"uuid": "u-1", "type": "copy"})
    assert ok.status_code == 200 and ok.json()["type"] == "copy"
    assert client.delete("/api/v1/clusters/c1/vms/u-1").status_code == 204


# ---- backups & jobs (step 4) ----------------------------------------------


def _stub(tmp_path, body: str) -> str:
    script = tmp_path / "vnb"
    script.write_text("#!/bin/bash\n" + body)
    script.chmod(0o755)
    return str(script)


def _fake_locate(hypervisors, uuid, virsh_command="virsh", *, runner=None, record=None):
    from nc_backup.discovery import DomainLocation

    return DomainLocation(hypervisor=hypervisors[0], name=uuid, state="shut off")


def _backup_client(tmp_path, command: str, monkeypatch) -> TestClient:
    # No real libvirt in tests — resolve to the first hypervisor.
    import nc_backup.discovery as discovery

    monkeypatch.setattr(discovery, "locate", _fake_locate)
    cfg = AppConfig(
        backup={"dir": str(tmp_path / "b")},
        runner={"backup_command": command},
        clusters=[
            {
                "name": "c1",
                "hypervisors": [{"name": "hv1", "fqdn": "hv1.example.com"}],
                "vms": [{"uuid": "u-1", "type": "copy"}],
            }
        ],
    )
    return TestClient(create_app(config=cfg, config_path=tmp_path / "config.yaml"))


def _wait(client, job_id, tries=100) -> str:
    for _ in range(tries):
        status = client.get(f"/api/v1/jobs/{job_id}").json()["status"]
        if status in ("succeeded", "failed", "cancelled"):
            return status
        time.sleep(0.05)
    return status


def test_backup_runs_and_streams(tmp_path, monkeypatch):
    with _backup_client(
        tmp_path, _stub(tmp_path, "echo hello\necho world\nexit 0\n"), monkeypatch
    ) as c:
        resp = c.post("/api/v1/vms/u-1/backup")
        assert resp.status_code == 202
        job_id = resp.json()["id"]
        assert _wait(c, job_id) == "succeeded"

        text = c.get(f"/api/v1/jobs/{job_id}/stream").text
        assert '"type": "line", "data": "hello"' in text
        assert '"type": "status", "data": "succeeded"' in text
        assert len(c.get("/api/v1/jobs").json()) == 1


def test_backup_unknown_vm_404(tmp_path, monkeypatch):
    with _backup_client(tmp_path, _stub(tmp_path, "exit 0\n"), monkeypatch) as c:
        assert c.post("/api/v1/vms/nope/backup").status_code == 404


def test_backup_requires_backup_dir(tmp_path, monkeypatch):
    import nc_backup.discovery as discovery

    monkeypatch.setattr(discovery, "locate", _fake_locate)
    cfg = AppConfig(
        clusters=[
            {
                "name": "c1",
                "hypervisors": [{"name": "h", "fqdn": "h"}],
                "vms": [{"uuid": "u-1"}],
            }
        ]
    )
    with TestClient(create_app(config=cfg, config_path=tmp_path / "c.yaml")) as c:
        assert c.post("/api/v1/vms/u-1/backup").status_code == 400


def test_manual_level_override_reaches_command(tmp_path, monkeypatch):
    args_file = tmp_path / "args.txt"
    stub = _stub(tmp_path, f'echo "$@" > {args_file}\nexit 0\n')
    with _backup_client(tmp_path, stub, monkeypatch) as c:
        job_id = c.post("/api/v1/vms/u-1/backup", json={"level": "full"}).json()["id"]
        assert _wait(c, job_id) == "succeeded"
    assert "--level full" in args_file.read_text()


def test_one_job_per_vm_and_cancel(tmp_path, monkeypatch):
    slow = _stub(tmp_path, "for i in $(seq 1 200); do sleep 0.1; done\n")
    with _backup_client(tmp_path, slow, monkeypatch) as c:
        job_id = c.post("/api/v1/vms/u-1/backup").json()["id"]
        for _ in range(100):  # wait until running
            if c.get(f"/api/v1/jobs/{job_id}").json()["status"] == "running":
                break
            time.sleep(0.05)

        dup = c.post("/api/v1/vms/u-1/backup")
        assert dup.status_code == 409
        assert dup.json()["detail"]["running_job"] == job_id

        assert c.post(f"/api/v1/jobs/{job_id}/cancel").status_code == 202
        assert _wait(c, job_id) == "cancelled"

        # uuid is freed, so a new backup is accepted
        again = c.post("/api/v1/vms/u-1/backup")
        assert again.status_code == 202
        c.post(f"/api/v1/jobs/{again.json()['id']}/cancel")


def test_cancel_unknown_job_404(tmp_path, monkeypatch):
    with _backup_client(tmp_path, _stub(tmp_path, "exit 0\n"), monkeypatch) as c:
        assert c.post("/api/v1/jobs/nope/cancel").status_code == 404


def test_job_history_persists_across_restart(tmp_path, monkeypatch):
    stub = _stub(tmp_path, "echo hi\nexit 0\n")
    with _backup_client(tmp_path, stub, monkeypatch) as c:
        job_id = c.post("/api/v1/vms/u-1/backup").json()["id"]
        assert _wait(c, job_id) == "succeeded"

    # A fresh app on the same backup dir reads the same SQLite history.
    cfg = AppConfig(
        backup={"dir": str(tmp_path / "b")},
        runner={"backup_command": stub},
        clusters=[
            {
                "name": "c1",
                "hypervisors": [{"name": "hv1", "fqdn": "h"}],
                "vms": [{"uuid": "u-1", "type": "copy"}],
            }
        ],
    )
    with TestClient(create_app(config=cfg, config_path=tmp_path / "config.yaml")) as c2:
        jobs = c2.get("/api/v1/jobs").json()
        assert any(j["id"] == job_id and j["status"] == "succeeded" for j in jobs)
        vm_jobs = c2.get("/api/v1/vms/u-1/jobs").json()
        assert [j["id"] for j in vm_jobs] == [job_id]


def test_job_log_endpoint(tmp_path, monkeypatch):
    stub = _stub(tmp_path, "echo first\necho second\nexit 0\n")
    with _backup_client(tmp_path, stub, monkeypatch) as c:
        job_id = c.post("/api/v1/vms/u-1/backup").json()["id"]
        assert _wait(c, job_id) == "succeeded"
        log = c.get(f"/api/v1/jobs/{job_id}/log").text
        assert "first" in log and "second" in log
        assert c.get("/api/v1/jobs/nope/log").status_code == 404


# ---- catalog / storage / restore (step 7) ---------------------------------


def _seed_chain(backup_dir, uuid, rotation, chain):
    d = pathlib.Path(backup_dir) / uuid / rotation / chain
    d.mkdir(parents=True)
    (d / "vda.full.data").write_bytes(b"x" * 20)
    (d / "vmconfig.full.xml").write_text("<domain/>")
    return d


def _catalog_app(tmp_path, restore_cmd="true"):
    cfg = AppConfig(
        backup={"dir": str(tmp_path / "b")},
        runner={"restore_command": restore_cmd},
        clusters=[
            {
                "name": "c1",
                "hypervisors": [{"name": "hv1", "fqdn": "h"}],
                "vms": [{"uuid": "u-1", "type": "copy"}],
            }
        ],
    )
    return create_app(config=cfg, config_path=tmp_path / "config.yaml")


def test_backups_list_and_detail(tmp_path):
    app = _catalog_app(tmp_path, restore_cmd=_stub(tmp_path, "echo DUMP\nexit 0\n"))
    _seed_chain(tmp_path / "b", "u-1", "20240701_000000", "20240701_000000")
    c = TestClient(app)
    chains = c.get("/api/v1/vms/u-1/backups").json()
    assert len(chains) == 1 and chains[0]["rotation"] == "20240701_000000"
    detail = c.get("/api/v1/vms/u-1/backups/20240701_000000/20240701_000000").json()
    assert any(f["name"] == "vda.full.data" for f in detail["files"])
    assert "DUMP" in (detail["dump"] or "")
    assert c.get("/api/v1/vms/u-1/backups/x/y").status_code == 404


def test_backup_delete_requires_force_and_no_running_job(tmp_path, monkeypatch):
    app = _catalog_app(tmp_path)
    _seed_chain(tmp_path / "b", "u-1", "r", "c")
    c = TestClient(app)
    assert c.delete("/api/v1/vms/u-1/backups/r/c").status_code == 409  # no ?force
    monkeypatch.setattr(app.state.jobs, "is_active", lambda uuid: True)
    assert c.delete("/api/v1/vms/u-1/backups/r/c?force=true").status_code == 409  # busy
    monkeypatch.setattr(app.state.jobs, "is_active", lambda uuid: False)
    assert c.delete("/api/v1/vms/u-1/backups/r/c?force=true").status_code == 204
    assert c.delete("/api/v1/vms/u-1/backups/r/c?force=true").status_code == 404  # gone


def test_storage_endpoints(tmp_path):
    app = _catalog_app(tmp_path)
    _seed_chain(tmp_path / "b", "u-1", "r", "c")
    c = TestClient(app)
    assert c.get("/api/v1/storage").json()["total_bytes"] > 0
    vm = c.get("/api/v1/vms/u-1/storage").json()
    assert vm["uuid"] == "u-1" and vm["used_bytes"] > 0


def test_restore_runs(tmp_path):
    stub = _stub(tmp_path, "echo restoring\nexit 0\n")
    cfg = AppConfig(
        backup={"dir": str(tmp_path / "b")},
        runner={"restore_command": stub},
        clusters=[
            {
                "name": "c1",
                "hypervisors": [{"name": "hv1", "fqdn": "h"}],
                "vms": [{"uuid": "u-1", "type": "copy"}],
            }
        ],
    )
    _seed_chain(tmp_path / "b", "u-1", "r", "c")
    with TestClient(create_app(config=cfg, config_path=tmp_path / "config.yaml")) as c:
        resp = c.post(
            "/api/v1/vms/u-1/restore",
            json={
                "output_path": str(tmp_path / "out"),
                "rotation": "r",
                "chain": "c",
                "target_hypervisor": "hv1",
            },
        )
        assert resp.status_code == 202 and resp.json()["kind"] == "restore"
        assert _wait(c, resp.json()["id"]) == "succeeded"


def test_restore_unknown_vm_and_missing_output(tmp_path):
    c = TestClient(_catalog_app(tmp_path))
    assert (
        c.post("/api/v1/vms/nope/restore", json={"output_path": "/x"}).status_code
        == 404
    )
    assert c.post("/api/v1/vms/u-1/restore", json={}).status_code == 422


# ---- executed-command visibility ------------------------------------------


def test_job_records_and_exposes_commands(tmp_path, monkeypatch):
    stub = _stub(tmp_path, "echo hi\nexit 0\n")
    with _backup_client(tmp_path, stub, monkeypatch) as c:
        job_id = c.post("/api/v1/vms/u-1/backup").json()["id"]
        assert _wait(c, job_id) == "succeeded"
        commands = c.get(f"/api/v1/jobs/{job_id}").json()["commands"]
        assert any(cmd["phase"] == "backup" and stub in cmd["argv"] for cmd in commands)
        assert '"type": "command"' in c.get(f"/api/v1/jobs/{job_id}/stream").text


def test_expose_commands_false_hides_them(tmp_path, monkeypatch):
    import nc_backup.discovery as discovery

    monkeypatch.setattr(discovery, "locate", _fake_locate)
    stub = _stub(tmp_path, "echo hi\nexit 0\n")
    cfg = AppConfig(
        backup={"dir": str(tmp_path / "b")},
        runner={"backup_command": stub},
        api={"expose_commands": False},
        clusters=[
            {
                "name": "c1",
                "hypervisors": [{"name": "hv1", "fqdn": "h"}],
                "vms": [{"uuid": "u-1", "type": "copy"}],
            }
        ],
    )
    with TestClient(create_app(config=cfg, config_path=tmp_path / "config.yaml")) as c:
        job_id = c.post("/api/v1/vms/u-1/backup").json()["id"]
        assert _wait(c, job_id) == "succeeded"
        assert "commands" not in c.get(f"/api/v1/jobs/{job_id}").json()
        assert '"type": "command"' not in c.get(f"/api/v1/jobs/{job_id}/stream").text
