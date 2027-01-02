import datetime
import json
import pathlib
import sqlite3
import time

import pytest
from fastapi.testclient import TestClient

from nc_backup.api import create_api_app
from nc_backup.config import AppConfig, load_api_config
from nc_backup.repository import catalog


def load_config(path):
    """The backup API persists into the `backup_server` section of its config
    file; load that subtree for assertions."""
    return load_api_config(path).backup_server


def test_health():
    client = TestClient(create_api_app())
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_status_defaults():
    client = TestClient(create_api_app())
    data = client.get("/api/v1/status").json()
    assert data["service"] == "nc-backup"
    assert "version" in data
    assert data["backup_dir"] is None
    assert data["scheduler"] == {"running": False, "next_runs": {}}
    # Single transport: HTTPS with mandatory mTLS.
    assert data["listeners"]["https"] == {"host": "localhost", "port": 8443}
    # In-process TestClient caller is a superuser (config.admin), so the fixed
    # client identities are reported.
    assert data["listeners"]["client_identities"] == {
        "admin": "nc-backup-admin",
        "gateway": "nc-backup-gateway",
        "metrics": "nc-backup-metrics",
    }


def test_status_shows_scheduler_running(tmp_path):
    cfg = AppConfig(
        repositories={
            "repositories": [{"name": "default", "dir": str(tmp_path / "b")}]
        },
        clusters=[
            {
                "name": "c1",
                "hypervisors": [{"name": "hv1", "fqdn": "h"}],
                "vms": [
                    {
                        "uuid": "a1a1a1a1-1111-1111-1111-111111111111",
                        "type": "copy",
                        "schedule": "0 0 * * *",
                    }
                ],
            }
        ],
    )
    with TestClient(
        create_api_app(config=cfg, config_path=tmp_path / "config.yaml")
    ) as c:
        s = c.get("/api/v1/status").json()["scheduler"]
        assert s["running"] is True
        assert "a1a1a1a1-1111-1111-1111-111111111111" in s["next_runs"]


def test_status_reports_config():
    app = create_api_app(
        config=AppConfig(
            repositories={"repositories": [{"name": "default", "dir": "/mnt/backup"}]}
        ),
        config_path=pathlib.Path("/etc/ncubed/nc-backup/config.yaml"),
    )
    data = TestClient(app).get("/api/v1/status").json()
    assert data["backup_dir"] == "/mnt/backup"  # flat status summary key
    assert data["config_file"] == "/etc/ncubed/nc-backup/config.yaml"


def test_put_config_persists_and_reloads(tmp_path):
    cfg_path = tmp_path / "config.yaml"
    app = create_api_app(config=AppConfig(), config_path=cfg_path)
    client = TestClient(app)

    # A full write of the config block.
    new = client.get("/api/v1/config").json()
    new["api"]["port"] = 9000
    new["backup"]["min_free_percent"] = 5
    resp = client.put("/api/v1/config", json=new)
    assert resp.status_code == 200
    assert resp.json()["api"]["port"] == 9000

    # Written to disk and reloadable.
    assert cfg_path.exists()
    reloaded = load_config(cfg_path)
    assert reloaded.config.api.port == 9000
    assert reloaded.config.backup.min_free_percent == 5

    # Reflected on subsequent GET.
    assert client.get("/api/v1/config").json()["api"]["port"] == 9000


def test_config_write_records_an_audit_row(tmp_path):
    # An in-process caller is a superuser; a config write should leave an audit
    # trail readable via /audit (audit.read, held by the superuser).
    cfg = AppConfig()
    app = create_api_app(config=cfg, config_path=tmp_path / "config.yaml")
    client = TestClient(app)
    assert (
        client.patch("/api/v1/config", json={"api": {"port": 9001}}).status_code == 200
    )
    rows = client.get("/api/v1/audit").json()["audit"]
    row = next(
        r
        for r in rows
        if r["action"] == "config.write" and r["mechanism"] == "in-process"
    )
    # detail names the changed field paths (never values — no secret leakage)
    assert row["detail"] == "api.port"
    # category filters server-side on the action's dotted prefix
    assert client.get("/api/v1/audit?category=config").json()["audit"] == [row]
    none = {"audit": [], "next_cursor": None}
    assert client.get("/api/v1/audit?category=catalog").json() == none


def test_every_error_has_one_shape(tmp_path):
    app = _catalog_app(tmp_path)
    uuid = app.state.config.clusters[0].vms[0].uuid
    client = TestClient(app)
    app.state.jobs._claim_vm(uuid, "j1")
    for method, path, body, status, code in (
        ("GET", "/api/v1/clusters/nope", None, 404, "not_found"),
        ("GET", "/api/v1/nope", None, 404, "not_found"),  # no such route
        ("PUT", "/api/v1/orphans", None, 405, "method_not_allowed"),
        ("POST", "/api/v1/clusters", {"name": "c1"}, 409, "conflict"),
        ("POST", f"/api/v1/vms/{uuid}/backup", {"levle": "full"}, 422, "validation"),
        ("PATCH", "/api/v1/clusters/c1", {"vms": [{"uuid": "x"}]}, 422, "validation"),
        ("POST", f"/api/v1/vms/{uuid}/backup", None, 409, "vm_busy"),
        ("DELETE", "/api/v1/mounts/nope", None, 404, "not_found"),
        # A rule a route checks itself, and what is no cursor.
        ("POST", "/api/v1/clusters/c1/vms", [], 422, "validation"),
        *(
            ("GET", f"/api/v1/{path}?cursor={cursor}", None, 422, "validation")
            for path in ("jobs", "metrics/backups")
            for cursor in ("abc", "a|b", "2026-99-99|foo", "|x", "2026-01-01T00:00:00|")
        ),
        ("GET", "/api/v1/jobs?cursor=2026-01-01T00:00:00|a|b", None, 422, "validation"),
        ("GET", "/api/v1/metrics/backups?kind=nope", None, 422, "validation"),
        ("GET", f"/api/v1/audit?cursor={10**21}", None, 422, "validation"),
        ("GET", "/api/v1/audit?since=1900000000", None, 422, "validation"),
    ):
        detail = client.request(method, path, json=body).json()["detail"]
        assert (detail["code"], bool(detail["message"])) == (code, True), path
        if code == "validation":
            assert detail["errors"] and set(detail["errors"][0]) == {"loc", "msg"}
        assert ("running_job" in detail) == (code == "vm_busy")
        assert client.request(method, path, json=body).status_code == status


def test_a_failure_of_the_server_says_nothing_of_it(tmp_path, monkeypatch):
    app = _catalog_app(tmp_path)

    def broken(*args, **kwargs):
        raise sqlite3.OperationalError("disk I/O error at /secret/path")

    monkeypatch.setattr(app.state.jobs, "history", broken)
    response = TestClient(app, raise_server_exceptions=False).get("/api/v1/jobs")
    assert response.status_code == 500
    assert response.json() == {
        "detail": {"code": "internal", "message": "internal server error"}
    }


def test_history_is_paged_by_cursor_and_bounded_by_time(tmp_path):
    app = create_api_app(config=AppConfig(), config_path=tmp_path / "config.yaml")
    client = TestClient(app)
    for i in range(5):
        app.state.jobs.record_audit("alice", "test", "x.y", f"t{i}", None)
    seen, cursor = [], None
    while True:
        params = {"limit": 2, **({"cursor": cursor} if cursor else {})}
        page = client.get("/api/v1/audit", params=params).json()
        seen += [r["target"] for r in page["audit"]]
        cursor = page["next_cursor"]
        if cursor is None:
            break
    assert seen == ["t4", "t3", "t2", "t1", "t0"]
    assert client.get("/api/v1/audit?cursor=x").status_code == 422

    # A bound is a time, however it is written; text that is none is refused.
    ts = client.get("/api/v1/audit?limit=1").json()["audit"][0]["ts"]
    zulu = ts.replace("+00:00", "Z")
    offset = datetime.datetime.fromisoformat(ts).astimezone(
        datetime.timezone(datetime.timedelta(hours=2))
    )
    for bound in (ts, zulu, offset.isoformat()):
        rows = client.get("/api/v1/audit", params={"since": bound}).json()["audit"]
        assert [r["target"] for r in rows] == ["t4"], bound
        rows = client.get("/api/v1/audit", params={"until": bound}).json()["audit"]
        assert len(rows) == 5, bound
    for path in ("/api/v1/audit", "/api/v1/jobs", "/api/v1/metrics/backups"):
        for bound in ("since", "until"):
            r = client.get(path, params={bound: "yesterday"})
            assert r.status_code == 422, (path, bound)


def test_inventory_mutations_are_audited(tmp_path):
    # Cluster/hypervisor/VM and repository writes all leave an `inventory.*`
    # audit row, filterable under the single `inventory` category.
    cfg = AppConfig()
    app = create_api_app(config=cfg, config_path=tmp_path / "config.yaml")
    client = TestClient(app)
    assert client.post("/api/v1/clusters", json={"name": "c1"}).status_code == 201
    assert (
        client.post(
            "/api/v1/clusters/c1/hypervisors",
            json={"name": "hv1", "fqdn": "hv1.example"},
        ).status_code
        == 201
    )
    assert (
        client.post(
            "/api/v1/repositories",
            json={"name": "r1", "dir": str(tmp_path / "r1")},
        ).status_code
        == 201
    )
    # Deleting a hypervisor must also be audited (previously silent).
    assert client.delete("/api/v1/clusters/c1/hypervisors/hv1").status_code == 204
    actions = [r["action"] for r in client.get("/api/v1/audit").json()["audit"]]
    assert "inventory.cluster.add" in actions
    assert "inventory.hypervisor.add" in actions
    assert "inventory.hypervisor.delete" in actions
    assert "inventory.repository.add" in actions
    cats = {
        r["action"]
        for r in client.get("/api/v1/audit?category=inventory").json()["audit"]
    }
    assert cats == {
        "inventory.cluster.add",
        "inventory.hypervisor.add",
        "inventory.hypervisor.delete",
        "inventory.repository.add",
    }


def test_put_config_rejects_invalid(tmp_path):
    app = create_api_app(config=AppConfig(), config_path=tmp_path / "config.yaml")
    resp = TestClient(app).put("/api/v1/config", json={"unknown_field": 1})
    assert resp.status_code == 422


def test_put_config_without_path_is_400():
    app = create_api_app(config=AppConfig(), config_path=None)
    resp = TestClient(app).put("/api/v1/config", json={"api": {"port": 9000}})
    assert resp.status_code == 400


def test_get_config_section():
    app = create_api_app(config=AppConfig(config={"api": {"port": 9443}}))
    resp = TestClient(app).get("/api/v1/config/api")
    assert resp.status_code == 200
    assert resp.json()["port"] == 9443


def test_get_config_section_unknown_is_404():
    resp = TestClient(create_api_app()).get("/api/v1/config/bogus")
    assert resp.status_code == 404


def test_put_config_section_full_write_preserves_others(tmp_path):
    cfg_path = tmp_path / "config.yaml"
    app = create_api_app(
        config=AppConfig(
            config={
                "notifications": {
                    "enabled": True,
                    "provider": {
                        "type": "jira_service_management",
                        "api_key": "keepme",
                    },
                }
            }
        ),
        config_path=cfg_path,
    )
    client = TestClient(app)

    # Replace only the `backup` section.
    resp = client.put(
        "/api/v1/config/backup",
        json={"retention": {"count": 3, "unit": "weeks"}, "min_free_percent": 5},
    )
    assert resp.status_code == 200
    assert resp.json()["min_free_percent"] == 5

    reloaded = load_config(cfg_path)
    assert reloaded.config.backup.retention.unit == "weeks"
    # The untouched notifications secret is preserved on disk.
    assert reloaded.config.notifications.provider.api_key == "keepme"


def _app_with_secret(tmp_path, key="SUPER-SECRET"):
    cfg_path = tmp_path / "config.yaml"
    app = create_api_app(
        config=AppConfig(
            repositories={"repositories": [{"name": "default", "dir": "/mnt/backup"}]},
            config={
                "notifications": {
                    "enabled": True,
                    "provider": {"type": "jira_service_management", "api_key": key},
                },
            },
        ),
        config_path=cfg_path,
    )
    return TestClient(app), cfg_path


def test_patch_config_sets_new_secret(tmp_path):
    client, cfg_path = _app_with_secret(tmp_path)
    resp = client.patch(
        "/api/v1/config", json={"notifications": {"provider": {"api_key": "NEW-KEY"}}}
    )
    assert resp.status_code == 200
    assert load_config(cfg_path).config.notifications.provider.api_key == "NEW-KEY"


def test_patch_config_merges_without_dropping_siblings(tmp_path):
    client, cfg_path = _app_with_secret(tmp_path)
    # Patch only `enabled` inside notifications; provider must survive the merge.
    resp = client.patch("/api/v1/config", json={"notifications": {"enabled": False}})
    assert resp.status_code == 200
    nf = load_config(cfg_path).config.notifications
    assert nf.enabled is False
    assert nf.provider is not None and nf.provider.api_key == "SUPER-SECRET"


def test_patch_config_null_removes_field(tmp_path):
    client, cfg_path = _app_with_secret(tmp_path)
    # notifications.enabled defaults to False; provider defaults to None.
    resp = client.patch("/api/v1/config", json={"notifications": None})
    assert resp.status_code == 200
    nf = load_config(cfg_path).config.notifications
    assert nf.enabled is False and nf.provider is None


def test_patch_config_section_merges(tmp_path):
    client, cfg_path = _app_with_secret(tmp_path)
    resp = client.patch("/api/v1/config/notifications", json={"enabled": False})
    assert resp.status_code == 200
    nf = load_config(cfg_path).config.notifications
    assert nf.enabled is False and nf.provider.api_key == "SUPER-SECRET"


