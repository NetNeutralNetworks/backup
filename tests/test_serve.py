import logging
import os

import pytest

from nc_backup import config as cfgmod
from nc_backup.serve import _require_config_dir, serve_api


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


def test_serve_api_exits_when_tls_material_missing(tmp_path):
    # The server does not generate PKI; it must fail fast (with the pki-init
    # hint) when the cert/key/cacert aren't present.
    config_path = tmp_path / "config.yaml"
    service = cfgmod.ApiServiceConfig(
        backup_server={"config": {"system": {"pki": str(tmp_path / "pki")}}},
        tls={
            "cert": str(tmp_path / "tls" / "server.pem"),
            "key": str(tmp_path / "tls" / "server.key"),
            "cacert": str(tmp_path / "tls" / "cacert.pem"),
        },
    )
    import yaml

    config_path.write_text(yaml.safe_dump(service.model_dump(mode="json")))
    with pytest.raises(SystemExit) as excinfo:
        serve_api(config_path)
    assert excinfo.value.code == 1


# ---- management (serve-ui) selection ----------------------------------------


def _service_file(tmp_path, mgmt):
    import yaml
    from nc_backup.config import ManagementServiceConfig

    p = tmp_path / "config.yaml"
    svc = ManagementServiceConfig.model_validate({"management": mgmt})
    p.write_text(yaml.safe_dump(svc.model_dump(mode="json")))
    return p


def test_listen_sockets_ipv6_wildcard_is_dual_stack():
    """An IPv6 wildcard ('::') binds one dual-stack socket (IPV6_V6ONLY=0) so it
    also accepts IPv4, so remote IPv4 UI clients can connect."""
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


def test_serve_ui_without_cert_exits(tmp_path):
    from nc_backup.serve import serve_management

    p = _service_file(tmp_path, {})  # HTTPS-only, but no tls cert
    with pytest.raises(SystemExit):
        serve_management(p)


def test_serve_ui_https_uses_shared_cert(tmp_path, monkeypatch):
    import yaml
    from nc_backup.config import ManagementServiceConfig
    from nc_backup.serve import serve_management

    # a service with the shared tls cert set (files must exist) — management is HTTPS-only
    cert = tmp_path / "server.pem"
    cert.write_text("x")
    key = tmp_path / "server.key"
    key.write_text("x")
    cacert = tmp_path / "cacert.pem"
    cacert.write_text("x")
    p = tmp_path / "config.yaml"
    svc = ManagementServiceConfig.model_validate(
        {
            "tls": {"cert": str(cert), "key": str(key), "cacert": str(cacert)},
            "management": {
                "servers": [
                    {
                        "id": "s",
                        "label": "S",
                        "url": "https://x",
                        "cert": "/c",
                        "key": "/k",
                        "cacert": "/ca",
                    }
                ]
            },
        }
    )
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
    from nc_backup.config import ManagementServiceConfig, load_management_config
    from nc_backup.serve import serve_management

    cert = tmp_path / "server.pem"
    cert.write_text("x")
    key = tmp_path / "server.key"
    key.write_text("x")
    cacert = tmp_path / "cacert.pem"
    cacert.write_text("x")
    p = tmp_path / "config.yaml"
    svc = ManagementServiceConfig.model_validate(
        {
            "tls": {"cert": str(cert), "key": str(key), "cacert": str(cacert)},
            "management": {  # plaintext pw, no session_secret
                "auth": {
                    "mode": "local",
                    "local": {"users": [{"username": "admin", "password": "changeme"}]},
                }
            },
        }
    )
    p.write_text(yaml.safe_dump(svc.model_dump(mode="json")))
    _stub_ui_server(monkeypatch)
    serve_management(p)

    reloaded = load_management_config(p)
    stored = reloaded.management.auth.local.users[0].password
    assert passwords.is_hashed(stored)  # plaintext hashed + written back
    assert passwords.verify_password("changeme", stored)  # still verifies
    assert reloaded.management.session_secret  # generated + persisted
    secret1 = reloaded.management.session_secret

    # Idempotent: a second start doesn't re-hash or regenerate.
    serve_management(p)
    reloaded2 = load_management_config(p)
    assert reloaded2.management.auth.local.users[0].password == stored
    assert reloaded2.management.session_secret == secret1


def test_serve_ui_hardening_preserves_tls(tmp_path, monkeypatch):
    # serve-ui hardens (writes) only the `management` section; the co-resident
    # `tls` section in the management file is preserved.
    import yaml
    from nc_backup.config import ManagementServiceConfig, load_management_config
    from nc_backup.serve import serve_management

    cert = tmp_path / "server.pem"
    cert.write_text("x")
    key = tmp_path / "server.key"
    key.write_text("x")
    cacert = tmp_path / "cacert.pem"
    cacert.write_text("x")
    p = tmp_path / "config.yaml"
    svc = ManagementServiceConfig.model_validate(
        {
            "tls": {
                "cert": str(cert),
                "key": str(key),
                "cacert": str(cacert),
                "server_names": ["keep.example"],
            },
            "management": {
                "auth": {
                    "mode": "local",
                    "local": {"users": [{"username": "a", "password": "p"}]},
                }
            },
        }
    )
    p.write_text(yaml.safe_dump(svc.model_dump(mode="json")))
    _stub_ui_server(monkeypatch)
    serve_management(p)
    got = load_management_config(p)
    assert got.tls.server_names == ["keep.example"]  # tls preserved across harden
    assert got.management.session_secret  # management section was written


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
                "uvicorn.error",
                logging.ERROR,
                __file__,
                1,
                "Exception in ASGI application\n",
                None,
                sys.exc_info(),
            )

    shutdown = asyncio.CancelledError(
        "Task cancelled, timeout graceful shutdown exceeded"
    )
    assert flt.filter(record(shutdown)) is False  # traceback dropped
    assert flt.filter(record(asyncio.CancelledError())) is True  # other cancels kept
    assert flt.filter(record(RuntimeError("boom"))) is True  # real errors kept
    # The one-line ERROR (no exc_info) for the same event is dropped too.
    one_liner = logging.LogRecord(
        "uvicorn.error",
        logging.ERROR,
        __file__,
        1,
        "Cancel 1 running task(s), timeout graceful shutdown exceeded",
        None,
        None,
    )
    assert flt.filter(one_liner) is False  # dropped
    plain = logging.LogRecord(
        "uvicorn.error", logging.INFO, __file__, 1, "Shutting down", None, None
    )
    assert flt.filter(plain) is True  # unrelated records kept
