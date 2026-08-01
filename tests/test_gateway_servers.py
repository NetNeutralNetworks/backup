"""Managing backup servers over the gateway's HTTP API (gateway/servers.py)."""

from __future__ import annotations

import stat

import pytest
import yaml
from starlette.testclient import TestClient

from nc_backup.cli import enroll
from nc_backup.cli.pki import bootstrap
from nc_backup.config import GatewayConfig, load_gateway_config
from nc_backup.gateway import app as gateway_app

ORIGIN = {"Origin": "https://testserver"}
FOREIGN = {"Origin": "https://evil.example"}


@pytest.fixture(autouse=True)
def _state_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("NC_BACKUP_STATE_DIR", str(tmp_path / "state"))


@pytest.fixture
def token(tmp_path):
    """A real enrollment string from a real (throwaway) backup-server PKI."""

    def make(name="hv01.example.com", root="host"):
        base = tmp_path / root
        resolved = bootstrap(
            base / "tls",
            server_names=[name],
            hostname=name,
            pki_dir=base / "pki",
        )
        return enroll.encode(
            enroll.build(resolved.pki_dir, resolved.server_cert, port=8443)
        )

    return make


def _cfg(role="admin", servers=(), mtls_dir="/mtls"):
    return GatewayConfig.model_validate(
        {
            "session_secret": "test-secret",
            "mtls_dir": str(mtls_dir),
            "auth": {
                "mode": "local",
                "local": {"users": [{"username": "u", "password": "pw", "role": role}]},
            },
            "cache": {"enabled": False},
            "servers": list(servers),
        }
    )


@pytest.fixture
def env(tmp_path, monkeypatch):
    """(client, config_path, mtls_dir) for a gateway with nothing enrolled."""
    monkeypatch.setattr(gateway_app, "_ssl_context", lambda *a, **k: None)
    cfg_path = tmp_path / "gateway.yaml"
    mtls = tmp_path / "mtls"

    def make(role="admin", config_path=cfg_path, servers=()):
        config = _cfg(role, servers, mtls_dir=mtls)
        if config_path is not None:
            cfg_path.write_text(
                yaml.safe_dump({"gateway": config.model_dump(mode="json")})
            )
        app = gateway_app.create_app(config, config_path=config_path)
        client = TestClient(app, base_url="https://testserver")
        client.__enter__()
        assert (
            client.post(
                "/auth/login", json={"username": "u", "password": "pw"}
            ).status_code
            == 200
        )
        return client, cfg_path, mtls

    return make


def _add(client, token, **body):
    return client.post(
        "/gateway/servers", json={"token": token, **body}, headers=ORIGIN
    )


def test_add_writes_the_config_and_bundle(env, token):
    client, cfg, mtls = env()
    resp = _add(client, token())
    assert resp.status_code == 201
    body = resp.json()
    assert body["server"]["id"] == "hv01.example.com"
    assert body["restart_required"] is True

    servers = load_gateway_config(cfg).gateway.servers
    assert [s.id for s in servers] == ["hv01.example.com"]
    assert servers[0].cert.is_file()
    assert stat.S_IMODE(servers[0].key.stat().st_mode) == 0o600
    assert stat.S_IMODE(servers[0].cert.parent.stat().st_mode) == 0o700


def test_the_response_never_carries_certificate_material(env, token):
    client, _, _ = env()
    raw = _add(client, token()).text
    assert "PRIVATE KEY" not in raw and "BEGIN CERTIFICATE" not in raw
    for field in ("cert", "key", "cacert", "token"):
        assert field not in raw


def test_a_malformed_token_is_rejected_without_echoing_it(env):
    client, cfg, _ = env()
    resp = _add(client, "ncbhost1.bm90LXJlYWxseS1hLXRva2Vu")
    assert resp.status_code == 400
    # The input is a private key in the real case, so it must never come back —
    # and neither may a pydantic dump of it.
    assert resp.json()["detail"] == "not a valid enrollment string"
    assert "bm90LXJlYWxseQ" not in resp.text
    assert load_gateway_config(cfg).gateway.servers == []


def test_duplicate_reasons_are_still_reported(env, token):
    client, _, _ = env()
    t = token()
    assert _add(client, t).status_code == 201
    resp = _add(client, t)
    assert resp.status_code == 400
    assert "already configured" in resp.json()["detail"]


def test_update_changes_metadata_and_can_replace_credentials(env, token):
    client, cfg, _ = env()
    _add(client, token())
    before = load_gateway_config(cfg).gateway.servers[0].cert.read_text()

    resp = client.patch(
        "/gateway/servers/hv01.example.com",
        json={"label": "Renamed", "default": True},
        headers=ORIGIN,
    )
    assert resp.status_code == 200
    entry = load_gateway_config(cfg).gateway.servers[0]
    assert entry.label == "Renamed" and entry.default is True
    assert entry.cert.read_text() == before  # untouched without a token

    # a fresh token for the same host rotates the bundle
    assert (
        client.patch(
            "/gateway/servers/hv01.example.com",
            json={"token": token(root="host2")},
            headers=ORIGIN,
        ).status_code
        == 200
    )
    assert load_gateway_config(cfg).gateway.servers[0].cert.read_text() != before