def test_put_config_rejects_redaction_mask(tmp_path):
    client, cfg_path = _app_with_secret(tmp_path)
    # Echo the redacted GET body straight back: the masked secret must be refused,
    # never persisted as the literal placeholder.
    body = client.get("/api/v1/config").json()
    assert body["notifications"]["provider"]["api_key"] == "***"
    resp = client.put("/api/v1/config", json=body)
    assert resp.status_code == 422
    assert "api_key" in resp.text
    # Rejected before persisting: the served config still holds the secret.
    assert (
        client.get("/api/v1/config").json()["notifications"]["provider"]["api_key"]
        == "***"
    )


def test_patch_config_rejects_redaction_mask(tmp_path):
    client, cfg_path = _app_with_secret(tmp_path)
    resp = client.patch(
        "/api/v1/config", json={"notifications": {"provider": {"api_key": "***"}}}
    )
    assert resp.status_code == 422
    assert (
        client.get("/api/v1/config").json()["notifications"]["provider"]["api_key"]
        == "***"
    )


def test_put_config_section_notifications_redacts(tmp_path):
    app = create_api_app(config=AppConfig(), config_path=tmp_path / "c.yaml")
    resp = TestClient(app).put(
        "/api/v1/config/notifications",
        json={
            "enabled": True,
            "provider": {"type": "jira_service_management", "api_key": "s3cret"},
        },
    )
    assert resp.status_code == 200
    assert resp.json()["provider"]["api_key"] == "***"


def test_put_config_section_unknown_is_404(tmp_path):
    app = create_api_app(config=AppConfig(), config_path=tmp_path / "c.yaml")
    resp = TestClient(app).put("/api/v1/config/bogus", json={})
    assert resp.status_code == 404


# ---- 422 bodies never echo a stored secret ---------------------------------


def test_config_422_never_echoes_stored_secret(tmp_path):
    client, _ = _app_with_secret(tmp_path)
    # critical_threshold < warning_threshold fires a validator at the
    # `notifications` node; the input under validation holds the real key.
    resp = client.patch(
        "/api/v1/config/notifications",
        json={"warning_threshold": 5, "critical_threshold": 1},
    )
    assert resp.status_code == 422
    assert "SUPER-SECRET" not in resp.text
    # Where and why survive for the form.
    detail = resp.json()["detail"]
    assert detail["code"] == "validation" and detail["message"]
    assert set(detail["errors"][0]) == {"loc", "msg"}


def test_inventory_422_never_echoes_stored_secret(tmp_path):
    # The inventory entrance re-validates the whole AppConfig (a VM naming an
    # unknown repository fails at the top-level validator, whose input is the
    # entire config dump — secrets included).
    client, _ = _app_with_secret(tmp_path)
    assert client.post("/api/v1/clusters", json={"name": "c1"}).status_code == 201
    resp = client.post(
        "/api/v1/clusters/c1/vms",
        json={
            "uuid": "a1a1a1a1-1111-1111-1111-111111111111",
            "type": "copy",
            "repository": "nope",
        },
    )
    assert resp.status_code == 422
    assert "SUPER-SECRET" not in resp.text


# ---- POST /config/validate (dry run) -----------------------------------------


def test_validate_config_writes_and_audits_nothing(tmp_path):
    client, cfg_path = _app_with_secret(tmp_path)
    # Persist once so there is a file to compare byte-for-byte.
    assert (
        client.patch("/api/v1/config", json={"api": {"port": 9001}}).status_code == 200
    )
    before = cfg_path.read_bytes()
    resp = client.post(
        "/api/v1/config/validate", json={"system": {"job_retention_days": 7}}
    )
    assert resp.status_code == 200
    assert resp.json() == {"ok": True, "errors": []}
    # byte-identical file, unchanged live config, no audit row
    assert cfg_path.read_bytes() == before
    assert client.get("/api/v1/config").json()["system"]["job_retention_days"] != 7
    actions = [r["action"] for r in client.get("/api/v1/audit").json()["audit"]]
    assert "config.validate" not in actions and actions.count("config.write") == 1


def test_validate_config_reports_errors_without_input(tmp_path):
    client, _ = _app_with_secret(tmp_path)
    resp = client.post(
        "/api/v1/config/validate",
        json={"notifications": {"warning_threshold": 5, "critical_threshold": 1}},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is False
    assert body["errors"] and {"loc", "msg"} <= set(body["errors"][0])
    assert "SUPER-SECRET" not in resp.text


def test_validate_config_rejects_unknown_keys(tmp_path):
    client, _ = _app_with_secret(tmp_path)
    resp = client.post("/api/v1/config/validate", json={"bogus": 1})
    assert resp.status_code == 200 and resp.json()["ok"] is False


def test_validate_config_on_read_only_app_is_400():
    client = TestClient(create_api_app())  # no config_path
    resp = client.post("/api/v1/config/validate", json={})
    assert resp.status_code == 400


def test_large_responses_are_compressed(tmp_path):
    client, _ = _app_with_secret(tmp_path)
    assert client.get("/openapi.json").headers["content-encoding"] == "gzip"
    assert "content-encoding" not in client.get("/health").headers  # small


# ---- POST /config/secret (audited admin reveal) -----------------------------


def test_reveal_secret_returns_value_and_audits(tmp_path):
    client, _ = _app_with_secret(tmp_path)
    resp = client.post(
        "/api/v1/config/secret", json={"path": "notifications.provider.api_key"}
    )
    assert resp.status_code == 200
    assert resp.json() == {
        "path": "notifications.provider.api_key",
        "value": "SUPER-SECRET",
    }
    assert resp.headers["cache-control"] == "no-store"
    assert resp.headers["content-encoding"] == "identity"  # never compressed
    # One audit row per reveal: the path, never the value.
    rows = client.get("/api/v1/audit").json()["audit"]
    row = next(r for r in rows if r["action"] == "config.secret.reveal")
    assert row["target"] == "notifications.provider.api_key"
    assert all("SUPER-SECRET" not in str(v) for v in row.values())
    # The regular read stays redacted, admin or not.
    got = client.get("/api/v1/config").json()
    assert got["notifications"]["provider"]["api_key"] == "***"


@pytest.mark.parametrize(
    "path",
    [
        "system.mount_dir",
        "api.rbac.roles",
        "notifications.enabled",
        "../../etc/passwd",
    ],
)
def test_reveal_secret_refuses_non_secret_paths(tmp_path, path):
    client, _ = _app_with_secret(tmp_path)
    resp = client.post("/api/v1/config/secret", json={"path": path})
    assert resp.status_code == 400
    # No value of any kind comes back — a fixed message only.
    detail = {"code": "bad_request", "message": "not a declared secret config field"}
    assert resp.json() == {"detail": detail}


def test_reveal_secret_unset_provider_is_404(tmp_path):
    app = create_api_app(config=AppConfig(), config_path=tmp_path / "c.yaml")
    resp = TestClient(app).post(
        "/api/v1/config/secret", json={"path": "notifications.provider.api_key"}
    )
    assert resp.status_code == 404


# ---- clusters / hypervisors / VMs CRUD ------------------------------------


def _crud_client(tmp_path):
    cfg = tmp_path / "config.yaml"
    return TestClient(create_api_app(config=AppConfig(), config_path=cfg)), cfg


def test_hypervisor_status_endpoint_probes_once_within_ttl(tmp_path, monkeypatch):
    from nc_backup.hypervisor import discovery

    calls = []

    def fake_probe(hvs, virsh_command="virsh", **kw):
        calls.append([h.name for h in hvs])
        return {h.name: {"status": "up", "error": None} for h in hvs}

    monkeypatch.setattr(discovery, "probe_reachability", fake_probe)
    client, _ = _crud_client(tmp_path)
    client.post("/api/v1/clusters", json={"name": "c1"})
    client.post(
        "/api/v1/clusters/c1/hypervisors", json={"name": "hv1", "fqdn": "hv1.example"}
    )
    r = client.get("/api/v1/clusters/c1/status")
    assert r.status_code == 200
    assert r.json()["hypervisors"]["hv1"]["status"] == "up"
    # A second view within the TTL is served from cache — probed only once.
    client.get("/api/v1/clusters/c1/status")
    assert len(calls) == 1
    # Unknown cluster → 404 (not an empty probe).
    assert client.get("/api/v1/clusters/nope/status").status_code == 404


def test_hypervisor_status_ttl_zero_disables_cache(tmp_path, monkeypatch):
    from nc_backup.hypervisor import discovery

    calls = []
    monkeypatch.setattr(
        discovery,
        "probe_reachability",
        lambda hvs, virsh_command="virsh", **kw: (
            calls.append(1) or {h.name: {"status": "up", "error": None} for h in hvs}
        ),
    )
    app = create_api_app(
        config=AppConfig(config={"system": {"hypervisor_status_ttl_seconds": 0}}),
        config_path=tmp_path / "config.yaml",
    )
    client = TestClient(app)
    client.post("/api/v1/clusters", json={"name": "c1"})
    client.post(
        "/api/v1/clusters/c1/hypervisors", json={"name": "hv1", "fqdn": "hv1.example"}
    )
    client.get("/api/v1/clusters/c1/status")
    client.get("/api/v1/clusters/c1/status")
    assert len(calls) == 2  # ttl=0 → probed on every view


def test_cluster_crud_and_persistence(tmp_path):
    client, cfg = _crud_client(tmp_path)

    assert client.post("/api/v1/clusters", json={"name": "c1"}).status_code == 201
    assert [c["name"] for c in client.get("/api/v1/clusters").json()["clusters"]] == [
        "c1"
    ]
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
        client.post(
            "/api/v1/clusters/c1/vms",
            json={"uuid": "a1a1a1a1-1111-1111-1111-111111111111"},
        ).status_code
        == 201
    )
    # same uuid in a different cluster is rejected
    assert (
        client.post(
            "/api/v1/clusters/c2/vms",
            json={"uuid": "a1a1a1a1-1111-1111-1111-111111111111"},
        ).status_code
        == 409
    )


def test_vm_update_and_delete(tmp_path):
    client, _ = _crud_client(tmp_path)
    client.post("/api/v1/clusters", json={"name": "c1"})
    client.post(
        "/api/v1/clusters/c1/vms",
        json={"uuid": "a1a1a1a1-1111-1111-1111-111111111111", "type": "auto"},
    )

    assert (
        client.put(
            "/api/v1/clusters/c1/vms/0f0f0f0f-0000-0000-0000-000000000000",
            json={"uuid": "0f0f0f0f-0000-0000-0000-000000000000"},
        ).status_code
        == 404
    )
    assert (
        client.put(
            "/api/v1/clusters/c1/vms/a1a1a1a1-1111-1111-1111-111111111111",
            json={"uuid": "22222222-2222-2222-2222-222222222222"},
        ).status_code
        == 400  # valid uuid, but mismatches the URL → body/URL mismatch
    )
    ok = client.put(
        "/api/v1/clusters/c1/vms/a1a1a1a1-1111-1111-1111-111111111111",
        json={"uuid": "a1a1a1a1-1111-1111-1111-111111111111", "type": "copy"},
    )
    assert ok.status_code == 200 and ok.json()["type"] == "copy"
    assert (
        client.delete(
            "/api/v1/clusters/c1/vms/a1a1a1a1-1111-1111-1111-111111111111"
        ).status_code
        == 204
    )


def test_vms_are_listed_by_name_a_page_at_a_time(tmp_path):
    client, _ = _crud_client(tmp_path)
    for cluster, names in (("c1", "delta Bravo"), ("c2", "alpha charlie")):
        client.post("/api/v1/clusters", json={"name": cluster})
        for name in names.split():
            n = "abcd".index(name[0].lower()) + 1
            uuid = f"a{n}a{n}a{n}a{n}-{n}{n}{n}{n}-1111-1111-111111111111"
            body = {"uuid": uuid, "name": name, "schedule": "0 1 * * *"}
            assert (
                client.post(f"/api/v1/clusters/{cluster}/vms", json=body).status_code
                == 201
            )
    client.app.state.metrics().upsert_discovery(
        [
            {
                "uuid": "a1a1a1a1-1111-1111-1111-111111111111",
                "cluster": "c2",
                "name": "alpha",
                "hypervisor": "kvm01",
                "state": "running",
                "discovered_at": "2026-01-01T00:00:00+00:00",
            }
        ]
    )

    def names(query):
        page = client.get(f"/api/v1/vms{query}").json()
        return page["total"], [vm["name"] for vm in page["vms"]]

    assert names("") == (4, ["alpha", "Bravo", "charlie", "delta"])
    assert names("?limit=2&offset=1") == (4, ["Bravo", "charlie"])
    assert names("?offset=9") == (4, [])
    assert names("?q=RAV") == (1, ["Bravo"])
    assert names("?q=a4a4") == (1, ["delta"])  # by UUID
    assert names("?q=c2") == (2, ["alpha", "charlie"])  # by cluster
    assert names("?cluster=c1&q=a") == (2, ["Bravo", "delta"])

    first = client.get("/api/v1/vms?limit=1").json()["vms"][0]
    assert first["cluster"] == "c2" and first["schedule"] == "0 1 * * *"
    assert first["state"] == "running" and first["hypervisor"] == "kvm01"
    assert first["last_backup_at"] is None and "next_run" in first

    for bad in ("?limit=0", "?limit=5001", "?offset=-1", f"?q={'x' * 201}"):
        assert client.get(f"/api/v1/vms{bad}").status_code == 422

    # One VM by its UUID: the row the list gives. One not backed up is a 404.
    alpha, unknown = "a1a1a1a1-1111-1111-1111-111111111111", "ffffffff" + "-1111" * 3
    unknown += "-111111111111"
    assert client.get(f"/api/v1/vms/{alpha}").json() == first
    assert client.get(f"/api/v1/vms/{unknown}").status_code == 404
    assert client.get("/api/v1/vms/nope").status_code == 422
    # Names for the UUIDs a page shows.
    got = client.get(f"/api/v1/vms/names?uuid={alpha}&uuid={unknown}").json()
    assert got == {"names": {alpha: "alpha"}}
    assert client.get("/api/v1/vms/names").status_code == 422
    many = "&".join(f"uuid={alpha}" for _ in range(201))
    assert client.get(f"/api/v1/vms/names?{many}").status_code == 422

    # The clusters without their VMs, which are still counted.
    lean = client.get("/api/v1/inventory?vms=false").json()["clusters"]
    assert [(c["name"], c["vms"], c["protected"]) for c in lean] == [
        ("c1", [], 2),
        ("c2", [], 2),
    ]
    full = client.get("/api/v1/inventory").json()["clusters"]
    assert [len(c["vms"]) for c in full] == [2, 2]


