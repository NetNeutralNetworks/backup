"""mTLS transport + authorization tests over a real HTTPS listener.

Stands up the real ASGI app behind a real uvicorn HTTPS listener in a
background thread, with the session-scoped throwaway PKI from conftest
(generated with nc_backup.ca itself), and exercises the boundary: HTTPS rejects
no-cert clients at the handshake; only the three fixed client certs
(admin/ui/metrics) authenticate; the admin cert is a superuser; the ui cert
carries a per-user role via a signed assertion (and is rejected without one);
the metrics cert reaches only the /metrics/* router.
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
from joserfc import jwt
from joserfc.jwk import OKPKey

from nc_backup import config as config_mod
from nc_backup.api import create_api_app
from nc_backup.config import (
    ADMIN_CN,
    ApiConfig,
    AppConfig,
    BackupRepository,
    CoreConfig,
    RepositoriesConfig,
)
from nc_backup.auth.security import ASSERTION_ALG, ASSERTION_AUD, ASSERTION_HEADER
from nc_backup.serve import https_config


# The server names the test apps accept in an assertion's `server` claim —
# clients reach the listener as 127.0.0.1.
_SERVERS = frozenset({"127.0.0.1"})


def _mint_assertion(
    certs, *, sub="alice", role="operator", key="gateway.key", server="127.0.0.1"
):
    """Sign a user assertion with the given key, as the gateway does."""
    signing_key = OKPKey.import_key(pathlib.Path(certs[key]).read_bytes())
    now = int(time.time())
    return jwt.encode(
        {"alg": ASSERTION_ALG, "typ": "JWT"},
        {
            "sub": sub,
            "role": role,
            "aud": ASSERTION_AUD,
            "server": server,
            "iat": now,
            "exp": now + 120,
        },
        signing_key,
        algorithms=[ASSERTION_ALG],
    )


def _op_headers(certs, role="operator"):
    """The ui gateway's assertion header for a given role."""
    return {ASSERTION_HEADER: _mint_assertion(certs, role=role)}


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


def _app():
    return create_api_app(
        config=AppConfig(config=CoreConfig(api=ApiConfig())),
        assertion_servers=_SERVERS,
    )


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
    # https_config reads the fixed paths; stage the throwaway PKI there. One CA
    # plays both the server CA and the client CA here — the split-CA case is
    # exercised separately below.
    for dst, src in (
        (config_mod.server_cert(), certs["server.crt"]),
        (config_mod.server_key(), certs["server.key"]),
        (config_mod.ca_cert(), certs["ca.crt"]),
        (config_mod.client_ca_cert(), certs["ca.crt"]),
    ):
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(pathlib.Path(src).read_bytes())
    sock, port = _tcp_socket()
    cfg = https_config(app, "127.0.0.1", port, log_level="warning")
    return _ServerThread(cfg, [sock]), port


# ---- transport / the three fixed identities ---------------------------------


def test_https_admin_cert_ok(certs):
    server, port = _serve_https(_app(), certs)
    with server:
        with httpx.Client(verify=_ctx(certs, "admin")) as c:
            r = c.get(f"https://127.0.0.1:{port}/health")
    assert r.status_code == 200


def test_https_without_client_cert_refused(certs):
    server, port = _serve_https(_app(), certs)
    with server:
        with httpx.Client(verify=_ctx(certs, None)) as c:
            with pytest.raises((httpx.ConnectError, httpx.TransportError)):
                c.get(f"https://127.0.0.1:{port}/health")


@pytest.mark.parametrize("mtls", [True, False])  # API and gateway listeners
def test_https_refuses_tls12(certs, mtls):
    _serve_https(_app(), certs)  # stage the PKI
    sock, port = _tcp_socket()
    cfg = https_config(_app(), "127.0.0.1", port, "warning", mtls=mtls)
    with _ServerThread(cfg, [sock]):
        ctx = _ctx(certs, "admin")
        ctx.maximum_version = ssl.TLSVersion.TLSv1_2
        with httpx.Client(verify=ctx) as c:
            with pytest.raises((httpx.ConnectError, httpx.TransportError)):
                c.get(f"https://127.0.0.1:{port}/health")


