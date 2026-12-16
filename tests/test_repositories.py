"""The repositories REST resource: usage-augmented reads + CRUD (any client)."""

from __future__ import annotations

import threading
import types

import pytest
from fastapi import HTTPException
from starlette.requests import Request
from starlette.testclient import TestClient

from nc_backup.api import create_api_app
from nc_backup.auth.security import _TLS_CERT_EXT
from nc_backup.config import ApiConfig, AppConfig, BackupRepository, CoreConfig
from nc_backup.routers import repositories as repo_router


def _app(tmp_path, repos=None, default=None, clusters=None):
    cfg = AppConfig(
        repositories={
            "repositories": repos or [{"name": "primary", "dir": str(tmp_path / "a")}],
            "default_repository": default,
        },
        clusters=clusters or [],
    )
    return create_api_app(config=cfg, config_path=tmp_path / "config.yaml")


# ---- reads ------------------------------------------------------------------


def test_list_includes_usage_and_default_flag(tmp_path):
    c = TestClient(_app(tmp_path))
    repos = c.get("/api/v1/repositories").json()["repositories"]
    assert [r["name"] for r in repos] == ["primary"]
    r = repos[0]
    # usage fields folded in from the former /storage endpoint
    assert {"total_bytes", "used_bytes", "free_bytes"} <= r.keys()
    assert r["default"] is True and r["max_concurrent"] == 4
    assert "vms" not in r  # only with ?vms=true


def test_get_one_and_unknown_404(tmp_path):
    c = TestClient(_app(tmp_path))
    assert c.get("/api/v1/repositories/primary").json()["name"] == "primary"
    assert c.get("/api/v1/repositories/nope").status_code == 404


def test_storage_endpoint_removed(tmp_path):
    assert TestClient(_app(tmp_path)).get("/api/v1/storage").status_code == 404


# ---- CRUD (admin via in-process TestClient) ---------------------------------


def test_add_lists_and_rejects_duplicate(tmp_path):
    c = TestClient(
        _app(tmp_path, default="primary")
    )  # default set so a 2nd repo is valid
    resp = c.post(
        "/api/v1/repositories",
        json={"name": "archive", "dir": str(tmp_path / "b"), "max_concurrent": 2},
    )
    assert resp.status_code == 201
    names = [r["name"] for r in c.get("/api/v1/repositories").json()["repositories"]]
    assert names == ["primary", "archive"]
    # duplicate name
    dup = c.post(
        "/api/v1/repositories", json={"name": "archive", "dir": str(tmp_path / "c")}
    )
    assert dup.status_code == 409


def test_add_rejects_markup_in_name(tmp_path):
    """The name is a display label reaching the SPA and every API client, so it
    is constrained server-side — no client is trusted to sanitize it."""
    c = TestClient(_app(tmp_path, default="primary"))
    for name in ('<img src=x onerror="alert(1)">', "a\nb", "quote'd", 'dq"d'):
        resp = c.post(
            "/api/v1/repositories", json={"name": name, "dir": str(tmp_path / "b")}
        )
        assert resp.status_code == 422, name
    # ordinary names still work
    ok = c.post(
        "/api/v1/repositories", json={"name": "cold storage-2.0", "dir": str(tmp_path)}
    )
    assert ok.status_code == 201


def test_add_relative_dir_rejected(tmp_path):
    resp = TestClient(_app(tmp_path)).post(
        "/api/v1/repositories", json={"name": "rel", "dir": "relative/path"}
    )
    assert resp.status_code == 422


def test_put_updates_and_name_must_match(tmp_path):
    c = TestClient(_app(tmp_path))
    ok = c.put(
        "/api/v1/repositories/primary",
        json={"name": "primary", "dir": str(tmp_path / "moved"), "max_concurrent": 7},
    )
    assert ok.status_code == 200 and ok.json()["max_concurrent"] == 7
    assert c.get("/api/v1/repositories/primary").json()["dir"] == str(
        tmp_path / "moved"
    )
    # body name must match the URL
    bad = c.put(
        "/api/v1/repositories/primary",
        json={"name": "other", "dir": str(tmp_path / "x")},
    )
    assert bad.status_code == 400
    # unknown repo
    missing = c.put(
        "/api/v1/repositories/ghost", json={"name": "ghost", "dir": str(tmp_path / "g")}
    )
    assert missing.status_code == 404


def test_set_default(tmp_path):
    c = TestClient(
        _app(
            tmp_path,
            repos=[
                {"name": "primary", "dir": str(tmp_path / "a")},
                {"name": "archive", "dir": str(tmp_path / "b")},
            ],
            default="primary",
        )
    )
    assert c.put("/api/v1/repositories/archive/default").status_code == 200
    repos = {r["name"]: r for r in c.get("/api/v1/repositories").json()["repositories"]}
    assert repos["archive"]["default"] is True and repos["primary"]["default"] is False
    # unknown name
    assert c.put("/api/v1/repositories/ghost/default").status_code == 404