def test_bulk_vm_add_all_or_nothing(tmp_path):
    client, _ = _crud_client(tmp_path)
    client.post("/api/v1/clusters", json={"name": "c1"})
    client.post(
        "/api/v1/clusters/c1/vms", json={"uuid": "a1a1a1a1-1111-1111-1111-111111111111"}
    )

    # batch containing an existing uuid → 409, nothing added
    resp = client.post(
        "/api/v1/clusters/c1/vms",
        json=[
            {"uuid": "a1a1a1a1-1111-1111-1111-111111111111"},
            {"uuid": "a2a2a2a2-2222-2222-2222-222222222222"},
        ],
    )
    assert (
        resp.status_code == 409
        and "a1a1a1a1-1111-1111-1111-111111111111" in resp.json()["detail"]["message"]
    )
    assert [v["uuid"] for v in client.get("/api/v1/clusters/c1/vms").json()["vms"]] == [
        "a1a1a1a1-1111-1111-1111-111111111111"
    ]

    # batch repeating a uuid within itself → 409
    resp = client.post(
        "/api/v1/clusters/c1/vms",
        json=[
            {"uuid": "a3a3a3a3-3333-3333-3333-333333333333"},
            {"uuid": "a3a3a3a3-3333-3333-3333-333333333333"},
        ],
    )
    assert resp.status_code == 409

    # clean batch → 201, all added, shared properties applied
    resp = client.post(
        "/api/v1/clusters/c1/vms",
        json=[
            {
                "uuid": "a2a2a2a2-2222-2222-2222-222222222222",
                "name": "a",
                "schedule": "0 2 * * *",
            },
            {
                "uuid": "a3a3a3a3-3333-3333-3333-333333333333",
                "name": "b",
                "schedule": "0 2 * * *",
            },
        ],
    )
    assert resp.status_code == 201
    assert [v["uuid"] for v in resp.json()["vms"]] == [
        "a2a2a2a2-2222-2222-2222-222222222222",
        "a3a3a3a3-3333-3333-3333-333333333333",
    ]
    vms = client.get("/api/v1/clusters/c1/vms").json()["vms"]
    assert [v["uuid"] for v in vms] == [
        "a1a1a1a1-1111-1111-1111-111111111111",
        "a2a2a2a2-2222-2222-2222-222222222222",
        "a3a3a3a3-3333-3333-3333-333333333333",
    ]
    assert all(v["schedule"] == "0 2 * * *" for v in vms[1:])


def test_cluster_domains_discovery(tmp_path, monkeypatch):
    import nc_backup.hypervisor.discovery as discovery

    client, _ = _crud_client(tmp_path)
    client.post(
        "/api/v1/clusters",
        json={"name": "c1", "hypervisors": [{"name": "hv1", "fqdn": "x"}]},
    )
    client.post(
        "/api/v1/clusters/c1/vms", json={"uuid": "a1a1a1a1-1111-1111-1111-111111111111"}
    )

    probes = []

    def fake_list_domains(hypervisors, virsh_command="virsh", **_):
        probes.append([h.name for h in hypervisors])
        return (
            [
                discovery.DomainInfo(
                    hypervisor="hv1",
                    uuid="a1a1a1a1-1111-1111-1111-111111111111",
                    name="vm1",
                    state="running",
                ),
                discovery.DomainInfo(
                    hypervisor="hv1",
                    uuid="a2a2a2a2-2222-2222-2222-222222222222",
                    name="vm2",
                    state="shut off",
                ),
            ],
            ["hv2: unreachable"],
        )

    monkeypatch.setattr(discovery, "list_domains", fake_list_domains)
    # ?refresh=true forces a live virsh fan-out and surfaces per-hypervisor errors;
    # the result is persisted to the vm_state read-model.
    data = client.get("/api/v1/clusters/c1/discover?refresh=true").json()
    assert data["errors"] == ["hv2: unreachable"]
    by_uuid = {d["uuid"]: d for d in data["domains"]}
    assert (
        by_uuid["a1a1a1a1-1111-1111-1111-111111111111"]["configured"] is True
    )  # already a configured VM
    assert (
        by_uuid["a2a2a2a2-2222-2222-2222-222222222222"]["configured"] is False
    )  # available to add
    # A second read without refresh serves the persisted snapshot (no live probe).
    cached = client.get("/api/v1/clusters/c1/discover").json()
    assert probes == [["hv1"]]
    assert {d["uuid"] for d in cached["domains"]} == {
        "a1a1a1a1-1111-1111-1111-111111111111",
        "a2a2a2a2-2222-2222-2222-222222222222",
    }
    assert client.get("/api/v1/clusters/nope/discover").status_code == 404


def test_a_protected_vm_is_named_as_configured_but_discovered_by_its_domain(
    tmp_path, monkeypatch
):
    """A CloudStack VM's domain has another name than the VM. The gateway's
    tables read `/metrics/vms`; discovery keeps what libvirt says, also for a
    VM another cluster protects."""
    import nc_backup.hypervisor.discovery as discovery

    web, db, bare, plain = (
        f"a{n}a{n}a{n}a{n}-1111-1111-1111-111111111111" for n in "1234"
    )
    client, _ = _crud_client(tmp_path)
    for cluster in ("c1", "c2"):
        client.post(
            "/api/v1/clusters",
            json={"name": cluster, "hypervisors": [{"name": "hv1", "fqdn": "x"}]},
        )
    for cluster, vm in (
        ("c1", {"uuid": web, "name": "web"}),
        ("c2", {"uuid": db, "name": "db"}),
        ("c1", {"uuid": bare}),
    ):
        assert (
            client.post(f"/api/v1/clusters/{cluster}/vms", json=vm).status_code == 201
        )
    domains = {web: "i-2-3-VM", db: "i-2-4-VM", bare: "i-2-5-VM", plain: "plain"}
    monkeypatch.setattr(
        discovery,
        "list_domains",
        lambda *a, **k: (
            [discovery.DomainInfo("hv1", u, n, "running") for u, n in domains.items()],
            [],
        ),
    )

    def discovered():
        data = client.get("/api/v1/clusters/c1/discover?refresh=true").json()
        return {d["uuid"]: d["name"] for d in data["domains"]}

    def shown():
        vms = client.get("/api/v1/metrics/vms").json()["vms"]
        return {v["uuid"]: v["state"]["name"] for v in vms}

    assert discovered() == domains
    assert shown() == {**domains, web: "web", db: "db"}
    # No longer protected: its domain's name again.
    assert client.delete(f"/api/v1/clusters/c1/vms/{web}").status_code == 204
    assert discovered() == domains
    assert shown() == {**domains, db: "db"}


# ---- backups & jobs (step 4) ----------------------------------------------


def _stub(tmp_path, body: str) -> str:
    script = tmp_path / "vnb"
    script.write_text("#!/bin/bash\n" + body)
    script.chmod(0o755)
    return str(script)


from conftest import fake_locate as _fake_locate  # noqa: E402 - shared stub


def _backup_client(tmp_path, command: str, monkeypatch) -> TestClient:
    # No real libvirt in tests — resolve to the first hypervisor.
    import nc_backup.hypervisor.discovery as discovery

    monkeypatch.setattr(discovery, "locate", _fake_locate)
    # After a successful backup the job verifies the chain via restore_command
    # (virtnbdrestore -o verify). Point it at a silent success stub so tests
    # that assert on backup output/log aren't polluted by verify output.
    verify_stub = tmp_path / "vnbrestore"
    verify_stub.write_text("#!/bin/bash\nexit 0\n")
    verify_stub.chmod(0o755)
    cfg = AppConfig(
        repositories={
            "repositories": [{"name": "default", "dir": str(tmp_path / "b")}]
        },
        config={
            "runner": {"backup_command": command, "restore_command": str(verify_stub)}
        },
        clusters=[
            {
                "name": "c1",
                "hypervisors": [{"name": "hv1", "fqdn": "hv1.example.com"}],
                "vms": [
                    {"uuid": "a1a1a1a1-1111-1111-1111-111111111111", "type": "copy"}
                ],
            }
        ],
    )
    return TestClient(create_api_app(config=cfg, config_path=tmp_path / "config.yaml"))


def _wait(client, job_id, tries=100) -> str:
    for _ in range(tries):
        status = client.get(f"/api/v1/jobs/{job_id}").json()["status"]
        if status in ("succeeded", "failed", "cancelled"):
            return status
        time.sleep(0.05)
    return status


_BACKUP_VM = "a1a1a1a1-1111-1111-1111-111111111111"


def _start_backup(client, uuid=_BACKUP_VM, **body):
    """Start a backup now. Returns the raw response: 202 with the job."""
    return client.post(f"/api/v1/vms/{uuid}/backup", json=body)


def test_backup_runs_and_streams(tmp_path, monkeypatch):
    with _backup_client(
        tmp_path, _stub(tmp_path, "echo hello\necho world\nexit 0\n"), monkeypatch
    ) as c:
        resp = _start_backup(c)
        assert resp.status_code == 202
        job_id = resp.json()["id"]
        assert _wait(c, job_id) == "succeeded"

        text = c.get(f"/api/v1/jobs/{job_id}/stream").text
        assert '"type": "line", "data": "hello"' in text
        assert '"type": "status", "data": "succeeded"' in text
        assert len(c.get("/api/v1/jobs").json()["jobs"]) == 1


def test_jobs_list_limit_is_bounded(tmp_path):
    app = create_api_app(config=AppConfig(), config_path=tmp_path / "config.yaml")
    c = TestClient(app)
    assert c.get("/api/v1/jobs?limit=50").status_code == 200
    assert c.get("/api/v1/jobs?limit=501").status_code == 422  # over the cap
    assert c.get("/api/v1/jobs?limit=0").status_code == 422  # below the floor
    assert (
        c.get(
            "/api/v1/jobs?uuid=a1a1a1a1-1111-1111-1111-111111111111&limit=99999"
        ).status_code
        == 422
    )


def test_job_log_offset_rejects_negative(tmp_path):
    app = create_api_app(config=AppConfig(), config_path=tmp_path / "config.yaml")
    assert TestClient(app).get("/api/v1/jobs/j1/log?offset=-1").status_code == 422


def test_backup_progress_frames_stream_as_progress_not_lines(tmp_path, monkeypatch):
    # virtnbdbackup's positioned multi-disk tqdm bars end each frame with \n
    # (not \r), plus blank clear/padding lines. Bar frames must be recognised by
    # their "<pct>%|" signature and streamed as "progress" (rendered in place),
    # never as committed "line"s, and must not flood the stored log.
    stub = _stub(
        tmp_path,
        r"printf 'saving disk vdb:   3%%|OO   | 64.0M/2.00G\n'"
        "\n"
        r"printf 'saving disk vdb: 100%%|OOOOO| 2.00G/2.00G\n'"
        "\n"
        r"printf '        \n'"
        "\n"  # tqdm blank/clear padding
        'echo "INFO Finished successfully"\n'
        "exit 0\n",
    )
    with _backup_client(tmp_path, stub, monkeypatch) as c:
        job_id = _start_backup(c).json()["id"]
        assert _wait(c, job_id) == "succeeded"
        text = c.get(f"/api/v1/jobs/{job_id}/stream").text
        # \n-terminated bar lines are still progress events, not committed lines.
        assert '"type": "progress"' in text
        assert '"type": "line", "data": "saving disk vdb' not in text
        # The stored log holds real output only — no bar frames, no blank lines.
        log = c.get(f"/api/v1/jobs/{job_id}/log").text
        assert log.strip() == "INFO Finished successfully"
        assert c.get("/api/v1/jobs/nope/log").status_code == 404


def test_backup_without_a_repository_fails_its_job(tmp_path, monkeypatch):
    import nc_backup.hypervisor.discovery as discovery

    monkeypatch.setattr(discovery, "locate", _fake_locate)
    cfg = AppConfig(
        clusters=[
            {
                "name": "c1",
                "hypervisors": [{"name": "h", "fqdn": "h"}],
                "vms": [{"uuid": "a1a1a1a1-1111-1111-1111-111111111111"}],
            }
        ]
    )
    with TestClient(create_api_app(config=cfg, config_path=tmp_path / "c.yaml")) as c:
        started = _start_backup(c)
        assert started.status_code == 202
        job_id = started.json()["id"]
        assert _wait(c, job_id) == "failed"
        error = c.get(f"/api/v1/jobs/{job_id}").json()["error"]
        assert error == "failed to start: no backup repository is configured"