def test_split_cas_verify_independently(certs):
    """With distinct server and client CAs, the listener presents a cert from
    the server CA and authenticates clients against the client CA — neither
    anchor is accepted in the other role."""
    from nc_backup.cli.ca import generate_ca, issue_client_cert, issue_server_cert

    server_ca, server_ca_key = generate_ca("test server CA", days=2)
    server_cert, server_key = issue_server_cert(
        server_ca.encode(), server_ca_key.encode(), "localhost", sans=["127.0.0.1"]
    )
    for dst, pem in (
        (config_mod.server_cert(), server_cert),
        (config_mod.server_key(), server_key),
        (config_mod.ca_cert(), server_ca),
    ):
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text(pem)
    # the client CA is the conftest one, which signed the admin cert
    config_mod.client_ca_cert().parent.mkdir(parents=True, exist_ok=True)
    config_mod.client_ca_cert().write_bytes(pathlib.Path(certs["ca.crt"]).read_bytes())

    sock, port = _tcp_socket()
    base = f"https://127.0.0.1:{port}"
    with _ServerThread(https_config(_app(), "127.0.0.1", port, "warning"), [sock]):
        # admin cert (client CA) + trust in the server CA: works end to end
        ctx = ssl.create_default_context(cadata=server_ca)
        ctx.load_cert_chain(certfile=certs["admin.crt"], keyfile=certs["admin.key"])
        with httpx.Client(verify=ctx) as c:
            assert c.get(f"{base}/health").status_code == 200

        # trusting the client CA for *server* verification fails the handshake
        wrong_anchor = _ctx(certs, "admin")  # trusts certs["ca.crt"]
        with httpx.Client(verify=wrong_anchor) as c:
            with pytest.raises((httpx.ConnectError, httpx.TransportError)):
                c.get(f"{base}/health")

        # a client cert minted by the *server* CA is refused at the handshake
        impostor_cert, impostor_key = issue_client_cert(
            server_ca.encode(), server_ca_key.encode(), ADMIN_CN, days=2
        )
        ctx = ssl.create_default_context(cadata=server_ca)
        ctx.load_cert_chain(
            certfile=str(_write(certs, "impostor.crt", impostor_cert)),
            keyfile=str(_write(certs, "impostor.key", impostor_key)),
        )
        with httpx.Client(verify=ctx) as c:
            with pytest.raises((httpx.ConnectError, httpx.TransportError)):
                c.get(f"{base}/health")


def _write(certs, name: str, pem: str) -> pathlib.Path:
    """Drop an extra PEM next to the session certs (load_cert_chain needs files)."""
    path = pathlib.Path(certs["ca.crt"]).parent / name
    path.write_text(pem)
    return path


def test_https_unauthorized_cert_forbidden(certs):
    # A valid CA-signed cert whose CN is not one of the three fixed identities is
    # authenticated at the TLS layer but rejected at authorization (fail closed).
    server, port = _serve_https(_app(), certs)
    with server:
        with httpx.Client(verify=_ctx(certs, "client")) as c:
            r = c.get(f"https://127.0.0.1:{port}/health")
    assert r.status_code == 403


def test_https_ui_cert_without_assertion_forbidden(certs):
    server, port = _serve_https(_app(), certs)
    with server:
        with httpx.Client(verify=_ctx(certs, "gateway")) as c:
            r = c.get(f"https://127.0.0.1:{port}/health")
    assert r.status_code == 403


def test_https_metrics_cert_reaches_metrics_only(certs):
    server, port = _serve_https(_app(), certs)
    base = f"https://127.0.0.1:{port}"
    with server:
        with httpx.Client(verify=_ctx(certs, "metrics")) as c:
            # the metrics router is reachable...
            assert c.get(f"{base}/api/v1/metrics/prometheus").status_code == 200
            # ...but nothing else (no all.read), /status included.
            assert c.get(f"{base}/api/v1/config").status_code == 403
            assert c.get(f"{base}/api/v1/status").status_code == 403


# ---- admin-only config editing (over real mTLS) ------------------------------


# A stored secret whose value must never appear in any response but the reveal.
_SECRET = "SUPERSECRET-REAL-KEY"


def _rw_app(tmp_path):
    """A servable app whose config persists to a real file (so PUTs succeed).

    The non-admin boundary is exercised with the ui cert + a signed operator
    assertion (inventory.write / catalog.delete, but no config write at all —
    config edits are admin-only).
    """
    cfg = AppConfig(
        config=CoreConfig(
            api=ApiConfig(),
            notifications={
                "enabled": True,
                "provider": {
                    "type": "jira_service_management",
                    "api_key": _SECRET,
                },
            },
        ),
        repositories=RepositoriesConfig(
            repositories=[BackupRepository(name="primary", dir=tmp_path / "backups")]
        ),
    )
    return create_api_app(
        config=cfg,
        config_path=tmp_path / "service.yaml",
        assertion_servers=_SERVERS,
    )


