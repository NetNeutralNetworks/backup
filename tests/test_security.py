"""Unit tests for the mTLS authorization dependencies (no real TLS)."""

from __future__ import annotations

import types

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from nc_backup.config import UI_USER_CN, ApiConfig, AppConfig, CoreConfig
from nc_backup.routers.common import authorize_config_change
from nc_backup.security import (
    _TLS_CERT_EXT,
    is_admin,
    require_admin,
    require_client,
)

ADMIN = "nc-backup-admin"

_ABSENT = object()


def _req(
    peer_cn=None,
    client=("127.0.0.1", 5000),
    *,
    admin_cn=ADMIN,
    allowed=None,
    cert=_ABSENT,
):
    # A CN builds a verified listener cert. With neither a CN nor an explicit
    # `cert=`, ClientCertProtocol's extension key is left absent — a genuine
    # in-process caller (Starlette TestClient). Pass `cert=None` to simulate a
    # request that reached the mTLS listener but presented no certificate.
    if cert is _ABSENT:
        cert = {"subject": ((("commonName", peer_cn),),)} if peer_cn else _ABSENT
    extensions = {} if cert is _ABSENT else {_TLS_CERT_EXT: cert}
    app = types.SimpleNamespace(
        state=types.SimpleNamespace(
            config=AppConfig(
                config=CoreConfig(
                    api=ApiConfig(admin_cn=admin_cn, allowed_clients=allowed or [])
                )
            )
        )
    )
    scope = {
        "type": "http",
        "headers": [],
        "app": app,
        "client": client,
        "extensions": extensions,
    }
    return Request(scope)


def test_require_client_variants():
    # no cert (in-process TestClient) → allowed
    assert require_client(_req(peer_cn=None)) is None
    # admin always allowed, even with a restrictive allowlist
    assert require_client(_req(peer_cn=ADMIN, allowed=["other"])) == ADMIN
    # ui-user is a built-in identity: always allowed, even with an empty allowlist
    assert require_client(_req(peer_cn=UI_USER_CN, allowed=[])) == UI_USER_CN
    # empty allowlist → any non-built-in CA-signed cert is rejected (fail closed)
    with pytest.raises(HTTPException) as e0:
        require_client(_req(peer_cn="dash", allowed=[]))
    assert e0.value.status_code == 403
    # allowlisted CN ok
    assert require_client(_req(peer_cn="dash", allowed=["dash"])) == "dash"
    # not in allowlist → 403
    with pytest.raises(HTTPException) as e:
        require_client(_req(peer_cn="dash", allowed=["other"]))
    assert e.value.status_code == 403


def test_require_admin():
    # no cert (in-process TestClient) → allowed
    assert require_admin(_req(peer_cn=None)) is None
    # the admin cert works from anywhere
    assert require_admin(_req(peer_cn=ADMIN, client=("10.0.0.5", 1))) == ADMIN
    # any other authorized client is still not an admin
    with pytest.raises(HTTPException) as e:
        require_admin(_req(peer_cn="dash", client=("127.0.0.1", 1)))
    assert e.value.status_code == 403


def test_is_admin():
    assert is_admin(_req(peer_cn=None)) is True  # in-process → trusted
    assert is_admin(_req(peer_cn=ADMIN)) is True
    # a merely-allowed client is not an admin, even when it's in allowed_clients
    assert is_admin(_req(peer_cn="dash", allowed=["dash"])) is False


def test_certless_listener_request_is_untrusted():
    # A request that reached the mTLS listener (extension key present) but carries
    # no cert is denied / non-admin — not silently trusted as in-process. Can't
    # happen under CERT_REQUIRED today; this keeps the trust decision fail-safe.
    with pytest.raises(HTTPException) as e:
        require_client(_req(cert=None))
    assert e.value.status_code == 403
    assert is_admin(_req(cert=None)) is False
    with pytest.raises(HTTPException):
        require_admin(_req(cert=None))


def test_client_cert_protocol_captures_and_injects_cert(monkeypatch):
    # The single transport adapter: connection_made captures the peer cert from
    # the transport, and the scope setter injects it into every per-request scope.
    from nc_backup import security

    # Isolate our override from H11Protocol's own connection_made internals.
    monkeypatch.setattr(security.H11Protocol, "connection_made", lambda self, t: None)
    proto = security.ClientCertProtocol.__new__(security.ClientCertProtocol)

    cert = {"subject": ((("commonName", "svc.internal"),),)}

    class _SSL:
        def getpeercert(self):
            return cert

    class _Transport:
        def get_extra_info(self, name):
            return _SSL() if name == "ssl_object" else None

    proto.connection_made(_Transport())
    assert proto._peer_cert == cert

    scope = {"type": "http"}
    proto.scope = scope  # triggers the setter
    assert scope["extensions"][security._TLS_CERT_EXT] == cert
    assert proto.scope is scope


# ---- field-level config authorization (authorize_config_change) --------------


def _cfg(**overrides) -> AppConfig:
    return AppConfig(config=CoreConfig(**overrides))


def test_authorize_config_admin_may_change_anything():
    old = _cfg()
    new = _cfg(api=ApiConfig(admin_cn=ADMIN, expose_commands=False))
    # in-process caller (no cert) is trusted-as-admin → no exception
    authorize_config_change(_req(peer_cn=None), old, new)
    # the real admin cert → no exception
    authorize_config_change(_req(peer_cn=ADMIN), old, new)


def test_authorize_config_non_admin_whitelisted_ok():
    old = _cfg()
    new = old.model_copy(deep=True)
    new.config.system.max_workers = 4
    new.config.runner.discovery_timeout = 5
    new.config.system.mount_ready_timeout_seconds = (
        1200  # non-admins tune the mount wait
    )
    # no exception: all are on the non-admin whitelist
    authorize_config_change(_req(peer_cn="dash"), old, new)


def test_authorize_config_non_admin_noop_ok():
    old = _cfg()
    # identical config → nothing changed → allowed even for admin-only sections
    authorize_config_change(_req(peer_cn="dash"), old, old.model_copy(deep=True))


def test_authorize_config_non_admin_forbidden_fields():
    old = _cfg()
    new = old.model_copy(deep=True)
    new.config.system.pki = old.config.system.pki.parent / "other-pki"  # admin-only
    new.config.api.expose_commands = False  # whole api is admin-only
    with pytest.raises(HTTPException) as e:
        authorize_config_change(_req(peer_cn="dash"), old, new)
    assert e.value.status_code == 403
    fields = set(e.value.detail["fields"])
    assert fields == {"system.pki", "api.expose_commands"}