def test_manual_level_override_reaches_command(tmp_path, monkeypatch):
    args_file = tmp_path / "args.txt"
    stub = _stub(tmp_path, f'echo "$@" > {args_file}\nexit 0\n')
    with _backup_client(tmp_path, stub, monkeypatch) as c:
        job_id = _start_backup(c, level="full").json()["id"]
        assert _wait(c, job_id) == "succeeded"
    assert "--level full" in args_file.read_text()


def test_conflict_distinguishes_planning_from_catalog_maintenance(tmp_path):
    from nc_backup.jobs.errors import VmReservation

    app = _catalog_app(tmp_path)
    jobs = app.state.jobs
    uuid = app.state.config.clusters[0].vms[0].uuid
    with TestClient(app) as client:
        jobs._claim_vm(uuid, VmReservation.PENDING)
        pending = _start_backup(client, uuid)
        jobs._release_vm(uuid)
        with jobs.catalog_write(uuid):
            maintenance = _start_backup(client, uuid)

    assert pending.status_code == maintenance.status_code == 409
    assert pending.json()["detail"]["running_job"] == "pending"
    assert maintenance.json()["detail"]["running_job"] is None


def test_one_job_per_vm_and_cancel(tmp_path, monkeypatch):
    slow = _stub(tmp_path, "for i in $(seq 1 200); do sleep 0.1; done\n")
    with _backup_client(tmp_path, slow, monkeypatch) as c:
        job_id = _start_backup(c).json()["id"]
        for _ in range(100):  # wait until running
            if c.get(f"/api/v1/jobs/{job_id}").json()["status"] == "running":
                break
            time.sleep(0.05)

        dup = _start_backup(c)
        assert dup.status_code == 409
        assert dup.json()["detail"]["running_job"] == job_id

        assert c.post("/api/v1/jobs/nope/cancel").status_code == 404
        assert c.post(f"/api/v1/jobs/{job_id}/cancel").status_code == 202
        assert _wait(c, job_id) == "cancelled"

        # uuid is freed, so a new backup is accepted
        again = _start_backup(c)
        assert again.status_code == 202
        c.post(f"/api/v1/jobs/{again.json()['id']}/cancel")


def test_job_history_persists_across_restart(tmp_path, monkeypatch):
    stub = _stub(tmp_path, "echo hi\nexit 0\n")
    with _backup_client(tmp_path, stub, monkeypatch) as c:
        job_id = _start_backup(c).json()["id"]
        assert _wait(c, job_id) == "succeeded"

    # A fresh app on the same backup dir reads the same SQLite history.
    cfg = AppConfig(
        repositories={
            "repositories": [{"name": "default", "dir": str(tmp_path / "b")}]
        },
        config={"runner": {"backup_command": stub}},
        clusters=[
            {
                "name": "c1",
                "hypervisors": [{"name": "hv1", "fqdn": "h"}],
                "vms": [
                    {"uuid": "a1a1a1a1-1111-1111-1111-111111111111", "type": "copy"}
                ],
            }
        ],
    )
    with TestClient(
        create_api_app(config=cfg, config_path=tmp_path / "config.yaml")
    ) as c2:
        jobs = c2.get("/api/v1/jobs").json()["jobs"]
        assert any(j["id"] == job_id and j["status"] == "succeeded" for j in jobs)
        vm_jobs = c2.get(
            "/api/v1/jobs?uuid=a1a1a1a1-1111-1111-1111-111111111111"
        ).json()["jobs"]
        assert [j["id"] for j in vm_jobs] == [job_id]


def test_mount_job_detail(tmp_path, monkeypatch):
    stub = _stub(tmp_path, "exit 0\n")
    with _backup_client(tmp_path, stub, monkeypatch) as c:
        row = {
            "id": "m1",
            "uuid": "a1a1a1a1-1111-1111-1111-111111111111",
            "kind": "mount",
            "status": "ready",
            "created_at": "2026-01-01T00:00:00+00:00",
            "commands": json.dumps(["lsblk -J /dev/nbd0"]),
        }
        c.app.state.jobs._job_store().upsert(row)
        # A mount row holding a plain command line reads as the one format.
        r = c.get("/api/v1/jobs/m1")
        assert r.status_code == 200
        assert r.json()["commands"] == [
            {
                "phase": "mount",
                "argv": ["lsblk", "-J", "/dev/nbd0"],
                "started_at": "2026-01-01T00:00:00+00:00",
            }
        ]


# ---- catalog / storage / restore (step 7) ---------------------------------


def test_backup_writes_to_assigned_repository(tmp_path, monkeypatch):
    import nc_backup.hypervisor.discovery as discovery

    monkeypatch.setattr(discovery, "locate", _fake_locate)
    verify = tmp_path / "vnbrestore"
    verify.write_text("#!/bin/bash\nexit 0\n")
    verify.chmod(0o755)
    primary, archive = tmp_path / "primary", tmp_path / "archive"
    cfg = AppConfig(
        repositories={
            "repositories": [
                {"name": "primary", "dir": str(primary)},
                {"name": "archive", "dir": str(archive)},
            ],
            "default_repository": "primary",
        },
        config={
            "runner": {
                "backup_command": _stub(tmp_path, "echo ok\nexit 0\n"),
                "restore_command": str(verify),
            }
        },
        clusters=[
            {
                "name": "c1",
                "hypervisors": [{"name": "hv1", "fqdn": "h"}],
                "vms": [
                    {
                        "uuid": "a1a1a1a1-1111-1111-1111-111111111111",
                        "type": "copy",
                        "repository": "archive",
                    }
                ],
            }
        ],
    )
    with TestClient(
        create_api_app(config=cfg, config_path=tmp_path / "config.yaml")
    ) as c:
        job_id = _start_backup(c).json()["id"]
        assert _wait(c, job_id) == "succeeded"
        assert (
            archive / "a1a1a1a1-1111-1111-1111-111111111111"
        ).is_dir()  # landed in the assigned repository
        assert not (
            primary / "a1a1a1a1-1111-1111-1111-111111111111"
        ).exists()  # not the default
        rows = c.get("/api/v1/vms/a1a1a1a1-1111-1111-1111-111111111111/backups").json()[
            "backups"
        ]
        assert rows and all(r["repository"] == "archive" for r in rows)


def _seed_chain(backup_dir, uuid, rotation, chain):
    d = pathlib.Path(backup_dir) / uuid / rotation / chain
    d.mkdir(parents=True)
    (d / "vda.full.data").write_bytes(b"x" * 20)
    (d / "vmconfig.full.xml").write_text("<domain/>")
    return d


def _catalog_app(tmp_path, restore_cmd="true"):
    cfg = AppConfig(
        repositories={
            "repositories": [{"name": "default", "dir": str(tmp_path / "b")}]
        },
        config={"runner": {"restore_command": restore_cmd}},
        clusters=[
            {
                "name": "c1",
                "hypervisors": [{"name": "hv1", "fqdn": "h"}],
                "vms": [
                    {"uuid": "a1a1a1a1-1111-1111-1111-111111111111", "type": "copy"}
                ],
            }
        ],
    )
    return create_api_app(config=cfg, config_path=tmp_path / "config.yaml")


def test_backups_list_and_detail(tmp_path):
    app = _catalog_app(
        tmp_path,
        restore_cmd=_stub(tmp_path, 'echo \'[{"diskName": "vda"}]\'\nexit 0\n'),
    )
    _seed_chain(
        tmp_path / "b",
        "a1a1a1a1-1111-1111-1111-111111111111",
        "20240701_000000",
        "20240701_000000",
    )
    c = TestClient(app)
    chains = c.get("/api/v1/vms/a1a1a1a1-1111-1111-1111-111111111111/backups").json()[
        "backups"
    ]
    assert len(chains) == 1 and chains[0]["rotation"] == "20240701_000000"
    detail = c.get(
        "/api/v1/vms/a1a1a1a1-1111-1111-1111-111111111111/backups/20240701_000000/20240701_000000"
    ).json()
    assert any(f["name"] == "vda.full.data" for f in detail["files"])
    assert detail["dump"] == [{"diskName": "vda"}]
    assert (
        c.get(
            "/api/v1/vms/a1a1a1a1-1111-1111-1111-111111111111/backups/x/y"
        ).status_code
        == 404
    )


def test_chain_components_rejected_at_boundary(tmp_path):
    """rotation/chain that aren't single safe path segments 422 before any
    disk lookup — path params and request-body fields alike."""
    c = TestClient(_catalog_app(tmp_path))
    vm = "a1a1a1a1-1111-1111-1111-111111111111"
    # %5C decodes to a backslash, %2e%2e to ".." — both must be rejected.
    for bad in ("r%5Cx", "%2e%2e"):
        assert c.get(f"/api/v1/vms/{vm}/backups/{bad}/c").status_code == 422
        assert (
            c.delete(f"/api/v1/vms/{vm}/backups/{bad}/c?force=true").status_code == 422
        )
    body = {"rotation": "../escape", "chain": "c"}
    assert c.post(f"/api/v1/vms/{vm}/verify", json=body).status_code == 422
    assert (
        c.post(
            f"/api/v1/vms/{vm}/restore",
            json={"pool": "p", "rotation": "r", "chain": "a/b"},
        ).status_code
        == 422
    )
    assert (
        c.post(
            "/api/v1/mounts", json={"uuid": vm, "rotation": "..", "chain": "c"}
        ).status_code
        == 422
    )


