import logging
import os

import pytest

from nc_backup import config as cfgmod
from nc_backup.serve import _ensure_tls, _require_config_dir, serve_api


def _stub_ui_server(monkeypatch):
    """Stop serve_management from actually binding/serving.

    It now runs `uvicorn.Server(config).run(sockets=_listen_sockets(...))`
    (like serve_api, for dual-stack IPv6/IPv4). Replace the server with a
    capture, and _listen_sockets with a no-op so nothing is bound. Returns the
    captured `{config, sockets}`.
    """
    import uvicorn

    from nc_backup import serve as serve_mod

    captured: dict = {}

    class _FakeServer:
        def __init__(self, config):
            captured["config"] = config

        def run(self, sockets=None):
            captured["sockets"] = sockets

    monkeypatch.setattr(uvicorn, "Server", _FakeServer)
    monkeypatch.setattr(serve_mod, "_listen_sockets", lambda host, port: [])
    return captured


def test_serve_exits_on_invalid_config(tmp_path):
    bad = tmp_path / "bad.yaml"
    bad.write_text("bogus_top_key: true\n")
    with pytest.raises(SystemExit) as excinfo:
        serve_api(bad)
    assert excinfo.value.code == 1


def test_require_config_dir_creates_missing_dir(tmp_path):
    cfg = tmp_path / "sub" / "dir" / "config.yaml"
    _require_config_dir(cfg)  # no raise
    assert cfg.parent.is_dir()


def test_require_config_dir_exits_when_not_writable(tmp_path):
    if os.geteuid() == 0:
        pytest.skip("filesystem permission bits don't apply to root")
    d = tmp_path / "ro"
    d.mkdir()
    d.chmod(0o500)  # r-x, no write
    try:
        with pytest.raises(SystemExit) as excinfo:
            _require_config_dir(d / "config.yaml")
        assert excinfo.value.code == 1
    finally:
        d.chmod(0o700)  # let pytest clean up


def test_ensure_tls_creates_missing_config(tmp_path):
    # First boot with no config: bootstrap creates it with the resolved TLS paths.
    tls = cfgmod.TlsConfig()
    config_path = tmp_path / "config.yaml"
    _ensure_tls(tls, "nc-backup-admin", config_path, tmp_path / "pki", tmp_path / "tls")
    assert config_path.exists()
    assert tls.files_present()  # bootstrap wrote the cert/key/cacert
    assert cfgmod.load_service_config(config_path).tls.cacert is not None


def test_ensure_tls_persists_and_preserves_other_sections(tmp_path):
    # An existing config keeps its backup_server (clusters/VMs) + management and
    # gains the shared TLS paths.
    config_path = tmp_path / "config.yaml"
    service = cfgmod.ServiceConfig(
        backup_server={
            "system": {"pki": str(tmp_path / "pki")},
            "backup": {"dir": "/var/lib/nc-backup"},
            "clusters": [{"name": "lab", "vms": [{"uuid": "u-1", "type": "auto"}]}],
        },
        management={"enabled": True, "session_secret": "keep-me"},
    )
    config_path.write_text(_dump_service(service))
    reloaded_service = cfgmod.load_service_config(config_path)
    _ensure_tls(
        reloaded_service.tls,
        "nc-backup-admin",
        config_path,
        reloaded_service.backup_server.system.pki,
        tmp_path / "tls",
    )
    reloaded = cfgmod.load_service_config(config_path)
    assert len(reloaded.backup_server.clusters[0].vms) == 1  # backup_server preserved
    assert reloaded.management.session_secret == "keep-me"  # management preserved
    assert reloaded.tls.cacert is not None  # TLS paths persisted


