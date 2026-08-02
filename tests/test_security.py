"""Unit tests for the mTLS authorization dependencies (no real TLS)."""

from __future__ import annotations

import datetime
import time
import types

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519
from cryptography.x509.oid import NameOID
from fastapi import HTTPException
from joserfc import jwt
from joserfc.jwk import OctKey, OKPKey
from starlette.requests import Request

from nc_backup.config import (
    ADMIN_CN,
    METRICS_CN,
    GATEWAY_CN,
    ApiConfig,
    AppConfig,
    CoreConfig,
    RbacConfig,
)
from nc_backup.rbac import ALL_PERMISSIONS, BUILTIN_ROLES, Permission
from nc_backup.routers.common import authorize_config_change
from nc_backup.security import (
    _TLS_CERT_EXT,
    _TLS_DER_EXT,
    ASSERTION_AUD,
    ASSERTION_ALG,
    ASSERTION_HEADER,
    CallerIdentity,
    require_perm,
    resolve_identity,
    verify_assertion,
)

_ADMIN_IDENT = CallerIdentity("admin", None, None, ALL_PERMISSIONS, "admin-cert")
_OPERATOR_IDENT = CallerIdentity(
    "op", "op", "operator", BUILTIN_ROLES["operator"], "gateway-assertion"
)

ADMIN = ADMIN_CN

_ABSENT = object()

# The backend's own TLS cert names, as serve.py stashes them on app.state; the
# `server` assertion claim must name one of them.
_SERVERS = frozenset({"backup.test"})


def _req(
    peer_cn=None,
    client=("127.0.0.1", 5000),
    *,
    cert=_ABSENT,
    der=None,
    headers=None,
    rbac=None,
):
    # A CN builds a verified listener cert. With neither a CN nor an explicit
    # `cert=`, ClientCertProtocol's extension key is left absent — a genuine
    # in-process caller (Starlette TestClient). Pass `cert=None` to simulate a
    # request that reached the mTLS listener but presented no certificate.
    if cert is _ABSENT:
        cert = {"subject": ((("commonName", peer_cn),),)} if peer_cn else _ABSENT
    extensions = {} if cert is _ABSENT else {_TLS_CERT_EXT: cert, _TLS_DER_EXT: der}
    api_kwargs = {}
    if rbac is not None:
        api_kwargs["rbac"] = (
            rbac if isinstance(rbac, RbacConfig) else RbacConfig(**rbac)
        )
    api = ApiConfig(**api_kwargs)
    app = types.SimpleNamespace(
        state=types.SimpleNamespace(
            config=AppConfig(config=CoreConfig(api=api)),
            assertion_servers=_SERVERS,
        )
    )
    raw_headers = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
    scope = {
        "type": "http",
        "headers": raw_headers,
        "app": app,
        "client": client,
        "extensions": extensions,
    }
    return Request(scope)


# ---- assertion minting helpers (mirror what the gateway does) ----------------


def _ui_keypair(cn=GATEWAY_CN):
    """(private-key PEM, cert DER) for a fake gateway peer."""
    priv = ed25519.Ed25519PrivateKey.generate()
    priv_pem = priv.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    now = datetime.datetime.now(datetime.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)]))
        .issuer_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "ca")]))
        .public_key(priv.public_key())
        .serial_number(1)
        .not_valid_before(now - datetime.timedelta(minutes=1))
        .not_valid_after(now + datetime.timedelta(days=1))
        .sign(priv, None)
    )
    return priv_pem, cert.public_bytes(serialization.Encoding.DER)


def _mint(
    priv_pem,
    *,
    sub="alice",
    role="operator",
    aud=ASSERTION_AUD,
    alg=ASSERTION_ALG,
    exp_delta=120,
    server="backup.test",
):
    now = int(time.time())
    claims = {"sub": sub, "role": role, "aud": aud, "iat": now, "exp": now + exp_delta}
    if server is not None:
        claims["server"] = server
    return jwt.encode(
        {"alg": alg, "typ": "JWT"},
        claims,
        OKPKey.import_key(priv_pem),
        algorithms=[alg],
    )