def test_edit_repository_named_default_is_not_swallowed_by_set_default(tmp_path):
    # Regression: a repository literally named "default" must be editable. The
    # set-default route used to sit at PUT /repositories/default and shadowed
    # PUT /repositories/{name}, so editing the default repo was silently routed
    # to set-default and its max_concurrent change was lost.
    c = TestClient(
        _app(
            tmp_path,
            repos=[
                {"name": "default", "dir": str(tmp_path / "d"), "max_concurrent": 4}
            ],
            default="default",
        )
    )
    r = c.put(
        "/api/v1/repositories/default",
        json={"name": "default", "dir": str(tmp_path / "d"), "max_concurrent": 9},
    )
    assert r.status_code == 200 and r.json()["max_concurrent"] == 9
    assert c.get("/api/v1/repositories/default").json()["max_concurrent"] == 9


def test_delete_removes(tmp_path):
    c = TestClient(
        _app(
            tmp_path,
            repos=[
                {"name": "primary", "dir": str(tmp_path / "a")},
                {"name": "archive", "dir": str(tmp_path / "b")},
            ],
            default="primary",
        )
    )
    assert c.delete("/api/v1/repositories/archive").status_code == 204
    assert [
        r["name"] for r in c.get("/api/v1/repositories").json()["repositories"]
    ] == ["primary"]


def test_delete_refused_when_vm_references_it(tmp_path):
    c = TestClient(
        _app(
            tmp_path,
            repos=[
                {"name": "primary", "dir": str(tmp_path / "a")},
                {"name": "archive", "dir": str(tmp_path / "b")},
            ],
            default="primary",
            clusters=[
                {
                    "name": "c1",
                    "vms": [
                        {
                            "uuid": "a1a1a1a1-1111-1111-1111-111111111111",
                            "repository": "archive",
                        }
                    ],
                }
            ],
        )
    )
    resp = c.delete("/api/v1/repositories/archive")
    assert (
        resp.status_code == 409
        and "a1a1a1a1-1111-1111-1111-111111111111" in resp.json()["detail"]
    )


def test_delete_default_with_others_refused(tmp_path):
    c = TestClient(
        _app(
            tmp_path,
            repos=[
                {"name": "primary", "dir": str(tmp_path / "a")},
                {"name": "archive", "dir": str(tmp_path / "b")},
            ],
            default="primary",
        )
    )
    resp = c.delete("/api/v1/repositories/primary")
    assert resp.status_code == 409 and "default" in resp.json()["detail"]


def test_delete_last_repository_clears_default(tmp_path):
    c = TestClient(_app(tmp_path, default="primary"))
    assert c.delete("/api/v1/repositories/primary").status_code == 204
    assert c.get("/api/v1/repositories").json() == {"repositories": []}


# ---- authorization ----------------------------------------------------------


def test_mutations_allowed_for_non_admin_operator(tmp_path):
    """Repositories are editable by any client holding inventory.write — they are
    outside the /config admin-enforcement. A ui operator (non-superuser) may add
    one."""
    import datetime
    import time

    from cryptography import x509
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ed25519
    from cryptography.x509.oid import NameOID
    from joserfc import jwt
    from joserfc.jwk import OKPKey

    from nc_backup.auth.security import (
        _TLS_DER_EXT,
        ASSERTION_ALG,
        ASSERTION_AUD,
        ASSERTION_HEADER,
    )
    from nc_backup.config import GATEWAY_CN

    # A ui peer cert + a matching operator assertion (channel-bound to its key).
    priv = ed25519.Ed25519PrivateKey.generate()
    now = datetime.datetime.now(datetime.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, GATEWAY_CN)]))
        .issuer_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "ca")]))
        .public_key(priv.public_key())
        .serial_number(1)
        .not_valid_before(now - datetime.timedelta(minutes=1))
        .not_valid_after(now + datetime.timedelta(days=1))
        .sign(priv, None)
    )
    der = cert.public_bytes(serialization.Encoding.DER)
    priv_pem = priv.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    n = int(time.time())
    token = jwt.encode(
        {"alg": ASSERTION_ALG, "typ": "JWT"},
        {
            "sub": "op",
            "role": "operator",
            "aud": ASSERTION_AUD,
            "iat": n,
            "exp": n + 120,
        },
        OKPKey.import_key(priv_pem),
        algorithms=[ASSERTION_ALG],
    )

    app = types.SimpleNamespace(
        state=types.SimpleNamespace(
            config=AppConfig(config=CoreConfig(api=ApiConfig())),
            config_lock=threading.Lock(),
            config_path=None,
            scheduler=None,
        )
    )
    scope = {
        "type": "http",
        "headers": [(ASSERTION_HEADER.encode(), token.encode())],
        "app": app,
        "client": ("10.0.0.9", 1),
        "extensions": {
            _TLS_CERT_EXT: {"subject": ((("commonName", GATEWAY_CN),),)},
            _TLS_DER_EXT: der,
        },
    }
    req = Request(scope)
    # config_path=None makes persist_config raise 400 (not a 403): the write is
    # authorized for the operator, it just has nowhere to persist.
    with pytest.raises(HTTPException) as e:
        repo_router.add_repository(req, BackupRepository(name="x", dir=tmp_path / "x"))
    assert e.value.status_code == 400