def test_stage_management_mtls_copies_only_ui_bundle(tmp_path, monkeypatch):
    """The API stages just the ui-user bundle + CA cert into the management dir;
    the admin cert and CA key never leave the private PKI."""
    import stat as stat_mod

    from nc_backup import serve as serve_mod

    pki = tmp_path / "pki"
    pki.mkdir()
    (pki / "ui-user.pem").write_text("UICERT")
    (pki / "ui-user.key").write_text("UIKEY")
    (pki / "admin.pem").write_text("ADMIN")   # must not be copied
    (pki / "cacert.key").write_text("CAKEY")   # must not be copied
    cacert = tmp_path / "tls" / "cacert.pem"
    cacert.parent.mkdir()
    cacert.write_text("CA")
    mtls = tmp_path / "management" / "mtls"
    monkeypatch.setattr(serve_mod, "DEFAULT_MGMT_MTLS_DIR", mtls)

    serve_mod._stage_management_mtls(pki, cacert)

    assert (mtls / "ui-user.pem").read_text() == "UICERT"
    assert (mtls / "ui-user.key").read_text() == "UIKEY"
    assert (mtls / "cacert.pem").read_text() == "CA"
    # the admin identity and CA key are never exposed to the UI's volume
    assert not (mtls / "admin.pem").exists()
    assert not (mtls / "cacert.key").exists()
    assert stat_mod.S_IMODE((mtls / "ui-user.key").stat().st_mode) == 0o600


def test_stage_management_mtls_skips_when_sources_absent(tmp_path, monkeypatch):
    """Operator-supplied server TLS (no minted ui-user) → nothing to stage."""
    from nc_backup import serve as serve_mod

    mtls = tmp_path / "mtls"
    monkeypatch.setattr(serve_mod, "DEFAULT_MGMT_MTLS_DIR", mtls)
    serve_mod._stage_management_mtls(tmp_path / "empty-pki", tmp_path / "nope.pem")
    assert not mtls.exists()


def _dump_service(service) -> str:
    import yaml

    return yaml.safe_dump(service.model_dump(mode="json"))


# ---- management (serve-ui) selection ----------------------------------------


def _service_file(tmp_path, mgmt):
    import yaml
    from nc_backup.config import ServiceConfig
    p = tmp_path / "config.yaml"
    svc = ServiceConfig.model_validate({"management": mgmt})
    p.write_text(yaml.safe_dump(svc.model_dump(mode="json")))
    return p


def test_serve_ui_noop_when_disabled(tmp_path, monkeypatch):
    from nc_backup import serve as serve_mod
    from nc_backup.serve import serve_management
    started = []
    monkeypatch.setattr(serve_mod, "_listen_sockets", lambda h, p: started.append((h, p)))
    serve_management(_service_file(tmp_path, {"enabled": False}))
    assert started == []  # disabled → never binds a socket


def test_listen_sockets_ipv6_wildcard_is_dual_stack():
    """An IPv6 wildcard ('::') binds one dual-stack socket (IPV6_V6ONLY=0) so it
    also accepts IPv4 — the fix for the UI refusing remote IPv4 clients."""
    import socket

    from nc_backup.serve import _listen_sockets

    socks = _listen_sockets("::", 0)  # port 0 → ephemeral, no conflict
    try:
        assert len(socks) == 1
        assert socks[0].family == socket.AF_INET6
        assert socks[0].getsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY) == 0
    finally:
        for s in socks:
            s.close()


def test_serve_ui_https_without_cert_exits(tmp_path):
    from nc_backup.serve import serve_management
    p = _service_file(tmp_path, {"enabled": True, "https": True})  # no tls cert
    with pytest.raises(SystemExit):
        serve_management(p)


def test_serve_ui_https_uses_shared_cert(tmp_path, monkeypatch):
    import yaml
    from nc_backup.config import ServiceConfig
    from nc_backup.serve import serve_management

    # a service with the shared tls cert set (files must exist) + management https on
    cert = tmp_path / "server.pem"; cert.write_text("x")
    key = tmp_path / "server.key"; key.write_text("x")
    cacert = tmp_path / "cacert.pem"; cacert.write_text("x")
    p = tmp_path / "config.yaml"
    svc = ServiceConfig.model_validate({
        "tls": {"cert": str(cert), "key": str(key), "cacert": str(cacert)},
        "management": {"enabled": True, "https": True,
                      "servers": [{"id": "s", "label": "S", "url": "https://x",
                                   "cert": "/c", "key": "/k", "cacert": "/ca"}]},
    })
    p.write_text(yaml.safe_dump(svc.model_dump(mode="json")))
    captured = _stub_ui_server(monkeypatch)
    # avoid building real ssl contexts from fake server-side cert paths
    from nc_backup.management import app as mgmtapp
    monkeypatch.setattr(mgmtapp, "_ssl_context", lambda *a, **k: None)
    serve_management(p)
    assert captured["config"].ssl_certfile == str(cert)
    assert captured["config"].ssl_keyfile == str(key)
    assert captured["sockets"] == []  # bound via _listen_sockets, not host


