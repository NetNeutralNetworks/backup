"""Unit tests for the mTLS authorization dependencies (no real TLS)."""

from __future__ import annotations

import types

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from nc_backup.config import ApiConfig, AppConfig
from nc_backup.security import peer_is_loopback, require_admin_local, require_client

ADMIN = "nc-backup-admin"


def _req(peer_cn=None, client=("127.0.0.1", 5000), *, admin_cn=ADMIN, allowed=None):
    cert = {"subject": ((("commonName", peer_cn),),)} if peer_cn else None
    app = types.SimpleNamespace(
        state=types.SimpleNamespace(
            config=AppConfig(
                api=ApiConfig(admin_cn=admin_cn, allowed_clients=allowed or [])
            )
        )
    )
    scope = {
        "type": "http",
        "headers": [],
        "app": app,
        "client": client,
        "extensions": {"tls_client_cert": cert},
    }
    return Request(scope)


def test_peer_is_loopback():
    assert peer_is_loopback(_req(client=("127.0.0.1", 1))) is True
    assert peer_is_loopback(_req(client=("::1", 1))) is True
    assert peer_is_loopback(_req(client=("10.0.0.5", 1))) is False
    assert peer_is_loopback(_req(client=None)) is False


def test_require_client_variants():
    # no cert (in-process TestClient) → allowed
    assert require_client(_req(peer_cn=None)) is None
    # admin always allowed, even with a restrictive allowlist
    assert require_client(_req(peer_cn=ADMIN, allowed=["other"])) == ADMIN
    # empty allowlist → any CA-signed cert
    assert require_client(_req(peer_cn="dash", allowed=[])) == "dash"
    # allowlisted CN ok
    assert require_client(_req(peer_cn="dash", allowed=["dash"])) == "dash"
    # not in allowlist → 403
    with pytest.raises(HTTPException) as e:
        require_client(_req(peer_cn="dash", allowed=["other"]))
    assert e.value.status_code == 403


def test_require_admin_local():
    # admin from loopback → ok
    assert require_admin_local(_req(peer_cn=ADMIN, client=("127.0.0.1", 1))) == ADMIN
    # admin from a non-loopback address → 403
    with pytest.raises(HTTPException) as e:
        require_admin_local(_req(peer_cn=ADMIN, client=("10.0.0.5", 1)))
    assert e.value.status_code == 403
    assert "localhost" in e.value.detail
    # non-admin from loopback → 403
    with pytest.raises(HTTPException) as e:
        require_admin_local(_req(peer_cn="dash", client=("127.0.0.1", 1)))
    assert e.value.status_code == 403
    assert "admin certificate" in e.value.detail
    # no cert at all → 403
    with pytest.raises(HTTPException):
        require_admin_local(_req(peer_cn=None, client=("127.0.0.1", 1)))


def test_require_admin():
    from nc_backup.security import require_admin

    # no cert (in-process TestClient) → allowed
    assert require_admin(_req(peer_cn=None)) is None
    # the admin cert works from anywhere (unlike require_admin_local)
    assert require_admin(_req(peer_cn=ADMIN, client=("10.0.0.5", 1))) == ADMIN
    # any other authorized client is still not an admin
    with pytest.raises(HTTPException) as e:
        require_admin(_req(peer_cn="dash", client=("127.0.0.1", 1)))
    assert e.value.status_code == 403