def _put(certs, port, path, body, who, headers=None):
    with httpx.Client(verify=_ctx(certs, who)) as c:
        return c.put(
            f"https://127.0.0.1:{port}{path}", json=body, headers=headers or {}
        )


@pytest.mark.parametrize(
    ("section", "body"),
    [
        ("system", {"max_workers": 3}),
        ("backup", {"misfire_grace_time": 60}),
        ("runner", {"discovery_timeout": 60}),
        ("notifications", {"enabled": False}),
        ("api", {"expose_commands": False}),
    ],
)
def test_non_admin_cannot_edit_any_config_field(certs, tmp_path, section, body):
    # Config writes are admin-only across the board — one path per section.
    server, port = _serve_https(_rw_app(tmp_path), certs)
    with server:
        r = _put(
            certs,
            port,
            f"/api/v1/config/{section}",
            body,
            "gateway",
            _op_headers(certs),
        )
    assert r.status_code == 403
    assert "config.admin" in r.json()["detail"]


def test_non_admin_config_validate_403s_before_validation(certs, tmp_path):
    # The permission gate precedes validation: a body that would fail config
    # validation is answered 403, never a validate result — the config is
    # never even merged for a non-admin. (A syntactically malformed body is
    # rejected by framework JSON parsing before either; that path touches no
    # config and echoes nothing stored.)
    server, port = _serve_https(_rw_app(tmp_path), certs)
    with server:
        with httpx.Client(verify=_ctx(certs, "gateway")) as c:
            r = c.post(
                f"https://127.0.0.1:{port}/api/v1/config/validate",
                json={"bogus": {"nested": 1}},
                headers=_op_headers(certs),
            )
    assert r.status_code == 403
    assert "config.admin" in r.json()["detail"]


def test_non_admin_reads_config_with_secrets_redacted(certs, tmp_path):
    server, port = _serve_https(_rw_app(tmp_path), certs)
    with server:
        with httpx.Client(verify=_ctx(certs, "gateway")) as c:
            r = c.get(
                f"https://127.0.0.1:{port}/api/v1/config",
                headers=_op_headers(certs),
            )
    assert r.status_code == 200
    provider = r.json()["notifications"]["provider"]
    assert provider["api_key"] == "***"
    assert _SECRET not in r.text


# ---- cluster / repository mutations by an authorized non-admin (over mTLS) ---


def test_authorized_non_admin_may_mutate_clusters(certs, tmp_path):
    # Clusters/hypervisors/repositories are managed by the (non-admin) UI, so an
    # operator may create them. The hypervisor-URI injection surface is closed by
    # config validation; host-key *trust* stays admin-only.
    server, port = _serve_https(_rw_app(tmp_path), certs)
    with server:
        with httpx.Client(verify=_ctx(certs, "gateway")) as c:
            r = c.post(
                f"https://127.0.0.1:{port}/api/v1/clusters",
                json={"name": "c1"},
                headers=_op_headers(certs),
            )
    assert r.status_code == 201


def test_authorized_non_admin_may_edit_repository(certs, tmp_path):
    server, port = _serve_https(_rw_app(tmp_path), certs)
    with server:
        with httpx.Client(verify=_ctx(certs, "gateway")) as c:
            r = c.put(
                f"https://127.0.0.1:{port}/api/v1/repositories/primary",
                json={
                    "name": "primary",
                    "dir": str(tmp_path / "backups"),
                    "max_concurrent": 8,
                },
                headers=_op_headers(certs),
            )
    assert r.status_code == 200
    assert r.json()["max_concurrent"] == 8


def test_admin_may_edit_admin_only_section(certs, tmp_path):
    server, port = _serve_https(_rw_app(tmp_path), certs)
    with server:
        r = _put(certs, port, "/api/v1/config/api", {"expose_commands": False}, "admin")
    assert r.status_code == 200
    assert r.json()["expose_commands"] is False


# ---- non-admin may not delete a VM's last backup -----------------------------

_UUID = "11111111-1111-1111-1111-111111111111"


