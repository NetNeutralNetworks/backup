"""mTLS transport + admin-only cert issuance tests.

Stands up the real ASGI app behind a real uvicorn HTTPS listener in a
background thread, with the session-scoped throwaway PKI from conftest
(generated with nc_backup.ca itself), and exercises the boundary: HTTPS
rejects no-cert clients at the handshake, enforces the CN/SAN allowlist, and
only the admin cert (from loopback) may mint new client certs.
"""

from __future__ import annotations

import pathlib
import socket
import ssl
import threading
import time

import httpx2 as httpx
import pytest
import uvicorn
from conftest import ADMIN_CN

from nc_backup.api import create_api_app
from nc_backup.config import (
    ApiConfig,
    AppConfig,
    BackupConfig,
    SchedulerConfig,
    TlsConfig,
)
from nc_backup.serve import https_config


class _ServerThread:
    """Run a uvicorn server in a background thread until stopped."""

    def __init__(self, config: uvicorn.Config, sockets: list[socket.socket]) -> None:
        self.server = uvicorn.Server(config)
        self._sockets = sockets
        self._thread = threading.Thread(
            target=self.server.run, kwargs={"sockets": sockets}, daemon=True
        )

    def __enter__(self) -> "_ServerThread":
        self._thread.start()
        deadline = time.monotonic() + 10
        while not self.server.started and time.monotonic() < deadline:
            time.sleep(0.02)
        assert self.server.started, "server did not start"
        return self

    def __exit__(self, *exc: object) -> None:
        self.server.should_exit = True
        self._thread.join(timeout=10)


def _app(allowed=None, *, issuing_certs=None):
    tls = TlsConfig()
    system: dict = {}
    if issuing_certs is not None:
        tls = TlsConfig(
            cert=issuing_certs["server.crt"],
            key=issuing_certs["server.key"],
            cacert=issuing_certs["ca.crt"],
        )
        # Issuance reads the CA (cacert.pem + cacert.key) from system.pki; the
        # certs fixture writes those alongside its other PEMs.
        system = {"pki": str(pathlib.Path(issuing_certs["cacert.pem"]).parent)}
    cfg = AppConfig(
        system=system,
        api=ApiConfig(allowed_clients=allowed or []),
        scheduler=SchedulerConfig(enabled=False),
    )
    return create_api_app(config=cfg, tls=tls)


def _tcp_socket() -> tuple[socket.socket, int]:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(("127.0.0.1", 0))
    return s, s.getsockname()[1]


def _ctx(certs, who: str | None) -> ssl.SSLContext:
    """Client SSL context trusting the test CA, optionally with a client cert."""
    ctx = ssl.create_default_context(cafile=certs["ca.crt"])
    if who:
        ctx.load_cert_chain(certfile=certs[f"{who}.crt"], keyfile=certs[f"{who}.key"])
    return ctx


def _serve_https(app, certs):
    sock, port = _tcp_socket()
    cfg = https_config(
        app,
        "127.0.0.1",
        port,
        TlsConfig(
            cert=certs["server.crt"],
            key=certs["server.key"],
            cacert=certs["ca.crt"],
        ),
        log_level="warning",
    )
    return _ServerThread(cfg, [sock]), port


# ---- transport / allowlist ---------------------------------------------------


def test_https_valid_client_cert_ok(certs):
    server, port = _serve_https(_app(), certs)
    with server:
        with httpx.Client(verify=_ctx(certs, "client")) as c:
            r = c.get(f"https://127.0.0.1:{port}/health")
    assert r.status_code == 200


def test_https_without_client_cert_refused(certs):
    server, port = _serve_https(_app(), certs)
    with server:
        with httpx.Client(verify=_ctx(certs, None)) as c:
            with pytest.raises((httpx.ConnectError, httpx.TransportError)):
                c.get(f"https://127.0.0.1:{port}/health")


def test_https_cn_not_in_allowlist_forbidden(certs):
    server, port = _serve_https(_app(allowed=["someone-else.internal"]), certs)
    with server:
        with httpx.Client(verify=_ctx(certs, "client")) as c:
            r = c.get(f"https://127.0.0.1:{port}/health")
    assert r.status_code == 403