def test_client_cert_protocol_captures_and_injects_cert(monkeypatch):
    # The single transport adapter: connection_made captures the peer cert from
    # the transport, and the scope setter injects it into every per-request scope.
    from nc_backup import security

    # Isolate our override from H11Protocol's own connection_made internals.
    monkeypatch.setattr(security.H11Protocol, "connection_made", lambda self, t: None)
    proto = security.ClientCertProtocol.__new__(security.ClientCertProtocol)

    cert = {"subject": ((("commonName", "svc.internal"),),)}
    der = b"\x30\x82fake-der"

    class _SSL:
        def getpeercert(self, binary_form=False):
            return der if binary_form else cert

    class _Transport:
        def get_extra_info(self, name):
            return _SSL() if name == "ssl_object" else None

    proto.connection_made(_Transport())
    assert proto._peer_cert == cert
    assert proto._peer_cert_der == der

    scope = {"type": "http"}
    proto.scope = scope  # triggers the setter
    assert scope["extensions"][security._TLS_CERT_EXT] == cert
    assert scope["extensions"][security._TLS_DER_EXT] == der
    assert proto.scope is scope


# ---- field-level config authorization (authorize_config_change) --------------


def _cfg(**overrides) -> AppConfig:
    return AppConfig(config=CoreConfig(**overrides))


def test_authorize_config_admin_may_change_anything():
    old = _cfg()
    new = _cfg(api=ApiConfig(expose_commands=False))
    # a config.admin caller may change anything → no exception
    authorize_config_change(_ADMIN_IDENT, old, new)


def test_authorize_config_non_admin_whitelisted_ok():
    old = _cfg()
    new = old.model_copy(deep=True)
    new.config.system.max_workers = 4
    new.config.runner.discovery_timeout = 5
    new.config.system.mount_ready_timeout_seconds = (
        1200  # a config.write caller tunes the mount wait
    )
    # no exception: all are on the non-admin whitelist
    authorize_config_change(_OPERATOR_IDENT, old, new)


def test_authorize_config_non_admin_noop_ok():
    old = _cfg()
    # identical config → nothing changed → allowed even for admin-only sections
    authorize_config_change(_OPERATOR_IDENT, old, old.model_copy(deep=True))


def test_authorize_config_non_admin_forbidden_fields():
    old = _cfg()
    new = old.model_copy(deep=True)
    new.config.system.mount_dir = old.config.system.mount_dir / "other"  # admin-only
    new.config.api.expose_commands = False  # whole api is admin-only
    with pytest.raises(HTTPException) as e:
        authorize_config_change(_OPERATOR_IDENT, old, new)
    assert e.value.status_code == 403
    fields = set(e.value.detail["fields"])
    assert fields == {"system.mount_dir", "api.expose_commands"}


# ---- RBAC: resolve_identity + require_perm ----------------------------------


def test_resolve_in_process_is_superuser():
    ident = resolve_identity(_req(peer_cn=None))
    assert ident.mechanism == "in-process"
    assert ident.permissions == ALL_PERMISSIONS
    assert ident.role is None


def test_resolve_admin_cert_is_superuser_and_ignores_header():
    priv, der = _ui_keypair()  # a forged assertion...
    forged = _mint(priv, role="viewer")
    ident = resolve_identity(
        _req(peer_cn=ADMIN, der=der, headers={ASSERTION_HEADER: forged})
    )
    assert ident.mechanism == "admin-cert"
    assert ident.permissions == ALL_PERMISSIONS  # header never consulted


def test_resolve_no_cert_identity_is_403():
    with pytest.raises(HTTPException) as e:
        resolve_identity(_req(cert=None))
    assert e.value.status_code == 403


def test_resolve_gateway_user_with_valid_assertion_gets_role_perms():
    priv, der = _ui_keypair()
    token = _mint(priv, sub="alice", role="operator")
    ident = resolve_identity(
        _req(peer_cn=GATEWAY_CN, der=der, headers={ASSERTION_HEADER: token})
    )
    assert ident.mechanism == "gateway-assertion"
    assert ident.user == "alice"
    assert ident.role == "operator"
    assert ident.has(Permission.BACKUP_RUN)
    assert not ident.has(Permission.CONFIG_ADMIN)


def test_resolve_gateway_user_without_assertion_is_403():
    # A ui cert must carry an assertion — no read-only fallback (fail closed).
    with pytest.raises(HTTPException) as e:
        resolve_identity(_req(peer_cn=GATEWAY_CN))
    assert e.value.status_code == 403


def test_resolve_metrics_cert_gets_metrics_role():
    ident = resolve_identity(_req(peer_cn=METRICS_CN))
    assert ident.mechanism == "metrics-cert"
    assert ident.role == "metrics"
    assert ident.permissions == {Permission.METRICS_READ}
    assert not ident.has(Permission.ALL_READ)  # metrics cert reaches /metrics/* only