def test_backups_aggregate_across_repositories(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    _seed_chain(
        a, "a1a1a1a1-1111-1111-1111-111111111111", "r", "c"
    )  # same rotation/chain in BOTH repos
    _seed_chain(b, "a1a1a1a1-1111-1111-1111-111111111111", "r", "c")
    _seed_chain(
        b, "a1a1a1a1-1111-1111-1111-111111111111", "r2", "c2"
    )  # unique to the archive repo
    cfg = AppConfig(
        repositories={
            "repositories": [
                {"name": "primary", "dir": str(a)},
                {"name": "archive", "dir": str(b)},
            ],
            "default_repository": "primary",
        },
        config={"runner": {"restore_command": "true"}},
        clusters=[
            {
                "name": "c1",
                "vms": [
                    {"uuid": "a1a1a1a1-1111-1111-1111-111111111111", "type": "copy"}
                ],
            }
        ],
    )
    c = TestClient(create_api_app(config=cfg, config_path=tmp_path / "config.yaml"))
    rows = c.get("/api/v1/vms/a1a1a1a1-1111-1111-1111-111111111111/backups").json()[
        "backups"
    ]
    assert sorted((x["repository"], x["rotation"], x["chain"]) for x in rows) == [
        ("archive", "r", "c"),
        ("archive", "r2", "c2"),
        ("primary", "r", "c"),
    ]
    vm = "/api/v1/vms/a1a1a1a1-1111-1111-1111-111111111111/backups"
    one = c.get(f"{vm}?repository=primary").json()["backups"]
    assert [(x["repository"], x["chain"]) for x in one] == [("primary", "c")]
    assert c.get(f"{vm}?repository=nope").json() == {"backups": []}
    # The whole catalog, or one repository of it; `uuid` is no filter of it.
    assert len(c.get("/api/v1/backups").json()["backups"]) == len(rows)
    for path in ("backups", "vms"):
        refused = c.get(f"/api/v1/{path}?uuid=ffffffff-1111-1111-1111-111111111111")
        assert refused.status_code == 422
        error = refused.json()["detail"]["errors"][0]
        assert error["loc"] == ["query", "uuid"] and "/vms/{uuid}" in error["msg"]
    whole = c.get("/api/v1/backups?repository=archive").json()["backups"]
    assert sorted(x["chain"] for x in whole) == ["c", "c2"]
    # r/c is in both repos → detail is ambiguous without ?repository
    assert (
        c.get(
            "/api/v1/vms/a1a1a1a1-1111-1111-1111-111111111111/backups/r/c"
        ).status_code
        == 409
    )
    assert (
        c.get(
            "/api/v1/vms/a1a1a1a1-1111-1111-1111-111111111111/backups/r/c?repository=archive"
        ).status_code
        == 200
    )
    # a chain unique to one repo resolves without disambiguation
    assert (
        c.get("/api/v1/vms/a1a1a1a1-1111-1111-1111-111111111111/backups/r2/c2").json()[
            "repository"
        ]
        == "archive"
    )
    # a non-admin may delete r/c (VM keeps others), targeting a specific repo
    resp = c.delete(
        "/api/v1/vms/a1a1a1a1-1111-1111-1111-111111111111/backups/r/c?force=true&repository=primary"
    )
    assert resp.status_code == 204
    assert (
        not (a / "a1a1a1a1-1111-1111-1111-111111111111" / "r" / "c").exists()
        and (b / "a1a1a1a1-1111-1111-1111-111111111111" / "r" / "c").exists()
    )


def test_backup_delete_requires_force_and_no_running_job(tmp_path, monkeypatch):
    app = _catalog_app(tmp_path)
    _seed_chain(tmp_path / "b", "a1a1a1a1-1111-1111-1111-111111111111", "r", "c")
    c = TestClient(app)
    assert (
        c.delete(
            "/api/v1/vms/a1a1a1a1-1111-1111-1111-111111111111/backups/r/c"
        ).status_code
        == 400
    )  # no ?force
    monkeypatch.setattr(app.state.jobs, "is_active", lambda uuid: True)
    assert (
        c.delete(
            "/api/v1/vms/a1a1a1a1-1111-1111-1111-111111111111/backups/r/c?force=true"
        ).status_code
        == 409
    )  # busy
    monkeypatch.setattr(app.state.jobs, "is_active", lambda uuid: False)
    assert (
        c.delete(
            "/api/v1/vms/a1a1a1a1-1111-1111-1111-111111111111/backups/r/c?force=true"
        ).status_code
        == 204
    )
    assert (
        c.delete(
            "/api/v1/vms/a1a1a1a1-1111-1111-1111-111111111111/backups/r/c?force=true"
        ).status_code
        == 404
    )  # gone


def test_storage_vms_served_from_cache(tmp_path):
    app = _catalog_app(tmp_path)
    _seed_chain(tmp_path / "b", "a1a1a1a1-1111-1111-1111-111111111111", "r", "c")
    c = TestClient(app)
    # ?vms=true carries the per-repository per-VM breakdown + snapshot timestamp.
    body = c.get("/api/v1/repositories?vms=true").json()["repositories"]
    repo = body[0]
    assert repo["vms_as_of"]  # snapshot stamped
    assert (
        repo["vms"][0]["uuid"] == "a1a1a1a1-1111-1111-1111-111111111111"
        and repo["vms"][0]["used_bytes"] > 0
    )
    # A new chain is invisible until the caller requests a refresh.
    _seed_chain(tmp_path / "b", _BACKUP_VM, "r", "c2")
    again = c.get("/api/v1/repositories?vms=true").json()["repositories"]
    assert again[0]["vms"] == repo["vms"]
    assert repo["vms"][0]["chains"] == 1
    forced = c.get("/api/v1/repositories?vms=true&refresh=true").json()["repositories"]
    assert forced[0]["vms"][0]["chains"] == 2


def test_restore_runs(tmp_path, monkeypatch):
    import nc_backup.hypervisor.discovery as discovery

    pool_path = tmp_path / "pool"
    monkeypatch.setattr(discovery, "resolve_pool_path", lambda *a, **k: pool_path)
    stub = _stub(tmp_path, "echo restoring\nexit 0\n")
    cfg = AppConfig(
        repositories={
            "repositories": [{"name": "default", "dir": str(tmp_path / "b")}]
        },
        config={"runner": {"restore_command": stub}},
        clusters=[
            {
                "name": "c1",
                "hypervisors": [{"name": "hv1", "fqdn": "h"}],
                "vms": [
                    {"uuid": "a1a1a1a1-1111-1111-1111-111111111111", "type": "copy"}
                ],
            }
        ],
    )
    _seed_chain(tmp_path / "b", "a1a1a1a1-1111-1111-1111-111111111111", "r", "c")
    with TestClient(
        create_api_app(config=cfg, config_path=tmp_path / "config.yaml")
    ) as c:
        resp = c.post(
            "/api/v1/vms/a1a1a1a1-1111-1111-1111-111111111111/restore",
            json={
                "pool": "default",
                "rotation": "r",
                "chain": "c",
                "target_hypervisor": "hv1",
            },
        )
        assert resp.status_code == 202 and resp.json()["kind"] == "restore"
        job_id = resp.json()["id"]
        assert _wait(c, job_id) == "succeeded"
        # Images land in a per-VM subdir of the resolved pool path.
        (cmd,) = [
            x
            for x in c.get(f"/api/v1/jobs/{job_id}").json()["commands"]
            if x["phase"] == "restore"
        ]
        assert cmd["argv"][cmd["argv"].index("-o") + 1] == str(
            pool_path / "a1a1a1a1-1111-1111-1111-111111111111"
        )


def test_restore_pool_is_required_unless_the_chain_is_rbd(tmp_path, monkeypatch):
    from nc_backup.hypervisor import discovery
    from nc_backup.repository import catalog

    monkeypatch.setattr(discovery, "list_pools", lambda *a, **k: [])

    uuid = "a1a1a1a1-1111-1111-1111-111111111111"
    cfg = AppConfig(
        repositories={
            "repositories": [{"name": "default", "dir": str(tmp_path / "b")}]
        },
        clusters=[
            {
                "name": "c1",
                "hypervisors": [{"name": "hv1", "fqdn": "h"}],
                "vms": [{"uuid": uuid}],
            }
        ],
    )
    _seed_chain(tmp_path / "b", uuid, "r", "c")
    body = {"rotation": "r", "chain": "c", "target_hypervisor": "hv1"}
    with TestClient(
        create_api_app(config=cfg, config_path=tmp_path / "config.yaml")
    ) as c:
        resp = c.post(f"/api/v1/vms/{uuid}/restore", json=body)
        assert (
            resp.status_code == 400
            and "'pool' is required" in resp.json()["detail"]["message"]
        )
        # An RBD chain has its own default; this one saved no VM definition.
        catalog.write_chain_meta(
            tmp_path / "b" / uuid / "r" / "c",
            False,
            None,
            engine="rbd",
            disks={"vda": "pool/vda"},
        )
        rows = c.get(f"/api/v1/vms/{uuid}/backups").json()["backups"]
        assert rows[0]["engine"] == "rbd"
        # Read in the job: the restore is queued, then fails on it.
        job = c.post(f"/api/v1/vms/{uuid}/restore", json=body).json()
        assert _wait(c, job["id"]) == "failed"
        error = c.get(f"/api/v1/jobs/{job['id']}").json()["error"]
        assert "no usable VM definition" in error


def test_restore_with_raw_disks_defines_no_vm(tmp_path, monkeypatch):
    """virtnbdrestore leaves a defined copy on the source VM's raw disk files:
    a backup with raw disks restores as files only."""
    import nc_backup.hypervisor.discovery as discovery

    monkeypatch.setattr(
        discovery, "resolve_pool_path", lambda *a, **k: tmp_path / "pool"
    )
    uuid = "a1a1a1a1-1111-1111-1111-111111111111"
    cfg = AppConfig(
        repositories={
            "repositories": [{"name": "default", "dir": str(tmp_path / "b")}]
        },
        config={"runner": {"restore_command": _stub(tmp_path, "exit 0\n")}},
        clusters=[
            {
                "name": "c1",
                "hypervisors": [{"name": "hv1", "fqdn": "h"}],
                "vms": [{"uuid": uuid, "type": "copy", "raw": True}],
            }
        ],
    )
    chain = _seed_chain(tmp_path / "b", uuid, "r", "c")
    config = chain / "vmconfig.full.xml"
    disk = "<domain><devices><disk type='file' device='disk'><driver type='{}'/>"
    disk += "<target dev='vda'/></disk></devices></domain>"
    body = {
        "pool": "default",
        "rotation": "r",
        "chain": "c",
        "target_hypervisor": "hv1",
    }
    url = f"/api/v1/vms/{uuid}/restore"
    with TestClient(
        create_api_app(config=cfg, config_path=tmp_path / "config.yaml")
    ) as c:
        for xml in (disk.format("raw"), None):  # unreadable: assumed raw
            config.unlink(missing_ok=True)
            if xml:
                config.write_text(xml)
            resp = c.post(url, json=body)
            assert (
                resp.status_code == 400
                and "raw disks" in resp.json()["detail"]["message"]
            )
        resp = c.post(url, json={**body, "mode": "files_only"})
        assert _wait(c, resp.json()["id"]) == "succeeded"
        config.write_text(disk.format("qcow2"))
        assert _wait(c, c.post(url, json=body).json()["id"]) == "succeeded"


def test_restore_isolated_name_is_unique_but_redefine_is_verbatim(
    tmp_path, monkeypatch
):
    # Isolated (default) restore defines under <name>-restored-<timestamp>;
    # redefine=True overwrites the original name verbatim.
    import re

    import nc_backup.hypervisor.discovery as discovery

    monkeypatch.setattr(
        discovery, "resolve_pool_path", lambda *a, **k: tmp_path / "pool"
    )
    stub = _stub(tmp_path, "echo restoring\nexit 0\n")
    cfg = AppConfig(
        repositories={
            "repositories": [{"name": "default", "dir": str(tmp_path / "b")}]
        },
        config={"runner": {"restore_command": stub}},
        clusters=[
            {
                "name": "c1",
                "hypervisors": [{"name": "hv1", "fqdn": "h"}],
                "vms": [
                    {
                        "uuid": "a1a1a1a1-1111-1111-1111-111111111111",
                        "name": "myvm",
                        "type": "copy",
                    }
                ],
            }
        ],
    )
    _seed_chain(tmp_path / "b", "a1a1a1a1-1111-1111-1111-111111111111", "r", "c")

    def _restore_name(client, job_id):
        (cmd,) = [
            x
            for x in client.get(f"/api/v1/jobs/{job_id}").json()["commands"]
            if x["phase"] == "restore"
        ]
        argv = cmd["argv"]
        return argv[argv.index("-N") + 1]

    with TestClient(
        create_api_app(config=cfg, config_path=tmp_path / "config.yaml")
    ) as c:
        body = {
            "pool": "default",
            "rotation": "r",
            "chain": "c",
            "target_hypervisor": "hv1",
        }
        resp = c.post(
            "/api/v1/vms/a1a1a1a1-1111-1111-1111-111111111111/restore", json=body
        )
        job_id = resp.json()["id"]
        assert _wait(c, job_id) == "succeeded"
        assert re.fullmatch(r"myvm-restored-\d{8}_\d{6}", _restore_name(c, job_id))

        resp = c.post(
            "/api/v1/vms/a1a1a1a1-1111-1111-1111-111111111111/restore",
            json={**body, "redefine": True},
        )
        job_id = resp.json()["id"]
        assert _wait(c, job_id) == "succeeded"
        assert _restore_name(c, job_id) == "myvm"


def test_restore_onto_different_cluster(tmp_path, monkeypatch):
    # A configured VM (home cluster c1) can be restored onto another cluster c2.
    import nc_backup.hypervisor.discovery as discovery

    monkeypatch.setattr(
        discovery, "resolve_pool_path", lambda *a, **k: tmp_path / "pool"
    )
    stub = _stub(tmp_path, "echo restoring\nexit 0\n")
    cfg = AppConfig(
        repositories={
            "repositories": [{"name": "default", "dir": str(tmp_path / "b")}]
        },
        config={"runner": {"restore_command": stub}},
        clusters=[
            {
                "name": "c1",
                "hypervisors": [{"name": "hv1", "fqdn": "h1"}],
                "vms": [
                    {"uuid": "a1a1a1a1-1111-1111-1111-111111111111", "type": "copy"}
                ],
            },
            {"name": "c2", "hypervisors": [{"name": "hv2", "fqdn": "h2"}]},
        ],
    )
    _seed_chain(tmp_path / "b", "a1a1a1a1-1111-1111-1111-111111111111", "r", "c")
    with TestClient(
        create_api_app(config=cfg, config_path=tmp_path / "config.yaml")
    ) as c:
        # unknown cluster → 400
        assert (
            c.post(
                "/api/v1/vms/a1a1a1a1-1111-1111-1111-111111111111/restore",
                json={
                    "pool": "default",
                    "rotation": "r",
                    "chain": "c",
                    "target_cluster": "nope",
                },
            ).status_code
            == 400
        )
        resp = c.post(
            "/api/v1/vms/a1a1a1a1-1111-1111-1111-111111111111/restore",
            json={
                "pool": "default",
                "rotation": "r",
                "chain": "c",
                "target_cluster": "c2",
                "target_hypervisor": "hv2",
            },
        )
        assert resp.status_code == 202
        job = resp.json()
        assert _wait(c, job["id"]) == "succeeded"
        job = c.get(f"/api/v1/jobs/{job['id']}").json()
        assert job["cluster"] == "c2" and job["hypervisor"] == "hv2"


def test_restore_per_disk_files_only(tmp_path, monkeypatch):
    # A files-only restore of a disk subset runs virtnbdrestore once per disk
    # (its -d takes a single dev), all in one job.
    import nc_backup.hypervisor.discovery as discovery

    monkeypatch.setattr(discovery, "locate", _fake_locate)
    monkeypatch.setattr(
        discovery, "resolve_pool_path", lambda *a, **k: tmp_path / "pool"
    )
    stub = _stub(tmp_path, 'echo "$@"\nexit 0\n')
    cfg = AppConfig(
        repositories={
            "repositories": [{"name": "default", "dir": str(tmp_path / "b")}]
        },
        config={"runner": {"restore_command": stub}},
        clusters=[
            {
                "name": "c1",
                "hypervisors": [{"name": "hv1", "fqdn": "h"}],
                "vms": [
                    {"uuid": "a1a1a1a1-1111-1111-1111-111111111111", "type": "copy"}
                ],
            }
        ],
    )
    _seed_chain(tmp_path / "b", "a1a1a1a1-1111-1111-1111-111111111111", "r", "c")
    with TestClient(
        create_api_app(config=cfg, config_path=tmp_path / "config.yaml")
    ) as c:
        resp = c.post(
            "/api/v1/vms/a1a1a1a1-1111-1111-1111-111111111111/restore",
            json={
                "pool": "default",
                "rotation": "r",
                "chain": "c",
                "target_hypervisor": "hv1",
                "mode": "files_only",
                "disks": ["vda", "vdb"],
            },
        )
        assert resp.status_code == 202
        job_id = resp.json()["id"]
        assert _wait(c, job_id) == "succeeded"
        cmds = [
            x
            for x in c.get(f"/api/v1/jobs/{job_id}").json()["commands"]
            if x["phase"] == "restore"
        ]
        assert len(cmds) == 2  # one virtnbdrestore per selected disk
        used = {x["argv"][x["argv"].index("-d") + 1] for x in cmds}
        assert used == {"vda", "vdb"}


def test_pools_endpoint_lists_one_kind(tmp_path, monkeypatch):
    import nc_backup.hypervisor.discovery as discovery

    seen = []

    def list_pools(hv, *a, kind="file", **k):
        seen.append(kind)
        return [
            discovery.StoragePool("default", "dir", "/pools/default", True, 100, 40),
            discovery.StoragePool("scratch", "rbd", "vms", False, 50, 10),
        ]

    monkeypatch.setattr(discovery, "list_pools", list_pools)
    cfg = AppConfig(
        clusters=[{"name": "c1", "hypervisors": [{"name": "hv1", "fqdn": "h"}]}]
    )
    url = "/api/v1/clusters/c1/hypervisors/hv1/pools"
    with TestClient(
        create_api_app(config=cfg, config_path=tmp_path / "config.yaml")
    ) as c:
        data = c.get(url).json()["pools"]
        assert [p["name"] for p in data] == ["default", "scratch"]
        assert data[0]["active"] is True and data[0]["available_bytes"] == 40
        assert data[1]["path"] == "vms"
        assert c.get(url, params={"kind": "rbd"}).status_code == 200
        assert c.get(url, params={"kind": "iscsi"}).status_code == 422
    assert seen == ["file", "rbd"]


def test_restore_rejects_unknown_pool(tmp_path, monkeypatch):
    import nc_backup.hypervisor.discovery as discovery

    def _reject(*a, **k):
        raise discovery.PoolNotFound("bad")

    monkeypatch.setattr(discovery, "resolve_pool_path", _reject)
    stub = _stub(tmp_path, "echo restoring\nexit 0\n")
    cfg = AppConfig(
        repositories={
            "repositories": [{"name": "default", "dir": str(tmp_path / "b")}]
        },
        config={"runner": {"restore_command": stub}},
        clusters=[
            {
                "name": "c1",
                "hypervisors": [{"name": "hv1", "fqdn": "h"}],
                "vms": [
                    {"uuid": "a1a1a1a1-1111-1111-1111-111111111111", "type": "copy"}
                ],
            }
        ],
    )
    _seed_chain(tmp_path / "b", "a1a1a1a1-1111-1111-1111-111111111111", "r", "c")
    with TestClient(
        create_api_app(config=cfg, config_path=tmp_path / "config.yaml")
    ) as c:
        resp = c.post(
            "/api/v1/vms/a1a1a1a1-1111-1111-1111-111111111111/restore",
            json={
                "pool": "bad",
                "rotation": "r",
                "chain": "c",
                "target_hypervisor": "hv1",
            },
        )
        # The pools are the hypervisor's to tell: asked in the job.
        assert resp.status_code == 202
        job = resp.json()
        assert _wait(c, job["id"]) == "failed"
        assert "bad" in c.get(f"/api/v1/jobs/{job['id']}").json()["error"]


def test_restore_unknown_vm_and_missing_pool(tmp_path):
    c = TestClient(_catalog_app(tmp_path))
    # not in config AND nothing on disk → still 404
    # malformed uuid → validation 422; well-formed but unknown → 404
    assert (
        c.post("/api/v1/vms/nope/restore", json={"pool": "default"}).status_code == 422
    )
    assert (
        c.post(
            "/api/v1/vms/99999999-9999-9999-9999-999999999999/restore",
            json={"pool": "default"},
        ).status_code
        == 404
    )
    # no backups to restore, so the pool is never looked at
    assert (
        c.post(
            "/api/v1/vms/a1a1a1a1-1111-1111-1111-111111111111/restore", json={}
        ).status_code
        == 400
    )


# ---- retention cleanup ------------------------------------------------------


def test_cleanup_dry_run_then_delete(tmp_path):
    cfg = AppConfig(
        repositories={
            "repositories": [{"name": "default", "dir": str(tmp_path / "b")}]
        },
        clusters=[
            {
                "name": "c1",
                "vms": [
                    {
                        "uuid": "a1a1a1a1-1111-1111-1111-111111111111",
                        "retention": {"count": 1, "unit": "rotations"},
                    }
                ],
            }
        ],
    )
    _seed_chain(
        tmp_path / "b", "a1a1a1a1-1111-1111-1111-111111111111", "r1", "20240101_000000"
    )
    _seed_chain(
        tmp_path / "b", "a1a1a1a1-1111-1111-1111-111111111111", "r2", "20240201_000000"
    )
    with TestClient(
        create_api_app(config=cfg, config_path=tmp_path / "config.yaml")
    ) as c:
        dry = c.post("/api/v1/cleanup").json()  # dry run by default
        assert dry["deleted"] is False
        assert dry["vms"][0]["chains"][0]["chain"] == "20240101_000000"
        assert dry["vms"][0]["policy"] == {"count": 1, "unit": "rotations"}
        assert (
            tmp_path / "b" / "a1a1a1a1-1111-1111-1111-111111111111" / "r1"
        ).exists()  # nothing deleted yet

        real = c.post("/api/v1/cleanup?force=true").json()
        assert real["deleted"] is True
        assert not (
            tmp_path / "b" / "a1a1a1a1-1111-1111-1111-111111111111" / "r1"
        ).exists()
        assert (
            tmp_path
            / "b"
            / "a1a1a1a1-1111-1111-1111-111111111111"
            / "r2"
            / "20240201_000000"
        ).exists()


def test_cleanup_keep_forever_and_busy_skip(tmp_path, monkeypatch):
    cfg = AppConfig(
        repositories={
            "repositories": [{"name": "default", "dir": str(tmp_path / "b")}]
        },
        config={"backup": {"retention": None}},  # keep forever
        clusters=[
            {
                "name": "c1",
                "vms": [
                    {
                        "uuid": "a1a1a1a1-1111-1111-1111-111111111111"
                    },  # inherits keep-forever
                    {
                        "uuid": "a2a2a2a2-2222-2222-2222-222222222222",
                        "retention": {"count": 1, "unit": "rotations"},
                    },
                ],
            }
        ],
    )
    for uuid in (
        "a1a1a1a1-1111-1111-1111-111111111111",
        "a2a2a2a2-2222-2222-2222-222222222222",
    ):
        _seed_chain(tmp_path / "b", uuid, "r1", "20240101_000000")
        _seed_chain(tmp_path / "b", uuid, "r2", "20240201_000000")
    app = create_api_app(config=cfg, config_path=tmp_path / "config.yaml")
    with TestClient(app) as c:
        monkeypatch.setattr(
            app.state.jobs,
            "is_active",
            lambda u: u == "a2a2a2a2-2222-2222-2222-222222222222",
        )
        result = c.post("/api/v1/cleanup?force=true").json()
        assert (
            result["vms"] == []
        )  # a1a1a1a1-1111-1111-1111-111111111111 keeps forever, a2a2a2a2-2222-2222-2222-222222222222 skipped
        assert result["skipped_busy"] == ["a2a2a2a2-2222-2222-2222-222222222222"]
        assert (tmp_path / "b" / "a1a1a1a1-1111-1111-1111-111111111111" / "r1").exists()
        assert (tmp_path / "b" / "a2a2a2a2-2222-2222-2222-222222222222" / "r1").exists()


def test_retention_applied_after_successful_backup(tmp_path, monkeypatch):
    import nc_backup.hypervisor.discovery as discovery

    monkeypatch.setattr(discovery, "locate", _fake_locate)
    # stub virtnbdbackup that writes a real data file → the new chain is functional
    stub = _stub(
        tmp_path,
        'while [ $# -gt 0 ]; do [ "$1" = --output ] && out="$2"; shift; done\n'
        'mkdir -p "$out"; echo data > "$out/vda.full.data"\nexit 0\n',
    )
    verify_stub = tmp_path / "vnbrestore"
    verify_stub.write_text("#!/bin/bash\nexit 0\n")
    verify_stub.chmod(0o755)
    cfg = AppConfig(
        repositories={
            "repositories": [{"name": "default", "dir": str(tmp_path / "b")}]
        },
        config={
            "runner": {"backup_command": stub, "restore_command": str(verify_stub)}
        },
        clusters=[
            {
                "name": "c1",
                "hypervisors": [{"name": "hv1", "fqdn": "h"}],
                "vms": [
                    {
                        "uuid": "a1a1a1a1-1111-1111-1111-111111111111",
                        "type": "copy",
                        "retention": {"count": 1, "unit": "rotations"},
                    }
                ],
            }
        ],
    )
    old = _seed_chain(
        tmp_path / "b",
        "a1a1a1a1-1111-1111-1111-111111111111",
        "20200101_000000",
        "20200101_000000",
    )
    with TestClient(
        create_api_app(config=cfg, config_path=tmp_path / "config.yaml")
    ) as c:
        job_id = _start_backup(c).json()["id"]
        assert _wait(c, job_id) == "succeeded"
        chains = c.get(
            "/api/v1/vms/a1a1a1a1-1111-1111-1111-111111111111/backups"
        ).json()["backups"]
        # retention (keep 1 rotation) removed the old chain automatically
        assert len(chains) == 1 and chains[0]["rotation"] != "20200101_000000"
        assert not old.exists()


def test_verify_endpoint(tmp_path, monkeypatch):
    # _backup_client points restore_command at a silent success stub.
    with _backup_client(tmp_path, _stub(tmp_path, "exit 0\n"), monkeypatch) as c:
        assert c.post("/api/v1/vms/nope/verify").status_code == 422
        # an unknown VM without backups
        assert (
            c.post(
                "/api/v1/vms/99999999-9999-9999-9999-999999999999/verify"
            ).status_code
            == 404
        )
        _seed_chain(tmp_path / "b", _BACKUP_VM, "20240101_000000", "20240101_000000")
        resp = c.post(f"/api/v1/vms/{_BACKUP_VM}/verify")
        assert resp.status_code == 202 and resp.json()["kind"] == "verify"
        assert _wait(c, resp.json()["id"]) == "succeeded"


# ---- orphaned VMs (deleted from config, backups kept on disk) ---------------


def test_delete_vm_keeps_its_backups_and_writes_meta(tmp_path):
    app = _catalog_app(tmp_path)
    _seed_chain(
        tmp_path / "b",
        "a1a1a1a1-1111-1111-1111-111111111111",
        "20240601_000000",
        "20240601_000000",
    )
    _seed_chain(
        tmp_path / "b",
        "a1a1a1a1-1111-1111-1111-111111111111",
        "20240701_000000",
        "20240701_000000",
    )
    c = TestClient(app)

    assert (
        c.delete(
            "/api/v1/clusters/c1/vms/a1a1a1a1-1111-1111-1111-111111111111"
        ).status_code
        == 204
    )
    chains = c.get("/api/v1/vms/a1a1a1a1-1111-1111-1111-111111111111/backups").json()[
        "backups"
    ]
    assert [ch["rotation"] for ch in chains] == ["20240701_000000", "20240601_000000"]
    (orphan,) = c.get("/api/v1/orphans").json()["orphans"]
    assert (
        orphan["uuid"] == "a1a1a1a1-1111-1111-1111-111111111111"
        and orphan["cluster"] == "c1"
    )
    assert orphan["chains"] == 2 and orphan["deleted_at"]


def test_delete_vm_409_while_job_active(tmp_path, monkeypatch):
    app = _catalog_app(tmp_path)
    c = TestClient(app)
    monkeypatch.setattr(app.state.jobs, "is_active", lambda u: True)
    assert (
        c.delete(
            "/api/v1/clusters/c1/vms/a1a1a1a1-1111-1111-1111-111111111111"
        ).status_code
        == 409
    )

    unknown = "/api/v1/clusters/c1/vms/99999999-9999-9999-9999-999999999999"
    assert c.delete(unknown).status_code == 404


def test_delete_vm_without_backups_creates_no_orphan(tmp_path):
    c = TestClient(_catalog_app(tmp_path))
    assert (
        c.delete(
            "/api/v1/clusters/c1/vms/a1a1a1a1-1111-1111-1111-111111111111"
        ).status_code
        == 204
    )
    assert c.get("/api/v1/orphans").json() == {"orphans": []}


def test_delete_cluster_orphans_all_vms(tmp_path):
    cfg = AppConfig(
        repositories={
            "repositories": [{"name": "default", "dir": str(tmp_path / "b")}]
        },
        clusters=[
            {
                "name": "c1",
                "hypervisors": [{"name": "hv1", "fqdn": "h"}],
                "vms": [
                    {"uuid": "a1a1a1a1-1111-1111-1111-111111111111", "name": "one"},
                    {"uuid": "a2a2a2a2-2222-2222-2222-222222222222", "name": "two"},
                ],
            }
        ],
    )
    _seed_chain(tmp_path / "b", "a1a1a1a1-1111-1111-1111-111111111111", "r1", "chain1")
    _seed_chain(tmp_path / "b", "a1a1a1a1-1111-1111-1111-111111111111", "r2", "chain2")
    _seed_chain(tmp_path / "b", "a2a2a2a2-2222-2222-2222-222222222222", "r", "c")
    with TestClient(
        create_api_app(config=cfg, config_path=tmp_path / "config.yaml")
    ) as c:
        assert c.delete("/api/v1/clusters/c1").status_code == 204
        orphans = {o["uuid"]: o for o in c.get("/api/v1/orphans").json()["orphans"]}
        assert set(orphans) == {
            "a1a1a1a1-1111-1111-1111-111111111111",
            "a2a2a2a2-2222-2222-2222-222222222222",
        }
        assert orphans["a1a1a1a1-1111-1111-1111-111111111111"]["chains"] == 2
        assert (
            orphans["a1a1a1a1-1111-1111-1111-111111111111"]["name"] == "one"
            and orphans["a1a1a1a1-1111-1111-1111-111111111111"]["cluster"] == "c1"
        )


def test_delete_cluster_409_when_vm_busy(tmp_path, monkeypatch):
    app = _catalog_app(tmp_path)
    c = TestClient(app)
    monkeypatch.setattr(
        app.state.jobs,
        "is_active",
        lambda u: u == "a1a1a1a1-1111-1111-1111-111111111111",
    )
    resp = c.delete("/api/v1/clusters/c1")
    assert (
        resp.status_code == 409
        and "a1a1a1a1-1111-1111-1111-111111111111" in resp.json()["detail"]["message"]
    )
    assert c.get("/api/v1/clusters/c1").status_code == 200  # nothing deleted


def test_orphans_requires_backup_dir():
    c = TestClient(create_api_app(config=AppConfig()))
    assert c.get("/api/v1/orphans").status_code == 400


def test_prune_orphan(tmp_path, monkeypatch):
    app = _catalog_app(tmp_path)
    _seed_chain(
        tmp_path / "b", "a9a9a9a9-9999-9999-9999-999999999999", "r", "c"
    )  # on disk, not in config
    c = TestClient(app)

    assert (
        c.delete("/api/v1/vms/a9a9a9a9-9999-9999-9999-999999999999/backups").status_code
        == 400
    )  # no force
    # configured VMs are refused — remove the VM first
    assert (
        c.delete(
            "/api/v1/vms/a1a1a1a1-1111-1111-1111-111111111111/backups?force=true"
        ).status_code
        == 409
    )
    monkeypatch.setattr(app.state.jobs, "is_active", lambda u: True)
    assert (
        c.delete(
            "/api/v1/vms/a9a9a9a9-9999-9999-9999-999999999999/backups?force=true"
        ).status_code
        == 409
    )  # busy
    monkeypatch.setattr(app.state.jobs, "is_active", lambda u: False)
    assert (
        c.delete(
            "/api/v1/vms/a9a9a9a9-9999-9999-9999-999999999999/backups?force=true"
        ).status_code
        == 204
    )
    assert not (tmp_path / "b" / "a9a9a9a9-9999-9999-9999-999999999999").exists()
    assert (
        c.delete(
            "/api/v1/vms/a9a9a9a9-9999-9999-9999-999999999999/backups?force=true"
        ).status_code
        == 404
    )


def test_deleting_an_orphans_rbd_chain_asks_its_last_cluster(tmp_path, monkeypatch):
    """The snapshots an RBD chain kept on its images go with the chain, also
    when the VM is no longer configured: its metadata names the cluster."""
    app = _catalog_app(tmp_path)
    orphan = "a9a9a9a9-9999-9999-9999-999999999999"
    asked = []
    monkeypatch.setattr(
        app.state.jobs,
        "drop_rbd_anchors",
        lambda cluster, chain: asked.append((cluster.name, chain.name)),
    )
    c = TestClient(app)

    def seed(chain, cluster, engine="rbd"):
        d = _seed_chain(tmp_path / "b", orphan, "r", chain)
        catalog.write_chain_meta(d, False, None, engine=engine, disks={})
        catalog.write_meta(
            tmp_path / "b",
            orphan,
            name="gone",
            cluster=cluster,
            raw=False,
            deleted_at="x",
        )

    url = f"/api/v1/vms/{orphan}/backups"
    seed("c1", "c1")
    seed("c2", "c1")
    assert c.delete(f"{url}/r/c1?force=true").status_code == 204
    assert asked == [("c1", "c1")]
    assert c.delete(f"{url}?force=true").status_code == 204  # prune: every chain
    assert asked == [("c1", "c1"), ("c1", "c2")]
    # No host to ask when the cluster is gone, and nothing to remove for qcow.
    for chain, cluster, engine in (("c3", "c1", "virtnbd"), ("c4", "gone", "rbd")):
        seed(chain, cluster, engine)
        assert c.delete(f"{url}?force=true").status_code == 204
    assert len(asked) == 2


def _two_repo_app(tmp_path, clusters=None):
    cfg = AppConfig(
        repositories={
            "repositories": [
                {"name": "primary", "dir": str(tmp_path / "a")},
                {"name": "archive", "dir": str(tmp_path / "b")},
            ],
            "default_repository": "primary",
        },
        config={"runner": {"restore_command": "true"}},
        clusters=clusters or [],
    )
    return create_api_app(config=cfg, config_path=tmp_path / "config.yaml")


def test_orphans_across_repositories(tmp_path):
    _seed_chain(tmp_path / "a", "0f0f0f0f-0f0f-0f0f-0f0f-0f0f0f0f0f0f", "r", "c")
    _seed_chain(
        tmp_path / "b", "0f0f0f0f-0f0f-0f0f-0f0f-0f0f0f0f0f0f", "r", "c"
    )  # same orphan in both repos
    c = TestClient(_two_repo_app(tmp_path))
    orphans = c.get("/api/v1/orphans").json()["orphans"]
    assert sorted(o["repository"] for o in orphans) == ["archive", "primary"]
    assert all(o["uuid"] == "0f0f0f0f-0f0f-0f0f-0f0f-0f0f0f0f0f0f" for o in orphans)
    # prune only the archive copy
    assert (
        c.delete(
            "/api/v1/vms/0f0f0f0f-0f0f-0f0f-0f0f-0f0f0f0f0f0f/backups?force=true&repository=archive"
        ).status_code
        == 204
    )
    assert (tmp_path / "a" / "0f0f0f0f-0f0f-0f0f-0f0f-0f0f0f0f0f0f").is_dir() and not (
        tmp_path / "b" / "0f0f0f0f-0f0f-0f0f-0f0f-0f0f0f0f0f0f"
    ).exists()
    # prune the remaining copies (all repos)
    assert (
        c.delete(
            "/api/v1/vms/0f0f0f0f-0f0f-0f0f-0f0f-0f0f0f0f0f0f/backups?force=true"
        ).status_code
        == 204
    )
    assert not (tmp_path / "a" / "0f0f0f0f-0f0f-0f0f-0f0f-0f0f0f0f0f0f").exists()


def test_storage_per_repository_breakdown(tmp_path):
    _seed_chain(
        tmp_path / "a", "a1a1a1a1-1111-1111-1111-111111111111", "r", "c"
    )  # only in the primary repo
    app = _two_repo_app(
        tmp_path,
        clusters=[
            {
                "name": "c1",
                "vms": [
                    {"uuid": "a1a1a1a1-1111-1111-1111-111111111111", "type": "copy"}
                ],
            }
        ],
    )
    c = TestClient(app)
    body = c.get("/api/v1/repositories?vms=true").json()["repositories"]
    assert {r["name"] for r in body} == {"primary", "archive"}
    primary = next(r for r in body if r["name"] == "primary")
    archive = next(r for r in body if r["name"] == "archive")
    assert primary["vms"][0]["uuid"] == "a1a1a1a1-1111-1111-1111-111111111111"
    assert archive["vms"] == []  # the VM has no data in archive
    vm = c.get("/api/v1/vms/a1a1a1a1-1111-1111-1111-111111111111/storage").json()
    assert vm["total_used_bytes"] > 0
    assert [p["repository"] for p in vm["per_repository"]] == ["primary"]
    assert vm["repository"] == "primary"  # write-target


def test_orphan_restore(tmp_path, monkeypatch):
    import nc_backup.hypervisor.discovery as discovery
    from nc_backup.repository import catalog

    monkeypatch.setattr(
        discovery, "resolve_pool_path", lambda *a, **k: tmp_path / "pool"
    )
    stub = _stub(tmp_path, "echo restoring\nexit 0\n")
    cfg = AppConfig(
        repositories={
            "repositories": [{"name": "default", "dir": str(tmp_path / "b")}]
        },
        config={"runner": {"restore_command": stub}},
        clusters=[
            {
                "name": "c1",
                "hypervisors": [
                    {"name": "hv1", "fqdn": "h"},
                    {"name": "dup", "fqdn": "d1"},
                ],
            },
            {"name": "c2", "hypervisors": [{"name": "dup", "fqdn": "d2"}]},
        ],
    )
    _seed_chain(tmp_path / "b", "0e0e0e0e-0001-0001-0001-000000000001", "r", "c")
    catalog.write_meta(
        tmp_path / "b",
        "0e0e0e0e-0001-0001-0001-000000000001",
        name="oldie",
        cluster="gone",
        raw=False,
        deleted_at="2024-01-01T00:00:00+00:00",
    )
    with TestClient(
        create_api_app(config=cfg, config_path=tmp_path / "config.yaml")
    ) as c:
        body = {"pool": "default"}
        # orphan restore requires an explicit target hypervisor
        resp = c.post(
            "/api/v1/vms/0e0e0e0e-0001-0001-0001-000000000001/restore", json=body
        )
        assert (
            resp.status_code == 400
            and "target_hypervisor" in resp.json()["detail"]["message"]
        )
        # unknown hypervisor → 400; name in several clusters → 409
        resp = c.post(
            "/api/v1/vms/0e0e0e0e-0001-0001-0001-000000000001/restore",
            json={**body, "target_hypervisor": "nope"},
        )
        assert resp.status_code == 400
        resp = c.post(
            "/api/v1/vms/0e0e0e0e-0001-0001-0001-000000000001/restore",
            json={**body, "target_hypervisor": "dup"},
        )
        assert (
            resp.status_code == 409
            and "multiple clusters" in resp.json()["detail"]["message"]
        )
        # explicit valid target → runs to completion
        resp = c.post(
            "/api/v1/vms/0e0e0e0e-0001-0001-0001-000000000001/restore",
            json={**body, "target_hypervisor": "hv1"},
        )
        assert resp.status_code == 202
        assert _wait(c, resp.json()["id"]) == "succeeded"


# ---- executed-command visibility ------------------------------------------


def test_job_records_and_exposes_commands(tmp_path, monkeypatch):
    stub = _stub(tmp_path, "echo hi\nexit 0\n")
    with _backup_client(tmp_path, stub, monkeypatch) as c:
        job_id = _start_backup(c).json()["id"]
        assert _wait(c, job_id) == "succeeded"
        commands = c.get(f"/api/v1/jobs/{job_id}").json()["commands"]
        assert any(cmd["phase"] == "backup" and stub in cmd["argv"] for cmd in commands)
        assert '"type": "command"' in c.get(f"/api/v1/jobs/{job_id}/stream").text


def test_expose_commands_false_hides_them(tmp_path, monkeypatch):
    import nc_backup.hypervisor.discovery as discovery

    monkeypatch.setattr(discovery, "locate", _fake_locate)
    stub = _stub(tmp_path, "echo hi\nexit 0\n")
    verify = tmp_path / "vnbrestore"  # silent post-backup verify → job succeeds
    verify.write_text("#!/bin/bash\nexit 0\n")
    verify.chmod(0o755)
    cfg = AppConfig(
        repositories={
            "repositories": [{"name": "default", "dir": str(tmp_path / "b")}]
        },
        config={
            "runner": {"backup_command": stub, "restore_command": str(verify)},
            "api": {"expose_commands": False},
        },
        clusters=[
            {
                "name": "c1",
                "hypervisors": [{"name": "hv1", "fqdn": "h"}],
                "vms": [
                    {"uuid": "a1a1a1a1-1111-1111-1111-111111111111", "type": "copy"}
                ],
            }
        ],
    )
    with TestClient(
        create_api_app(config=cfg, config_path=tmp_path / "config.yaml")
    ) as c:
        submitted = _start_backup(c).json()
        job_id = submitted["id"]
        # The submit response is a job summary too — it must not leak them.
        assert "commands" not in submitted
        assert _wait(c, job_id) == "succeeded"
        assert "commands" not in c.get(f"/api/v1/jobs/{job_id}").json()
        assert '"type": "command"' not in c.get(f"/api/v1/jobs/{job_id}/stream").text


def _app_with_fake_mount(tmp_path, expose):
    """An API app whose mounts manager is a stub in the `ready` state with a
    recorded command, so the router's expose_commands gating can be exercised
    without real device mapping."""
    from types import SimpleNamespace

    cfg = AppConfig(
        repositories={
            "repositories": [{"name": "default", "dir": str(tmp_path / "b")}]
        },
        config={"api": {"expose_commands": expose}},
    )
    app = create_api_app(config=cfg, config_path=tmp_path / "config.yaml")

    class FakeMounts:
        def _session_or_404(self, mount_id):
            return SimpleNamespace(uuid="a1a1a1a1-1111-1111-1111-111111111111")

        def detail(self, mount_id):
            return {
                "id": mount_id,
                "uuid": "a1a1a1a1-1111-1111-1111-111111111111",
                "rotation": "2026-08",
                "chain": "chain-1",
                "disk": "vda",
                "point": None,
                "device": "/dev/nbd8",
                "status": "ready",
                "error": None,
                "created_at": "2026-08-01T00:00:00+00:00",
                "roots": [{"name": "nbd8p1", "fstype": "ext4"}],
                "commands": [
                    {
                        "phase": "mount",
                        "argv": ["virtnbdmap", "-d", "/dev/nbd8"],
                        "started_at": "2026-08-01T00:00:00+00:00",
                    }
                ],
                "log": ["nbdkit ready"],
            }

        async def stream(self, mount_id):
            for ev in (
                (
                    "command",
                    {
                        "phase": "mount",
                        "argv": ["virtnbdmap", "-d", "/dev/nbd8"],
                        "started_at": "2026-08-01T00:00:00+00:00",
                    },
                ),
                ("line", "hi"),
                ("status", "ready"),
            ):
                yield ev

    app.state.mounts = FakeMounts()
    return app


def test_mount_detail_hides_commands_when_not_exposed(tmp_path):
    c = TestClient(_app_with_fake_mount(tmp_path, expose=False))
    body = c.get("/api/v1/mounts/m1").json()
    assert "commands" not in body
    assert body["status"] == "ready"  # non-command fields preserved


def test_mount_detail_shows_commands_when_exposed(tmp_path):
    c = TestClient(_app_with_fake_mount(tmp_path, expose=True))
    assert c.get("/api/v1/mounts/m1").json()["commands"]


def test_mount_stream_filters_command_events_when_not_exposed(tmp_path):
    c = TestClient(_app_with_fake_mount(tmp_path, expose=False))
    text = c.get("/api/v1/mounts/m1/stream").text
    assert '"type": "command"' not in text
    assert '"type": "line"' in text  # other events still stream


# ---- regression: the runtime config is a BackupServerConfig -----------------
# On a real server (serve.py) app.state.config is `service.backup_server`, a
# BackupServerConfig — an AppConfig plus the service-level `enabled` flag.
# Mutation endpoints must validate dumps against BackupServerConfig, not bare
# AppConfig (extra="forbid"), so cluster CRUD / config PUT accept `enabled`.


def _server_app(tmp_path, **cfg_kwargs):
    from nc_backup.config import BackupServerConfig

    cfg = BackupServerConfig(**cfg_kwargs)
    return create_api_app(config=cfg, config_path=tmp_path / "config.yaml")


def test_cluster_crud_with_backup_server_config(tmp_path):
    client = TestClient(_server_app(tmp_path))

    resp = client.post("/api/v1/clusters", json={"name": "c1"})
    assert resp.status_code == 201, resp.json()
    resp = client.post(
        "/api/v1/clusters/c1/hypervisors", json={"name": "hv1", "fqdn": "h"}
    )
    assert resp.status_code == 201, resp.json()
    resp = client.post(
        "/api/v1/clusters/c1/vms", json={"uuid": "a1a1a1a1-1111-1111-1111-111111111111"}
    )
    assert resp.status_code == 201, resp.json()
    resp = client.delete("/api/v1/clusters/c1/vms/a1a1a1a1-1111-1111-1111-111111111111")
    assert resp.status_code == 204, resp.text


def test_get_put_config_roundtrip_with_backup_server_config(tmp_path):
    client = TestClient(_server_app(tmp_path))
    body = client.get("/api/v1/config").json()  # the config block
    assert "enabled" not in body  # the service-level flag is not part of /config
    body["api"]["port"] = 9000
    resp = client.put("/api/v1/config", json=body)
    assert resp.status_code == 200, resp.json()
    assert resp.json()["api"]["port"] == 9000


# ---- SSH host keys (hostkeys router + hypervisor auto-scan) -----------------


def _hostkeys_client(tmp_path, clusters=None):
    """API client; qemu_ssh is the fixed dir under the per-test root."""
    from nc_backup.config import qemu_ssh_dir

    cfg = AppConfig(clusters=clusters or [])
    client = TestClient(create_api_app(config=cfg, config_path=tmp_path / "c.yaml"))
    return client, qemu_ssh_dir()


def test_ssh_key_endpoint(tmp_path):
    from nc_backup.hypervisor import clientkey

    client, ssh = _hostkeys_client(tmp_path)
    assert client.get("/api/v1/ssh-key").json() == {
        "public_key": None,
        "fingerprint": None,
    }
    clientkey.ensure(ssh)
    body = client.get("/api/v1/ssh-key").json()
    assert body["public_key"] == (ssh / "id_ed25519.pub").read_text().strip()
    assert body["fingerprint"].startswith("SHA256:")


def _cluster_with_hv():
    return [
        {
            "name": "c1",
            "hypervisors": [{"name": "hv1", "fqdn": "hv1.example.com"}],
            "vms": [],
        }
    ]


def _keyscan_stub(keys_by_host):
    import subprocess as sp

    def run(argv):
        host = argv[-1]
        lines = "".join(f"{host} {t} {k}\n" for t, k in keys_by_host.get(host, []))
        return sp.CompletedProcess(argv, 0 if lines else 1, stdout=lines, stderr="")

    return run


def test_hostkeys_scan_endpoint_routing(tmp_path, monkeypatch):
    from nc_backup.hypervisor import hostkeys
    from nc_backup.hypervisor.hostkeys import ScanResult

    client, _ = _hostkeys_client(tmp_path, _cluster_with_hv())
    seen = {}

    def fake_scan(hvs, ssh_dir, **kwargs):
        seen["hvs"] = [h.name for h in hvs]
        seen["ssh_dir"] = ssh_dir
        return [ScanResult("hv1", "hv1.example.com", [], [])]

    monkeypatch.setattr(hostkeys, "scan", fake_scan)

    resp = client.post("/api/v1/hostkeys/scan", json={"cluster": "c1"})
    assert resp.status_code == 200
    assert seen["hvs"] == ["hv1"]
    assert str(seen["ssh_dir"]).endswith("ssh")
    assert resp.json()["pending_total"] == 0

    # single hypervisor / all clusters / bad selections
    client.post("/api/v1/hostkeys/scan", json={"cluster": "c1", "hypervisor": "hv1"})
    assert seen["hvs"] == ["hv1"]
    client.post("/api/v1/hostkeys/scan", json={})
    assert seen["hvs"] == ["hv1"]
    assert (
        client.post("/api/v1/hostkeys/scan", json={"cluster": "nope"}).status_code
        == 404
    )
    assert (
        client.post(
            "/api/v1/hostkeys/scan", json={"cluster": "c1", "hypervisor": "nope"}
        ).status_code
        == 404
    )
    assert (
        client.post("/api/v1/hostkeys/scan", json={"hypervisor": "hv1"}).status_code
        == 422
    )


def test_hostkeys_pending_confirm_reject_flow(tmp_path):
    import base64

    from nc_backup.hypervisor import hostkeys

    key_a = base64.b64encode(b"a").decode()
    key_b = base64.b64encode(b"b").decode()
    client, ssh_dir = _hostkeys_client(tmp_path, _cluster_with_hv())
    # stage two pending keys through the real module (fake keyscan runner)
    hostkeys.scan(
        [AppConfig(clusters=_cluster_with_hv()).clusters[0].hypervisors[0]],
        ssh_dir,
        runner=_keyscan_stub(
            {"hv1.example.com": [("ssh-ed25519", key_a), ("ssh-rsa", key_b)]}
        ),
        now="t0",
    )

    pending = client.get("/api/v1/hostkeys/pending").json()["pending"]
    assert {p["key_type"] for p in pending} == {"ssh-ed25519", "ssh-rsa"}
    fp_a = next(p["fingerprint"] for p in pending if p["key_type"] == "ssh-ed25519")

    # exactly one selector
    assert client.post("/api/v1/hostkeys/confirm", json={}).status_code == 422
    assert (
        client.post(
            "/api/v1/hostkeys/confirm",
            json={"fingerprints": [fp_a], "all": True},
        ).status_code
        == 422
    )

    resp = client.post("/api/v1/hostkeys/confirm", json={"fingerprints": [fp_a]})
    assert resp.status_code == 200
    assert resp.json()["remaining_pending"] == 1
    assert [
        k["fingerprint"] for k in client.get("/api/v1/hostkeys").json()["hostkeys"]
    ] == [fp_a]

    # unknown fingerprint → 404; reject clears the rest
    assert (
        client.post(
            "/api/v1/hostkeys/confirm", json={"fingerprints": [fp_a]}
        ).status_code
        == 404
    )
    resp = client.post("/api/v1/hostkeys/reject", json={"all": True})
    assert resp.status_code == 200 and resp.json()["remaining_pending"] == 0
    assert client.get("/api/v1/hostkeys/pending").json() == {"pending": []}

    # confirm/reject are literal routes — anything else simply doesn't exist.
    assert client.post("/api/v1/hostkeys/bogus", json={"all": True}).status_code == 404


def test_add_hypervisor_scans_and_reports_pending(tmp_path, monkeypatch):
    from nc_backup.hypervisor import hostkeys
    from nc_backup.hypervisor.hostkeys import PendingEntry, ScanResult

    client, _ = _hostkeys_client(tmp_path)
    client.post("/api/v1/clusters", json={"name": "c1"})
    calls = []

    def fake_scan(hvs, ssh_dir, **kwargs):
        calls.append([h.name for h in hvs])
        pend = PendingEntry(
            host=hvs[0].fqdn,
            key_type="ssh-ed25519",
            key="QQ==",
            fingerprint="SHA256:xyz",
            hypervisor=hvs[0].name,
            scanned_at="t0",
            status="new",
        )
        return [ScanResult(hvs[0].name, hvs[0].fqdn, [], [pend])]

    monkeypatch.setattr(hostkeys, "scan", fake_scan)

    resp = client.post(
        "/api/v1/clusters/c1/hypervisors", json={"name": "hv1", "fqdn": "hv1.x"}
    )
    assert resp.status_code == 201
    assert calls == [["hv1"]]
    assert [p["fingerprint"] for p in resp.json()["hostkeys"]["pending"]] == [
        "SHA256:xyz"
    ]

    # PUT without changing fqdn/uri → no rescan
    resp = client.put(
        "/api/v1/clusters/c1/hypervisors/hv1", json={"name": "hv1", "fqdn": "hv1.x"}
    )
    assert resp.status_code == 200 and resp.json()["hostkeys"] is None
    assert calls == [["hv1"]]

    # PUT with a new fqdn → rescanned
    resp = client.put(
        "/api/v1/clusters/c1/hypervisors/hv1", json={"name": "hv1", "fqdn": "hv1.y"}
    )
    assert resp.json()["hostkeys"]["pending"]
    assert calls == [["hv1"], ["hv1"]]


def test_add_hypervisor_non_ssh_uri_skips_scan(tmp_path):
    client, _ = _hostkeys_client(tmp_path)
    client.post("/api/v1/clusters", json={"name": "c1"})
    resp = client.post(
        "/api/v1/clusters/c1/hypervisors",
        json={"name": "hv1", "fqdn": "hv1.x", "uri": "qemu:///system"},
    )
    assert resp.status_code == 201 and resp.json()["hostkeys"] is None


def test_add_hypervisor_scan_failure_never_fails_crud(tmp_path):
    # conftest's autouse guard makes the real keyscan runner raise — the
    # hypervisor is still created and the error is reported in-line.
    client, _ = _hostkeys_client(tmp_path)
    client.post("/api/v1/clusters", json={"name": "c1"})
    resp = client.post(
        "/api/v1/clusters/c1/hypervisors", json={"name": "hv1", "fqdn": "hv1.x"}
    )
    assert resp.status_code == 201
    hk = resp.json()["hostkeys"]
    assert hk["pending"] == [] and hk["error"]


# ---- engine by disks: Ceph RBD or file, never both -----------------------------


def test_vm_engine_is_reported_and_unusable_vms_are_refused(tmp_path, monkeypatch):
    import nc_backup.hypervisor.discovery as discovery
    from nc_backup.ceph import rbd
    from nc_backup.hypervisor.discovery import Disk

    ceph, mixed, plain = (f"{c * 8}-1111-1111-1111-111111111111" for c in "abc")
    image = Disk("vda", "network", rbd.Image("libvirt", "g-vda"))
    disks = {
        ceph: [image],
        mixed: [image, Disk("vdb", "file")],
        plain: [Disk("vda", "file")],
    }
    monkeypatch.setattr(discovery, "locate", _fake_locate)
    monkeypatch.setattr(discovery, "list_disks", lambda hv, uuid, *a, **k: disks[uuid])
    cfg = AppConfig(
        repositories={
            "repositories": [{"name": "default", "dir": str(tmp_path / "b")}]
        },
        clusters=[
            {
                "name": "c1",
                "hypervisors": [{"name": "hv1", "fqdn": "h"}],
                "vms": [{"uuid": ceph}],
            }
        ],
    )
    vms = "/api/v1/clusters/c1/vms"
    with TestClient(
        create_api_app(config=cfg, config_path=tmp_path / "config.yaml")
    ) as c:
        location = c.get(f"/api/v1/vms/{ceph}/location").json()
        assert (location["engine"], location["problem"]) == ("rbd", None)
        engine = c.get(f"/api/v1/clusters/c1/domains/{mixed}/engine").json()
        assert engine["engine"] is None and "both kinds" in engine["problem"]
        engine = c.get(f"/api/v1/clusters/c1/domains/{plain}/engine").json()
        assert engine == {"engine": "virtnbd", "problem": None}

        # A VM with Ceph RBD and file disks is refused; in a batch, with the rest.
        resp = c.post(vms, json=[{"uuid": plain}, {"uuid": mixed}])
        assert (
            resp.status_code == 400 and "both kinds" in resp.json()["detail"]["message"]
        )
        assert c.get(vms + f"/{plain}").status_code == 404
        assert c.post(vms, json={"uuid": plain, "compress": True}).status_code == 201
        # raw means nothing for Ceph RBD disks; compress applies to them too.
        resp = c.put(f"{vms}/{ceph}", json={"uuid": ceph, "raw": True})
        assert resp.status_code == 400
        assert "`raw` does not apply" in resp.json()["detail"]["message"]
        resp = c.put(f"{vms}/{ceph}", json={"uuid": ceph, "compress": True})
        assert resp.status_code == 200
        assert c.put(f"{vms}/{ceph}", json={"uuid": ceph}).status_code == 200
        # A domain no hypervisor knows can't be checked: it is not refused.
        monkeypatch.setattr(
            discovery,
            "locate",
            lambda *a, **k: (_ for _ in ()).throw(discovery.DomainNotFound("x")),
        )
        unknown = "dddddddd-1111-1111-1111-111111111111"
        assert c.post(vms, json={"uuid": unknown, "raw": True}).status_code == 201
        engine = c.get(f"/api/v1/clusters/c1/domains/{unknown}/engine").json()
        assert engine == {"engine": None, "problem": None}