def _seed_chain(backup_dir, rotation, chain):
    d = pathlib.Path(backup_dir) / _UUID / rotation / chain
    d.mkdir(parents=True)
    (d / "vda.full.data").write_text("x")
    (d / "vmconfig.full.xml").write_text("<domain/>")


def _delete_chain(certs, port, rotation, chain, who, headers=None):
    with httpx.Client(verify=_ctx(certs, who)) as c:
        return c.delete(
            f"https://127.0.0.1:{port}/api/v1/vms/{_UUID}/backups/{rotation}/{chain}",
            params={"force": True},
            headers=headers or {},
        )


def test_non_admin_cannot_delete_last_backup(certs, tmp_path):
    _seed_chain(tmp_path / "backups", "2026-07", "c1")  # the only chain
    server, port = _serve_https(_rw_app(tmp_path), certs)
    with server:
        r = _delete_chain(certs, port, "2026-07", "c1", "gateway", _op_headers(certs))
    assert r.status_code == 403
    assert "last backup" in r.text


def test_non_admin_may_delete_non_last_backup(certs, tmp_path):
    _seed_chain(tmp_path / "backups", "2026-07", "c1")
    _seed_chain(
        tmp_path / "backups", "2026-06", "c1"
    )  # two chains → deleting one is ok
    server, port = _serve_https(_rw_app(tmp_path), certs)
    with server:
        r = _delete_chain(certs, port, "2026-06", "c1", "gateway", _op_headers(certs))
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
        with httpx.Client(verify=_ctx(certs, "gateway")) as c:
            r = c.delete(
                f"https://127.0.0.1:{port}/api/v1/vms/{_UUID}/backups",
                params={"force": True},
                headers=_op_headers(certs),
            )
    assert r.status_code == 403


# ---- /status advertises caller permissions to the UI -------------------------


def _status(certs, port, who, headers=None):
    with httpx.Client(verify=_ctx(certs, who)) as c:
        return c.get(
            f"https://127.0.0.1:{port}/api/v1/status", headers=headers or {}
        ).json()


def test_status_reports_caller_permissions(certs, tmp_path):
    server, port = _serve_https(_rw_app(tmp_path), certs)
    with server:
        non_admin = _status(certs, port, "gateway", _op_headers(certs))
        admin = _status(certs, port, "admin")
    # A non-admin (operator) learns its role + permissions; the fixed-identity
    # roster is withheld from it.
    assert non_admin["caller"]["role"] == "operator"
    assert "inventory.write" in non_admin["caller"]["permissions"]
    assert "config.admin" not in non_admin["caller"]["permissions"]
    assert "config.write" not in non_admin["caller"]["permissions"]
    assert "client_identities" not in non_admin["listeners"]
    # The admin cert is a superuser (no named role) and still sees the roster.
    assert admin["caller"]["role"] is None
    assert admin["caller"]["mechanism"] == "admin-cert"
    assert admin["listeners"]["client_identities"]["admin"] == ADMIN_CN


# ---- ui signed assertions (channel-bound, over real mTLS) --------------------


def test_gateway_assertion_grants_role_over_real_tls(certs, tmp_path):
    server, port = _serve_https(_rw_app(tmp_path), certs)
    token = _mint_assertion(certs, role="operator")
    base = f"https://127.0.0.1:{port}"
    with server:
        with httpx.Client(verify=_ctx(certs, "gateway")) as c:
            # The DER peer cert flows through uvicorn and the operator assertion
            # verifies against it: an inventory mutation is allowed.
            r = c.post(
                f"{base}/api/v1/clusters",
                json={"name": "c1"},
                headers={ASSERTION_HEADER: token},
            )
            assert r.status_code == 201
            # Repositories are inventory, not /config: the operator may change
            # one, a viewer may not.
            repo = {"name": "primary", "dir": str(tmp_path / "moved")}
            for role, status in (("viewer", 403), ("operator", 200)):
                r = c.put(
                    f"{base}/api/v1/repositories/primary",
                    json=repo,
                    headers={ASSERTION_HEADER: _mint_assertion(certs, role=role)},
                )
                assert r.status_code == status, (role, r.text)
            # ...but an admin-only trust action is refused (operator lacks it).
            r2 = c.post(
                f"{base}/api/v1/hostkeys/confirm",
                json={"all": True},
                headers={ASSERTION_HEADER: token},
            )
            assert r2.status_code == 403
            # With no assertion the ui cert is rejected outright (fail closed).
            assert c.get(f"{base}/api/v1/status").status_code == 403