def test_https_cn_in_allowlist_ok(certs):
    server, port = _serve_https(_app(allowed=["dashboard.ncubed.internal"]), certs)
    with server:
        with httpx.Client(verify=_ctx(certs, "client")) as c:
            r = c.get(f"https://127.0.0.1:{port}/health")
    assert r.status_code == 200


def test_admin_cert_always_allowed_even_with_allowlist(certs):
    # admin is allowed to connect regardless of allowed_clients
    server, port = _serve_https(_app(allowed=["someone-else.internal"]), certs)
    with server:
        with httpx.Client(verify=_ctx(certs, "admin")) as c:
            r = c.get(f"https://127.0.0.1:{port}/health")
    assert r.status_code == 200


# ---- admin-only, localhost-only issuance -------------------------------------


def test_admin_issues_over_loopback_then_authenticate(certs, tmp_path):
    server, port = _serve_https(_app(issuing_certs=certs), certs)
    with server:
        with httpx.Client(verify=_ctx(certs, "admin")) as c:
            r = c.post(
                f"https://127.0.0.1:{port}/api/v1/clients",
                json={"cn": "minted.example", "days": 5},
            )
    assert r.status_code == 201
    data = r.json()
    assert "BEGIN CERTIFICATE" in data["cert"] and "PRIVATE KEY" in data["key"]

    (tmp_path / "m.crt").write_text(data["cert"])
    (tmp_path / "m.key").write_text(data["key"])
    mctx = ssl.create_default_context(cafile=certs["ca.crt"])
    mctx.load_cert_chain(
        certfile=str(tmp_path / "m.crt"), keyfile=str(tmp_path / "m.key")
    )

    server2, port2 = _serve_https(_app(issuing_certs=certs), certs)
    with server2:
        with httpx.Client(verify=mctx) as c:
            r = c.get(f"https://127.0.0.1:{port2}/health")
    assert r.status_code == 200


def test_non_admin_cannot_issue(certs):
    server, port = _serve_https(_app(issuing_certs=certs), certs)
    with server:
        with httpx.Client(verify=_ctx(certs, "client")) as c:
            r = c.post(f"https://127.0.0.1:{port}/api/v1/clients", json={"cn": "x"})
    assert r.status_code == 403


def test_cannot_mint_another_admin(certs):
    server, port = _serve_https(_app(issuing_certs=certs), certs)
    with server:
        with httpx.Client(verify=_ctx(certs, "admin")) as c:
            r = c.post(
                f"https://127.0.0.1:{port}/api/v1/clients", json={"cn": ADMIN_CN}
            )
    assert r.status_code == 400


# ---- admin-only config editing (over real mTLS) ------------------------------


def _rw_app(tmp_path):
    """A servable app whose config persists to a real file (so PUTs succeed)."""
    cfg = AppConfig(
        backup=BackupConfig(dir=tmp_path / "backups"),
        api=ApiConfig(allowed_clients=[]),
        scheduler=SchedulerConfig(enabled=False),
    )
    return create_api_app(
        config=cfg, config_path=tmp_path / "service.yaml", tls=TlsConfig()
    )


def _put(certs, port, path, body, who):
    with httpx.Client(verify=_ctx(certs, who)) as c:
        return c.put(f"https://127.0.0.1:{port}{path}", json=body)


def test_non_admin_may_edit_whitelisted_config(certs, tmp_path):
    server, port = _serve_https(_rw_app(tmp_path), certs)
    with server:
        r = _put(certs, port, "/api/v1/config/system", {"max_workers": 3}, "client")
    assert r.status_code == 200
    assert r.json()["max_workers"] == 3


def test_non_admin_may_edit_whole_scheduler_section(certs, tmp_path):
    server, port = _serve_https(_rw_app(tmp_path), certs)
    with server:
        r = _put(
            certs,
            port,
            "/api/v1/config/scheduler",
            {"enabled": True, "misfire_grace_time": 60},
            "client",
        )
    assert r.status_code == 200
    assert r.json()["misfire_grace_time"] == 60