def test_serve_ui_hashes_password_and_generates_session_secret(tmp_path, monkeypatch):
    import yaml
    from nc_backup import passwords
    from nc_backup.config import ServiceConfig, load_service_config
    from nc_backup.serve import serve_management

    p = tmp_path / "config.yaml"
    svc = ServiceConfig.model_validate({
        "management": {"enabled": True, "https": False,  # plaintext pw, no session_secret
                      "auth": {"mode": "local", "local": {"username": "admin", "password": "changeme"}}},
    })
    p.write_text(yaml.safe_dump(svc.model_dump(mode="json")))
    _stub_ui_server(monkeypatch)
    serve_management(p)

    reloaded = load_service_config(p)
    stored = reloaded.management.auth.local.password
    assert passwords.is_hashed(stored)                       # plaintext hashed + written back
    assert passwords.verify_password("changeme", stored)     # still verifies
    assert reloaded.management.session_secret                 # generated + persisted
    secret1 = reloaded.management.session_secret

    # Idempotent: a second start doesn't re-hash or regenerate.
    serve_management(p)
    reloaded2 = load_service_config(p)
    assert reloaded2.management.auth.local.password == stored
    assert reloaded2.management.session_secret == secret1


def test_serve_ui_persists_only_management(tmp_path, monkeypatch):
    import yaml
    from nc_backup.config import ServiceConfig, load_service_config
    from nc_backup.serve import serve_management

    p = tmp_path / "config.yaml"
    svc = ServiceConfig.model_validate({
        "tls": {"server_names": ["keep.example"]},
        "backup_server": {"backup": {"dir": "/keep-backup"}},
        "management": {"enabled": True, "https": False,
                      "auth": {"mode": "local", "local": {"username": "a", "password": "p"}}},
    })
    p.write_text(yaml.safe_dump(svc.model_dump(mode="json")))
    _stub_ui_server(monkeypatch)
    serve_management(p)
    got = load_service_config(p)
    assert got.tls.server_names == ["keep.example"]        # other sections preserved
    assert str(got.backup_server.backup.dir) == "/keep-backup"


def test_shutdown_cancelled_filter_drops_only_shutdown_noise():
    """When the graceful-shutdown timeout force-cancels a lingering SSE connection
    on Ctrl+C, uvicorn logs it at ERROR twice — a one-line "Cancel N running
    task(s), timeout graceful shutdown exceeded" and an "Exception in ASGI
    application" CancelledError traceback. The filter drops both (matched by the
    shared "graceful shutdown exceeded" marker) and nothing else."""
    import asyncio
    import sys

    from nc_backup.serve import _ShutdownCancelledFilter

    flt = _ShutdownCancelledFilter()

    def record(exc):
        try:
            raise exc
        except BaseException:
            return logging.LogRecord(
                "uvicorn.error", logging.ERROR, __file__, 1,
                "Exception in ASGI application\n", None, sys.exc_info(),
            )

    shutdown = asyncio.CancelledError(
        "Task cancelled, timeout graceful shutdown exceeded"
    )
    assert flt.filter(record(shutdown)) is False  # traceback dropped
    assert flt.filter(record(asyncio.CancelledError())) is True  # other cancels kept
    assert flt.filter(record(RuntimeError("boom"))) is True  # real errors kept
    # The one-line ERROR (no exc_info) for the same event is dropped too.
    one_liner = logging.LogRecord(
        "uvicorn.error", logging.ERROR, __file__, 1,
        "Cancel 1 running task(s), timeout graceful shutdown exceeded", None, None,
    )
    assert flt.filter(one_liner) is False  # dropped
    plain = logging.LogRecord(
        "uvicorn.error", logging.INFO, __file__, 1, "Shutting down", None, None
    )
    assert flt.filter(plain) is True  # unrelated records kept