def test_update_rejects_a_non_https_url(env, token):
    client, cfg, _ = env()
    _add(client, token())
    resp = client.patch(
        "/gateway/servers/hv01.example.com",
        json={"url": "http://hv01.example.com:8443"},
        headers=ORIGIN,
    )
    assert resp.status_code == 400 and "https" in resp.json()["detail"]
    assert str(load_gateway_config(cfg).gateway.servers[0].url).startswith("https://")


def test_update_of_an_unknown_server_is_a_400(env):
    client, _, _ = env()
    assert (
        client.patch(
            "/gateway/servers/nope", json={"label": "x"}, headers=ORIGIN
        ).status_code
        == 400
    )


def test_remove_drops_the_entry_and_its_bundle(env, token):
    client, cfg, mtls = env()
    _add(client, token())
    bundle = enroll.bundle_dir(mtls, "hv01.example.com")
    assert bundle.is_dir()

    resp = client.delete("/gateway/servers/hv01.example.com", headers=ORIGIN)
    assert resp.status_code == 200
    assert load_gateway_config(cfg).gateway.servers == []
    assert not bundle.exists()

    assert (
        client.delete("/gateway/servers/hv01.example.com", headers=ORIGIN).status_code
        == 404
    )


def test_list_reports_configured_servers_and_liveness(env, token):
    client, _, _ = env()
    assert client.get("/gateway/servers").json() == {
        "servers": [],
        "restart_required": False,
    }
    _add(client, token())
    body = client.get("/gateway/servers").json()
    # Enrolled but with no client in this process until it restarts.
    assert body["servers"][0]["live"] is False
    assert body["restart_required"] is True


def test_restart_required_also_catches_an_edit_behind_our_back(env, token, tmp_path):
    """The CLI (or a text editor) writing the same file must raise the banner."""
    client, cfg, mtls = env()
    assert client.get("/auth/me").json()["restart_required"] is False

    payload = enroll.decode(token())
    enroll.install(payload, cfg, mtls_dir=mtls)
    assert client.get("/auth/me").json()["restart_required"] is True


def test_a_server_the_process_started_with_is_live_and_needs_no_restart(env, token):
    client, cfg, mtls = env()
    # Enroll first, then build the app from that same config.
    enroll.install(enroll.decode(token()), cfg, mtls_dir=mtls)
    servers = load_gateway_config(cfg).gateway.servers
    client, _, _ = env(servers=[s.model_dump(mode="json") for s in servers])

    body = client.get("/gateway/servers").json()
    assert body["restart_required"] is False
    assert body["servers"][0]["live"] is True


@pytest.mark.parametrize(
    "method, path",
    [
        ("get", "/gateway/servers"),
        ("post", "/gateway/servers"),
        ("patch", "/gateway/servers/a"),
        ("delete", "/gateway/servers/a"),
    ],
)
def test_every_route_requires_a_session(env, method, path, monkeypatch, tmp_path):
    monkeypatch.setattr(gateway_app, "_ssl_context", lambda *a, **k: None)
    app = gateway_app.create_app(_cfg(), config_path=tmp_path / "g.yaml")
    with TestClient(app, base_url="https://testserver") as client:
        resp = getattr(client, method)(path, headers=ORIGIN)
        assert resp.status_code == 401


@pytest.mark.parametrize(
    "method, path",
    [
        ("get", "/gateway/servers"),
        ("post", "/gateway/servers"),
        ("patch", "/gateway/servers/a"),
        ("delete", "/gateway/servers/a"),
    ],
)
def test_operator_is_not_enough(env, method, path):
    client, _, _ = env(role="operator")
    resp = getattr(client, method)(path, headers=ORIGIN)
    assert resp.status_code == 403
    assert resp.json()["detail"] == "admin role required"


@pytest.mark.parametrize("headers", [None, FOREIGN], ids=["missing", "foreign"])
@pytest.mark.parametrize(
    "method, path",
    [
        ("post", "/gateway/servers"),
        ("patch", "/gateway/servers/a"),
        ("delete", "/gateway/servers/a"),
        ("post", "/auth/logout"),
    ],
)
def test_mutations_refuse_a_cross_origin_request(env, method, path, headers):
    client, _, _ = env()
    resp = getattr(client, method)(path, headers=headers or {})
    assert resp.status_code == 403
    assert resp.json()["detail"] == "cross-origin request refused"


def test_reads_do_not_need_an_origin(env):
    client, _, _ = env()
    assert client.get("/gateway/servers").status_code == 200


def test_writes_refuse_when_the_config_path_is_unknown(env, token):
    client, _, _ = env(config_path=None)
    assert _add(client, token()).status_code == 503
    assert client.get("/auth/me").json()["restart_required"] is False
