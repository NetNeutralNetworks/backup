import logging
import os

import pytest

from nc_backup import config as cfgmod
from nc_backup.serve import _require_config_dir, serve_api


def _stub_ui_server(monkeypatch):
    """Stop serve_gateway from actually binding/serving.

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
    # hint) when the fixed cert/key/cacert paths hold nothing.
    config_path = tmp_path / "config.yaml"
    service = cfgmod.ApiServiceConfig()
    import yaml

    config_path.write_text(yaml.safe_dump(service.model_dump(mode="json")))
    with pytest.raises(SystemExit) as excinfo:
        serve_api(config_path)
    assert excinfo.value.code == 1


# ---- gateway (serve-gateway) selection --------------------------------------


def _stage_tls(certs):
    """Copy the throwaway PKI to the fixed tls paths serve_* reads."""
    import pathlib

    cfgmod.tls_dir().mkdir(parents=True, exist_ok=True)
    for dst, src in (
        (cfgmod.server_cert(), certs["server.crt"]),
        (cfgmod.server_key(), certs["server.key"]),
        (cfgmod.ca_cert(), certs["cacert.pem"]),
    ):
        dst.write_bytes(pathlib.Path(src).read_bytes())


def _service_file(tmp_path, gateway):
    import yaml
    from nc_backup.config import GatewayServiceConfig

    p = tmp_path / "config.yaml"
    svc = GatewayServiceConfig.model_validate({"gateway": gateway})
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


def test_serve_gateway_without_cert_exits(tmp_path):
    from nc_backup.serve import serve_gateway

    p = _service_file(tmp_path, {})  # HTTPS-only, but no tls cert
    with pytest.raises(SystemExit):
        serve_gateway(p)


def test_serve_gateway_https_uses_shared_cert(tmp_path, monkeypatch, certs):
    import yaml
    from nc_backup.config import GatewayServiceConfig
    from nc_backup.serve import serve_gateway

    # the shared tls cert at the fixed paths — real PEM (serve validates it loads)
    _stage_tls(certs)
    p = tmp_path / "config.yaml"
    svc = GatewayServiceConfig.model_validate(
        {"gateway": {"servers": [{"id": "s", "label": "S", "url": "https://x"}]}}
    )
    p.write_text(yaml.safe_dump(svc.model_dump(mode="json")))
    captured = _stub_ui_server(monkeypatch)
    # avoid building real ssl contexts from absent per-server bundle paths
    from nc_backup.gateway import app as gateway_app

    monkeypatch.setattr(gateway_app, "_ssl_context", lambda *a, **k: None)
    serve_gateway(p)
    assert captured["config"].ssl_certfile == str(cfgmod.server_cert())
    assert captured["config"].ssl_keyfile == str(cfgmod.server_key())
    assert captured["sockets"] == []  # bound via _listen_sockets, not host


def test_serve_gateway_hashes_password_and_generates_session_secret(
    tmp_path, monkeypatch, certs
):
    import yaml
    from nc_backup.auth import passwords
    from nc_backup.config import GatewayServiceConfig, load_gateway_config
    from nc_backup.serve import serve_gateway

    _stage_tls(certs)
    p = tmp_path / "config.yaml"
    svc = GatewayServiceConfig.model_validate(
        {
            "gateway": {  # plaintext pw, no session_secret
                "auth": {
                    "mode": "local",
                    "local": {"users": [{"username": "admin", "password": "changeme"}]},
                }
            },
        }
    )
    p.write_text(yaml.safe_dump(svc.model_dump(mode="json")))
    _stub_ui_server(monkeypatch)
    serve_gateway(p)

    reloaded = load_gateway_config(p)
    stored = reloaded.gateway.auth.local.users[0].password
    assert passwords.is_hashed(stored)  # plaintext hashed + written back
    assert passwords.verify_password("changeme", stored)  # still verifies
    assert reloaded.gateway.session_secret  # generated + persisted
    secret1 = reloaded.gateway.session_secret

    # Idempotent: a second start doesn't re-hash or regenerate.
    serve_gateway(p)
    reloaded2 = load_gateway_config(p)
    assert reloaded2.gateway.auth.local.users[0].password == stored
    assert reloaded2.gateway.session_secret == secret1


def test_serve_gateway_hardening_preserves_tls(tmp_path, monkeypatch, certs):
    # serve-gateway hardens (writes) only the `gateway` section; the co-resident
    # `tls` section in the gateway file is preserved.
    import yaml
    from nc_backup.config import GatewayServiceConfig, load_gateway_config
    from nc_backup.serve import serve_gateway

    _stage_tls(certs)
    p = tmp_path / "config.yaml"
    svc = GatewayServiceConfig.model_validate(
        {
            "tls": {"server_names": ["keep.example"]},
            "gateway": {
                "auth": {
                    "mode": "local",
                    "local": {"users": [{"username": "a", "password": "p"}]},
                }
            },
        }
    )
    p.write_text(yaml.safe_dump(svc.model_dump(mode="json")))
    _stub_ui_server(monkeypatch)
    serve_gateway(p)
    got = load_gateway_config(p)
    assert got.tls.server_names == ["keep.example"]  # tls preserved across harden
    assert got.gateway.session_secret  # gateway section was written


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


def test_health_probe_filter_drops_only_the_probe_line():
    """The container healthcheck GETs /health every 15s; that one access line goes.
    Everything else — other paths, other methods, an unrecognized record shape —
    is kept, so a uvicorn format change costs noise, not missing access logs."""
    from nc_backup.serve import _HealthProbeFilter

    flt = _HealthProbeFilter()

    def access(method, path, status=200):
        return logging.LogRecord(
            "uvicorn.access",
            logging.INFO,
            __file__,
            1,
            '%s - "%s %s HTTP/%s" %d',
            ("127.0.0.1:1234", method, path, "1.1", status),
            None,
        )

    assert flt.filter(access("GET", "/health")) is False  # the passing probe
    assert flt.filter(access("GET", "/health", 503)) is True  # a failing one shows
    assert flt.filter(access("GET", "/api/v1/status")) is True
    assert flt.filter(access("GET", "/healthz")) is True  # not our route
    assert flt.filter(access("POST", "/health")) is True  # not the probe
    unexpected = logging.LogRecord(
        "uvicorn.access", logging.INFO, __file__, 1, "reworded by uvicorn", None, None
    )
    assert flt.filter(unexpected) is True  # fail open


def test_health_probe_lines_survive_at_debug_level():
    """`--log-level debug` is when you want to see the probe, so the filter is
    installed only above debug."""
    from nc_backup.serve import _quiet_health_probes

    log = logging.getLogger("uvicorn.access")
    before = list(log.filters)
    try:
        _quiet_health_probes("DEBUG")
        assert list(log.filters) == before  # kept at debug
        _quiet_health_probes("info")
        assert len(log.filters) == len(before) + 1
    finally:
        log.filters = before