def test_non_admin_cannot_edit_admin_only_field(certs, tmp_path):
    server, port = _serve_https(_rw_app(tmp_path), certs)
    with server:
        r = _put(
            certs, port, "/api/v1/config/system", {"pki": "/tmp/other-pki"}, "client"
        )
    assert r.status_code == 403
    assert "system.pki" in r.json()["detail"]["fields"]


def test_non_admin_cannot_edit_api_section(certs, tmp_path):
    server, port = _serve_https(_rw_app(tmp_path), certs)
    with server:
        r = _put(
            certs, port, "/api/v1/config/api", {"expose_commands": False}, "client"
        )
    assert r.status_code == 403
    assert "api.expose_commands" in r.json()["detail"]["fields"]


def test_admin_may_edit_admin_only_section(certs, tmp_path):
    server, port = _serve_https(_rw_app(tmp_path), certs)
    with server:
        r = _put(
            certs, port, "/api/v1/config/api", {"expose_commands": False}, "admin"
        )
    assert r.status_code == 200
    assert r.json()["expose_commands"] is False


# ---- non-admin may not delete a VM's last backup -----------------------------

_UUID = "11111111-1111-1111-1111-111111111111"


def _seed_chain(backup_dir, rotation, chain):
    d = pathlib.Path(backup_dir) / _UUID / rotation / chain
    d.mkdir(parents=True)
    (d / "vda.full.data").write_text("x")
    (d / "vmconfig.full.xml").write_text("<domain/>")


def _delete_chain(certs, port, rotation, chain, who):
    with httpx.Client(verify=_ctx(certs, who)) as c:
        return c.delete(
            f"https://127.0.0.1:{port}/api/v1/vms/{_UUID}/backups/{rotation}/{chain}",
            params={"force": True},
        )


def test_non_admin_cannot_delete_last_backup(certs, tmp_path):
    _seed_chain(tmp_path / "backups", "2026-07", "c1")  # the only chain
    server, port = _serve_https(_rw_app(tmp_path), certs)
    with server:
        r = _delete_chain(certs, port, "2026-07", "c1", "client")
    assert r.status_code == 403
    assert "last backup" in r.text


def test_non_admin_may_delete_non_last_backup(certs, tmp_path):
    _seed_chain(tmp_path / "backups", "2026-07", "c1")
    _seed_chain(tmp_path / "backups", "2026-06", "c1")  # two chains → deleting one is ok
    server, port = _serve_https(_rw_app(tmp_path), certs)
    with server:
        r = _delete_chain(certs, port, "2026-06", "c1", "client")
    assert r.status_code == 204


def test_admin_may_delete_last_backup(certs, tmp_path):
    _seed_chain(tmp_path / "backups", "2026-07", "c1")  # the only chain
    server, port = _serve_https(_rw_app(tmp_path), certs)
    with server:
        r = _delete_chain(certs, port, "2026-07", "c1", "admin")
    assert r.status_code == 204


def test_non_admin_cannot_prune_all_backups(certs, tmp_path):
    _seed_chain(tmp_path / "backups", "2026-07", "c1")
    server, port = _serve_https(_rw_app(tmp_path), certs)
    with server:
        with httpx.Client(verify=_ctx(certs, "client")) as c:
            r = c.delete(
                f"https://127.0.0.1:{port}/api/v1/vms/{_UUID}/backups",
                params={"force": True},
            )
    assert r.status_code == 403


# ---- /status advertises caller permissions to the UI -------------------------


def _status(certs, port, who):
    with httpx.Client(verify=_ctx(certs, who)) as c:
        return c.get(f"https://127.0.0.1:{port}/api/v1/status").json()


def test_status_reports_caller_permissions(certs, tmp_path):
    server, port = _serve_https(_rw_app(tmp_path), certs)
    with server:
        non_admin = _status(certs, port, "client")
        admin = _status(certs, port, "admin")
    # A non-admin learns it isn't admin + which paths it may edit (and the
    # admin-only roster is withheld from it).
    assert non_admin["caller"]["admin"] is False
    assert "system.max_workers" in non_admin["config_editable_paths"]
    assert "admin_cn" not in non_admin["listeners"]
    # The admin is flagged as such and still sees the roster.
    assert admin["caller"]["admin"] is True
    assert admin["listeners"]["admin_cn"] == ADMIN_CN