def test_resolve_unauthorized_cert_is_403():
    with pytest.raises(HTTPException) as e:
        resolve_identity(_req(peer_cn="stranger"))
    assert e.value.status_code == 403


def test_require_perm_enforces_and_returns_identity():
    priv, der = _ui_keypair()
    token = _mint(priv, role="operator")
    req = _req(peer_cn=GATEWAY_CN, der=der, headers={ASSERTION_HEADER: token})
    dep = require_perm(Permission.BACKUP_RUN)
    # the FastAPI dependency injects the resolved identity; call it directly here
    ident = resolve_identity(req)
    assert dep(ident) is ident
    with pytest.raises(HTTPException) as e:
        require_perm(Permission.CONFIG_ADMIN)(ident)
    assert e.value.status_code == 403


# ---- RBAC: assertion verification negatives (fail closed) -------------------


def test_forged_assertion_over_metrics_cert_is_ignored():
    # The metrics cert may carry the header, but resolve_identity never reads it:
    # the caller keeps the fixed `metrics` role, not the forged one.
    priv, der = _ui_keypair(cn=METRICS_CN)
    forged = _mint(priv, role="admin")
    ident = resolve_identity(
        _req(peer_cn=METRICS_CN, der=der, headers={ASSERTION_HEADER: forged})
    )
    assert ident.role == "metrics"  # fixed role, not the forged "admin"


def test_verify_assertion_rejects_expired_beyond_leeway():
    priv, der = _ui_keypair()
    token = _mint(priv, exp_delta=-100)  # expired well past the 30s leeway
    with pytest.raises(HTTPException) as e:
        verify_assertion(token, der, _SERVERS)
    assert e.value.status_code == 403


def test_verify_assertion_allows_within_leeway():
    priv, der = _ui_keypair()
    token = _mint(priv, exp_delta=-10)  # expired 10s ago, inside 30s leeway
    assert verify_assertion(token, der, _SERVERS) == ("alice", "operator")


def test_verify_assertion_rejects_wrong_aud():
    priv, der = _ui_keypair()
    token = _mint(priv, aud="some-other-service")
    with pytest.raises(HTTPException):
        verify_assertion(token, der, _SERVERS)


def test_verify_assertion_rejects_other_servers_assertion():
    # Audience binding: an assertion minted for another backend (its `server`
    # claim names a host this backend's TLS cert doesn't carry) is rejected.
    priv, der = _ui_keypair()
    token = _mint(priv, server="other-backend.test")
    with pytest.raises(HTTPException) as e:
        verify_assertion(token, der, _SERVERS)
    assert e.value.status_code == 403


def test_verify_assertion_rejects_missing_server_claim():
    priv, der = _ui_keypair()
    token = _mint(priv, server=None)
    with pytest.raises(HTTPException) as e:
        verify_assertion(token, der, _SERVERS)
    assert e.value.status_code == 403


def test_verify_assertion_rejects_wrong_algorithm():
    # An HS256 token (algorithm-confusion attempt) is rejected by the Ed25519 pin.
    now = int(time.time())
    claims = {"sub": "x", "role": "admin", "aud": ASSERTION_AUD, "exp": now + 60}
    hs = jwt.encode(
        {"alg": "HS256", "typ": "JWT"},
        claims,
        OctKey.import_key(b"x" * 32),
        algorithms=["HS256"],
    )
    _, der = _ui_keypair()
    with pytest.raises(HTTPException):
        verify_assertion(hs, der, _SERVERS)


def test_verify_assertion_channel_binding_rejects_foreign_key():
    # A token validly signed by a *different* Ed25519 key than the peer cert's
    # must fail: the signature is bound to the connection's key.
    signer_priv, _ = _ui_keypair()
    _, peer_der = _ui_keypair()  # different key in the peer cert
    token = _mint(signer_priv)
    with pytest.raises(HTTPException):
        verify_assertion(token, peer_der, _SERVERS)


def test_verify_assertion_rejects_garbage():
    _, der = _ui_keypair()
    with pytest.raises(HTTPException):
        verify_assertion("not.a.jwt", der, _SERVERS)


def test_resolve_gateway_user_unknown_role_is_403():
    priv, der = _ui_keypair()
    token = _mint(priv, role="ghost")
    with pytest.raises(HTTPException) as e:
        resolve_identity(
            _req(peer_cn=GATEWAY_CN, der=der, headers={ASSERTION_HEADER: token})
        )
    assert e.value.status_code == 403
