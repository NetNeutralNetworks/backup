"""Tests for the gateway: multi-server routing + auth gate.

Each per-server httpx client's `send` is monkeypatched, so no live backend is
needed — the tests observe which client handled a request and the upstream path
it was handed (proving the `/s/{id}` prefix is stripped).
"""

from __future__ import annotations

import asyncio
import base64
import json
import pathlib
import re
import time

import httpx2 as httpx
import pytest
from joserfc import jwt
from joserfc.jwk import OKPKey
from starlette.requests import Request
from starlette.responses import RedirectResponse
from starlette.testclient import TestClient

import nc_backup
from nc_backup.config import GatewayConfig, OAuthConfig, server_bundle
from nc_backup.gateway import app as gateway_app
from nc_backup.gateway import fleet as fleet_mod
from nc_backup.gateway.responses import read_body
from nc_backup.auth.security import ASSERTION_ALG, ASSERTION_AUD, ASSERTION_HEADER


_LOOPBACK = ("127.0.0.1", 40000)  # mode=none is granted to loopback peers only


def _cfg(mode="local"):
    return GatewayConfig.model_validate(
        {
            "session_secret": "test-secret-0123456789abcdef0123456789",
            "auth": {
                "mode": mode,
                "local": {
                    "users": [{"username": "admin", "password": "pw", "role": "admin"}]
                },
            },
            "servers": [
                {
                    "id": "a",
                    "label": "A",
                    "url": "https://a.example:8443",
                },
                {
                    "id": "b",
                    "label": "B",
                    "url": "https://b.example:8443",
                },
            ],
        }
    )


@pytest.fixture
def app(monkeypatch):
    # Don't build real SSL contexts from fake cert paths.
    monkeypatch.setattr(gateway_app, "_ssl_context", lambda *a, **k: None)
    return gateway_app.create_app(_cfg())


class _ByteStream(httpx.AsyncByteStream):
    """A one-shot response body so the proxy's `aiter_raw()` can stream it
    (a MockTransport response built with json=/content= is pre-consumed)."""

    def __init__(self, data: bytes) -> None:
        self._data = data

    async def __aiter__(self):
        yield self._data

    async def aclose(self) -> None:
        pass


def _stub_upstreams(app):
    """Swap each backend client for a MockTransport-backed one that records the
    (server_id, upstream_path) it was asked for. The routes close over the same
    `clients` dict, so replacing entries in place is visible to the proxy."""
    calls: list[tuple[str, str]] = []

    def make(server_id, base_url):
        def handler(request):
            calls.append((server_id, request.url.path))
            return httpx.Response(
                200,
                stream=_ByteStream(b'{"ok": "%s"}' % server_id.encode()),
                headers={"content-type": "application/json"},
            )

        return httpx.AsyncClient(
            base_url=base_url, transport=httpx.MockTransport(handler)
        )

    for server_id, client in list(app.state.clients.items()):
        app.state.clients[server_id] = make(server_id, client.base_url)
    return calls


# Gateway-local mutations require a same-origin Origin header, as a browser sends.
_ORIGIN = {"Origin": "https://testserver"}


def _login(client):
    return client.post("/auth/login", json={"username": "admin", "password": "pw"})


def test_health_needs_no_session(app):
    with TestClient(app, base_url="https://testserver") as client:
        response = client.get("/health")
        assert response.status_code == 200 and response.json() == {"status": "ok"}


def test_auth_gate_blocks_before_login(app):
    with TestClient(app, base_url="https://testserver") as client:
        assert client.get("/auth/me").status_code == 401
        assert client.get("/ui/schema").status_code == 401
        assert client.get("/s/a/api/v1/status").status_code == 401
        assert client.get("/s/a/openapi.json").status_code == 401
        assert client.get("/s/a/docs").status_code == 401


def test_login_refuses_an_oversize_body(app):
    with TestClient(app, base_url="https://testserver") as client:
        big = b" " * (16 * 1024) + b"{}"
        assert client.post("/auth/login", content=big).status_code == 413
        assert client.post("/auth/login", content=b"not json").status_code == 400


def test_local_login_logout_flow(app):
    with TestClient(app, base_url="https://testserver") as client:
        assert (
            client.post(
                "/auth/login", json={"username": "admin", "password": "no"}
            ).status_code
            == 401
        )
        assert _login(client).status_code == 200
        body = client.get("/auth/me").json()
        assert body["user"] == "admin" and body["mode"] == "local"
        # The SPA gets the server list from /auth/me (no separate endpoint).
        assert body["servers"] == [
            {"id": "a", "label": "A", "url": "https://a.example:8443"},
            {"id": "b", "label": "B", "url": "https://b.example:8443"},
        ]
        # This gateway's own build, for the footer — not any backend's.
        assert body["version"] == nc_backup.__version__
        assert client.post("/auth/logout", headers=_ORIGIN).status_code == 200
        assert client.get("/auth/me").status_code == 401


def test_auth_me_withholds_the_version_until_authenticated(app):
    """An unauthenticated caller learns nothing about the build."""
    with TestClient(app, base_url="https://testserver") as client:
        body = client.get("/auth/me").json()
        assert "version" not in body


def test_proxy_routes_to_selected_server_and_strips_prefix(app):
    calls = _stub_upstreams(app)
    with TestClient(app, base_url="https://testserver") as tc:
        _login(tc)
        assert tc.get("/s/b/api/v1/status").json()["ok"] == "b"
        assert calls[-1] == ("b", "/api/v1/status")  # prefix stripped
        tc.get("/s/a/health")
        assert calls[-1] == ("a", "/health")


def test_unknown_server_404(app):
    with TestClient(app, base_url="https://testserver") as client:
        _login(client)
        assert client.get("/s/nope/api/v1/status").status_code == 404
        assert client.get("/s/nope/openapi.json").status_code == 404
        assert client.get("/s/nope/docs").status_code == 404


def test_api_docs_page_and_schema_proxy(app):
    calls = _stub_upstreams(app)
    with TestClient(app, base_url="https://testserver") as tc:
        _login(tc)
        assert tc.get("/s/a/openapi.json").status_code == 200
        assert calls[-1] == ("a", "/openapi.json")  # root path, not /api-prefixed
        page = tc.get("/s/a/docs")
        assert page.status_code == 200
        assert page.headers["content-type"].startswith("text/html")
        # The docs page carries its own CSP (no inline script); global CSP elsewhere.
        assert "script-src 'self';" in page.headers["content-security-policy"]
        assert "script-src 'self' 'unsafe-inline'" in tc.get("/auth/me").headers.get(
            "content-security-policy"
        )
        # The assets the shell references resolve through the static mount.
        for asset in ("/vendor/redoc.standalone.js", "/js/docs.js"):
            assert tc.get(asset).status_code == 200, asset


def test_proxy_forwards_content_length_and_disposition(app):
    """A file download must keep its Content-Length + Content-Disposition so the
    browser gets a definite-length, correctly-named download; the headers must
    survive the proxy so framing stays definite-length."""
    body = b"file-body-contents"

    def make(server_id, base_url):
        def handler(request):
            return httpx.Response(
                200,
                stream=_ByteStream(body),
                headers={
                    "content-type": "application/octet-stream",
                    "content-length": str(len(body)),
                    "content-disposition": 'attachment; filename="report.bin"',
                },
            )

        return httpx.AsyncClient(
            base_url=base_url, transport=httpx.MockTransport(handler)
        )

    for server_id, client in list(app.state.clients.items()):
        app.state.clients[server_id] = make(server_id, client.base_url)
    with TestClient(app, base_url="https://testserver") as tc:
        _login(tc)
        r = tc.get("/s/a/api/v1/vms/x/mounts/m/download?path=report.bin")
        assert r.status_code == 200
        assert r.content == body
        assert r.headers["content-length"] == str(len(body))
        assert r.headers["content-disposition"] == 'attachment; filename="report.bin"'


def test_proxy_retries_idempotent_request_on_stale_connection(app):
    """A pooled upstream connection the backend already closed fails on reuse
    before any bytes are sent; a body-less request must transparently retry once
    on a fresh connection instead of surfacing a spurious 502."""
    calls: list[int] = []

    def make(base_url):
        def handler(request):
            calls.append(1)
            if len(calls) == 1:  # first (reused) connection is dead
                raise httpx.RemoteProtocolError(
                    "Server disconnected without sending a response."
                )
            return httpx.Response(
                200,
                stream=_ByteStream(b'{"ok": 1}'),
                headers={"content-type": "application/json"},
            )

        return httpx.AsyncClient(
            base_url=base_url, transport=httpx.MockTransport(handler)
        )

    app.state.clients["a"] = make(app.state.clients["a"].base_url)
    with TestClient(app, base_url="https://testserver") as tc:
        _login(tc)
        r = tc.get("/s/a/api/v1/status")
        assert r.status_code == 200
        assert r.json()["ok"] == 1
        assert len(calls) == 2  # failed once, retried, succeeded


def test_proxy_does_not_retry_request_with_body(app):
    """A request carrying a body streams it straight through (consumed once), so
    it must NOT be retried — the stale-connection error surfaces as a 502."""
    calls: list[int] = []

    def make(base_url):
        def handler(request):
            calls.append(1)
            raise httpx.RemoteProtocolError(
                "Server disconnected without sending a response."
            )

        return httpx.AsyncClient(
            base_url=base_url, transport=httpx.MockTransport(handler)
        )

    app.state.clients["a"] = make(app.state.clients["a"].base_url)
    with TestClient(app, base_url="https://testserver") as tc:
        _login(tc)
        r = tc.post(
            "/s/a/api/v1/schedules/oneoff",
            json={"uuid": "x", "level": "full"},
            headers={"Origin": "https://testserver"},
        )
        assert r.status_code == 502
        assert len(calls) == 1  # no retry for a body-carrying request


@pytest.mark.parametrize(
    "headers",
    [{}, {"Origin": "https://evil.example"}],
    ids=["missing", "foreign"],
)
def test_proxy_mutations_refuse_a_cross_origin_request(app, headers):
    # The mutating proxy is same-origin gated (CSRF): a cross-site form must
    # never reach a backend's mutating API through the session cookie.
    calls: list[int] = []

    def make(base_url):
        def handler(request):
            calls.append(1)
            return httpx.Response(200, json={})

        return httpx.AsyncClient(
            base_url=base_url, transport=httpx.MockTransport(handler)
        )

    app.state.clients["a"] = make(app.state.clients["a"].base_url)
    with TestClient(app, base_url="https://testserver") as tc:
        _login(tc)
        r = tc.post("/s/a/api/v1/schedules/oneoff", json={}, headers=headers)
        assert r.status_code == 403
        assert r.json()["detail"] == "cross-origin request refused"
        assert calls == []  # refused before anything reached the backend
        # reads stay origin-free (test_proxy_retries_idempotent_request_on_
        # stale_connection covers a GET with no Origin through the same route)


def test_session_cookie_is_secure(monkeypatch):
    """The gateway is HTTPS-only, so the session cookie must be marked Secure —
    the browser never sends it over a plaintext channel."""
    monkeypatch.setattr(gateway_app, "_ssl_context", lambda *a, **k: None)
    with TestClient(
        gateway_app.create_app(_cfg()), base_url="https://testserver"
    ) as client:
        resp = _login(client)
        assert resp.status_code == 200
        set_cookie = resp.headers.get("set-cookie", "").lower()
        assert "session=" in set_cookie
        assert "secure" in set_cookie


def test_mode_none_authes_loopback_but_rejects_remote(monkeypatch):
    # `none` (dev only) grants access without a session, but only when the
    # connection peer is loopback — a wide bind must not expose it to the network.
    monkeypatch.setattr(gateway_app, "_ssl_context", lambda *a, **k: None)
    app = gateway_app.create_app(_cfg(mode="none"))
    with TestClient(
        app, base_url="https://testserver", client=("127.0.0.1", 40000)
    ) as local:
        assert local.get("/auth/me").status_code == 200
        assert local.get("/ui/schema").status_code == 200
    with TestClient(
        app, base_url="https://testserver", client=("203.0.113.7", 40000)
    ) as remote:
        assert remote.get("/auth/me").status_code == 401
        assert remote.get("/ui/schema").status_code == 401
        assert remote.get("/s/a/api/v1/status").status_code == 401


def test_mode_none_accepts_ipv4_mapped_ipv6_loopback(monkeypatch):
    # A dual-stack `::` bind reports v4 loopback clients as ::ffff:127.0.0.1.
    monkeypatch.setattr(gateway_app, "_ssl_context", lambda *a, **k: None)
    app = gateway_app.create_app(_cfg(mode="none"))
    with TestClient(
        app, base_url="https://testserver", client=("::ffff:127.0.0.1", 40000)
    ) as client:
        assert client.get("/auth/me").status_code == 200


def test_local_mode_with_no_users_rejects_every_login(monkeypatch):
    # Fail closed: mode=local (the default) with no configured users must not
    # authenticate anyone, and must not crash on a missing local block.
    monkeypatch.setattr(gateway_app, "_ssl_context", lambda *a, **k: None)
    cfg = GatewayConfig.model_validate(
        {
            "session_secret": "test-secret-0123456789abcdef0123456789",
            "auth": {"mode": "local"},
            "servers": [],
        }
    )
    assert cfg.auth.local is None
    with TestClient(
        gateway_app.create_app(cfg), base_url="https://testserver"
    ) as client:
        assert _login(client).status_code == 401
        assert client.get("/auth/me").status_code == 401


def test_local_session_expires_after_idle_timeout(monkeypatch):
    """A local session times out after `session_idle_timeout_minutes` of
    inactivity, but activity slides the clock forward."""
    monkeypatch.setattr(gateway_app, "_ssl_context", lambda *a, **k: None)
    cfg = _cfg()
    cfg.session_idle_timeout_minutes = 30
    clock = {"now": 1_000_000}
    monkeypatch.setattr(gateway_app.time, "time", lambda: clock["now"])
    with TestClient(
        gateway_app.create_app(cfg), base_url="https://testserver"
    ) as client:
        assert _login(client).status_code == 200
        clock["now"] += 20 * 60  # active before the window closes
        assert client.get("/auth/me").status_code == 200  # slides last_seen forward
        clock["now"] += 20 * 60  # 20 min since that request: still inside 30 min
        assert client.get("/auth/me").status_code == 200
        clock["now"] += 31 * 60  # now idle past the timeout
        assert client.get("/auth/me").status_code == 401


def test_local_timeout_zero_disables_expiry(monkeypatch):
    monkeypatch.setattr(gateway_app, "_ssl_context", lambda *a, **k: None)
    cfg = _cfg()
    cfg.session_idle_timeout_minutes = 0  # disabled
    clock = {"now": 1_000_000}
    monkeypatch.setattr(gateway_app.time, "time", lambda: clock["now"])
    with TestClient(
        gateway_app.create_app(cfg), base_url="https://testserver"
    ) as client:
        assert _login(client).status_code == 200
        clock["now"] += 11 * 3600  # hours later, inside the 12 h lifetime
        assert client.get("/auth/me").status_code == 200


def test_responses_are_compressed_but_not_streams_or_downloads(app):
    bodies = {
        "application/json": b'{"vms": [%s]}' % b", ".join([b'"vm"'] * 500),
        "text/event-stream": b"data: %s\n\n" % (b"x" * 4000),
        "application/octet-stream": b"\0" * 4000,
    }

    def make(base_url):
        def handler(request):
            kind = request.url.params["kind"]
            return httpx.Response(
                200, stream=_ByteStream(bodies[kind]), headers={"content-type": kind}
            )

        return httpx.AsyncClient(
            base_url=base_url, transport=httpx.MockTransport(handler)
        )

    for server_id, client in list(app.state.clients.items()):
        app.state.clients[server_id] = make(client.base_url)
    with TestClient(app, base_url="https://testserver") as tc:
        _login(tc)
        assert tc.get("/js/main.js").headers["content-encoding"] == "gzip"
        for kind, body in bodies.items():
            r = tc.get("/s/a/api/v1/x", params={"kind": kind})
            assert r.content == body
            encoded = r.headers.get("content-encoding")
            assert encoded == ("gzip" if kind == "application/json" else None), kind


def test_the_page_points_at_cacheable_files(app):
    with TestClient(app, base_url="https://testserver") as client:
        page = client.get("/")
        assert page.headers["cache-control"] == "no-cache"
        base = re.search(r'src="(/static/[0-9a-f]{16}/)js/main\.js"', page.text)[1]
        assert f'href="{base}style.css"' in page.text
        assert f'<link rel="modulepreload" href="{base}js/core.js">' in page.text
        assert "docs.js" not in page.text  # the API docs' module, not the UI's
        assert 'href="data:image' in page.text  # not one of its files: untouched
        module = client.get(f"{base}js/core.js")
        assert module.status_code == 200
        assert "immutable" in module.headers["cache-control"]
        assert client.get(f"{base}../app.py").status_code == 404
        # The same file by its plain path revalidates, as before.
        assert client.get("/js/core.js").headers["cache-control"] == "no-cache"


def test_security_headers_present_on_every_response(app):
    # Headers are stamped by outermost middleware, so they land on all responses
    # regardless of route or status — the static SPA and a pre-auth 401 alike.
    with TestClient(app, base_url="https://testserver") as client:
        for resp in (client.get("/"), client.get("/auth/me")):
            h = resp.headers
            assert h["x-content-type-options"] == "nosniff"
            assert h["x-frame-options"] == "DENY"
            assert h["referrer-policy"] == "no-referrer"
            assert h["cross-origin-opener-policy"] == "same-origin"
            assert "geolocation=()" in h["permissions-policy"]
            # Static files revalidate via ETag instead of ?v= cache busters.
            assert h["cache-control"] == "no-cache"
            # HTTPS-only gateway → HSTS is unconditional.
            assert "max-age=" in h["strict-transport-security"]
            csp = h["content-security-policy"]
            assert "default-src 'self'" in csp
            assert "object-src 'none'" in csp
            assert "frame-ancestors 'none'" in csp
            assert "img-src 'self' data:" in csp  # inline data: favicon


def test_login_works_against_a_hashed_stored_password(monkeypatch):
    from nc_backup.auth.passwords import hash_password

    monkeypatch.setattr(gateway_app, "_ssl_context", lambda *a, **k: None)
    cfg = _cfg()
    cfg.auth.local.users[0].password = hash_password("pw")
    with TestClient(gateway_app.create_app(cfg), base_url="https://testserver") as c:
        assert (
            c.post(
                "/auth/login", json={"username": "admin", "password": "pw"}
            ).status_code
            == 200
        )
        assert (
            c.post(
                "/auth/login", json={"username": "admin", "password": "no"}
            ).status_code
            == 401
        )


# ---- user assertions minted for the backend ---------------------------------


def _cfg_signed(certs, role="operator"):
    """A gateway config with one server whose gateway key really signs tokens."""
    bundle = server_bundle("a")
    bundle.cert.parent.mkdir(parents=True, exist_ok=True)
    for dst, src in (
        (bundle.cert, certs["gateway.crt"]),
        (bundle.key, certs["gateway.key"]),
        (bundle.cacert, certs["cacert.pem"]),
    ):
        dst.write_bytes(pathlib.Path(src).read_bytes())
    return GatewayConfig.model_validate(
        {
            "session_secret": "test-secret-0123456789abcdef0123456789",
            # This key really signs, so leaving the background ingest on would fire
            # real assertion-bearing calls through the mocked clients and perturb
            # these proxy/auth assertions. Ingest has its own tests.
            "cache": {"enabled": False},
            "auth": {
                "mode": "local",
                "local": {"users": [{"username": "u", "password": "pw", "role": role}]},
            },
            "servers": [{"id": "a", "label": "A", "url": "https://a.example:8443"}],
        }
    )


def _capture_headers(app):
    """Stub every backend client to record the forwarded request headers."""
    seen: dict[str, dict] = {}

    def make(base_url):
        def handler(request):
            seen["headers"] = dict(request.headers)
            return httpx.Response(
                200,
                stream=_ByteStream(b"{}"),
                headers={"content-type": "application/json"},
            )

        return httpx.AsyncClient(
            base_url=base_url, transport=httpx.MockTransport(handler)
        )

    for sid, client in list(app.state.clients.items()):
        app.state.clients[sid] = make(client.base_url)
    return seen


def _decode(certs, token):
    key = OKPKey.import_key(pathlib.Path(certs["gateway.key"]).read_bytes())
    return jwt.decode(token, key, algorithms=[ASSERTION_ALG]).claims


def test_proxy_mints_signed_user_assertion(certs, monkeypatch):
    monkeypatch.setattr(gateway_app, "_ssl_context", lambda *a, **k: None)
    app = gateway_app.create_app(_cfg_signed(certs, role="operator"))
    seen = _capture_headers(app)
    with TestClient(app, base_url="https://testserver") as tc:
        tc.post("/auth/login", json={"username": "u", "password": "pw"})
        tc.get("/s/a/api/v1/status")
    claims = _decode(certs, seen["headers"][ASSERTION_HEADER])
    assert claims["sub"] == "u"
    assert claims["role"] == "operator"
    assert claims["aud"] == ASSERTION_AUD
    # The claim names the TLS-verified backend host, not the config entry id.
    assert claims["server"] == "a.example"


def test_proxy_write_invalidates_shared_fleet_reads(certs, monkeypatch):
    monkeypatch.setattr(gateway_app, "_ssl_context", lambda *a, **k: None)
    app = gateway_app.create_app(_cfg_signed(certs))
    calls = _stub_upstreams(app)

    def sweeps():
        return calls.count(("a", "/api/v1/clusters"))

    with TestClient(app, base_url="https://testserver") as tc:
        tc.post("/auth/login", json={"username": "u", "password": "pw"})
        tc.get("/fleet/clusters")
        tc.get("/s/a/api/v1/status")  # a proxied read keeps the shared result
        tc.get("/fleet/clusters")
        assert sweeps() == 1
        write = tc.post("/s/a/api/v1/schedules/oneoff", json={}, headers=_ORIGIN)
        assert write.status_code == 200
        tc.get("/fleet/clusters")
        assert sweeps() == 2


def test_browser_supplied_assertion_is_stripped(certs, monkeypatch):
    monkeypatch.setattr(gateway_app, "_ssl_context", lambda *a, **k: None)
    app = gateway_app.create_app(_cfg_signed(certs, role="viewer"))
    seen = _capture_headers(app)
    with TestClient(app, base_url="https://testserver") as tc:
        tc.post("/auth/login", json={"username": "u", "password": "pw"})
        tc.get("/s/a/api/v1/status", headers={ASSERTION_HEADER: "forged.header.value"})
    token = seen["headers"][ASSERTION_HEADER]
    assert token != "forged.header.value"  # stripped, re-minted
    assert _decode(certs, token)["role"] == "viewer"  # the session's real role


def test_browser_credentials_are_not_forwarded(certs, monkeypatch):
    """The session cookie is bearer-equivalent and the backend never reads one.
    Forwarding it would give any enrolled server a replayable gateway login."""
    monkeypatch.setattr(gateway_app, "_ssl_context", lambda *a, **k: None)
    app = gateway_app.create_app(_cfg_signed(certs, role="viewer"))
    seen = _capture_headers(app)
    with TestClient(app, base_url="https://testserver") as tc:
        tc.post("/auth/login", json={"username": "u", "password": "pw"})
        assert tc.cookies.get("session")  # the login really set one
        tc.get("/s/a/api/v1/status", headers={"authorization": "Bearer sekrit"})
    assert "cookie" not in seen["headers"]
    assert "authorization" not in seen["headers"]


def test_local_users_each_get_their_role(monkeypatch):
    monkeypatch.setattr(gateway_app, "_ssl_context", lambda *a, **k: None)
    cfg = GatewayConfig.model_validate(
        {
            "session_secret": "test-secret-0123456789abcdef0123456789",
            "auth": {
                "mode": "local",
                "local": {
                    "users": [
                        {"username": "a", "password": "pw", "role": "admin"},
                        {"username": "o", "password": "pw", "role": "operator"},
                    ]
                },
            },
            "servers": [],
        }
    )
    with TestClient(gateway_app.create_app(cfg), base_url="https://testserver") as c:
        body = c.post("/auth/login", json={"username": "o", "password": "pw"}).json()
        assert body["role"] == "operator"
        assert c.get("/auth/me").json()["role"] == "operator"


def test_gateway_auth_events_are_audited(app):
    with TestClient(app, base_url="https://testserver") as c:
        assert (
            c.post(
                "/auth/login", json={"username": "admin", "password": "no"}
            ).status_code
            == 401
        )
        assert _login(c).status_code == 200
        events = [(r["event"], r["actor"]) for r in c.get("/auth/audit").json()]
        assert ("login.success", "admin") in events
        assert ("login.failure", "admin") in events
        assert c.post("/auth/logout", headers=_ORIGIN).status_code == 200
        # Logout is recorded too (read via the store: the session is now cleared,
        # so the admin-only endpoint would 401).
        assert "logout" in [r["event"] for r in app.state.store.list_auth_audit()]


def test_auth_audit_is_admin_only(monkeypatch):
    monkeypatch.setattr(gateway_app, "_ssl_context", lambda *a, **k: None)
    cfg = GatewayConfig.model_validate(
        {
            "session_secret": "test-secret-0123456789abcdef0123456789",
            "auth": {
                "mode": "local",
                "local": {
                    "users": [{"username": "op", "password": "pw", "role": "operator"}]
                },
            },
            "servers": [],
        }
    )
    with TestClient(gateway_app.create_app(cfg), base_url="https://testserver") as c:
        assert (
            c.post("/auth/login", json={"username": "op", "password": "pw"}).status_code
            == 200
        )
        assert c.get("/auth/audit").status_code == 403  # non-admin denied


def _oauth_cfg(default_role=None, breakglass=False):
    return GatewayConfig.model_validate(
        {
            "session_secret": "test-secret-0123456789abcdef0123456789",
            "auth": {
                "mode": "oauth",
                "local": (
                    {"users": [{"username": "bg", "password": "pw", "role": "admin"}]}
                    if breakglass
                    else None
                ),
                "oauth": {
                    "issuer": "https://idp.example",
                    "client_id": "c",
                    "client_secret": "x",
                    "redirect_base": "https://ui.example",
                    "group_roles": {
                        "backup-admins": "admin",
                        "backup-operators": "operator",
                    },
                    "default_role": default_role,
                },
            },
            "servers": [],
        }
    )


def _stub_oauth(monkeypatch, token):
    # authlib's starlette client pulls in `httpx` (the project ships `httpx2`),
    # so it can't be imported here; inject a fake module exposing OAuth instead.
    import sys
    import types

    class _Client:
        def __init__(self):
            self.refresh_result = None  # dict → success; None → raise
            self.refresh_calls = []
            self.down = False  # True → every IdP call fails like a DNS outage
            self.metadata = {"issuer": "https://idp.example"}
            self.delay = 0.0  # seconds a token request takes
            self.login_token = token  # what the next sign-in returns
            self.registered = {}
            self.claims_options = []  # what each ID-token check was asked to pin

        def _check(self):
            if self.down:
                raise sys.modules["httpx"].ConnectError("name resolution failed")

        async def load_server_metadata(self):
            return self.metadata  # authlib caches it after the first load

        async def authorize_access_token(self, request, claims_options=None):
            self._check()
            self.claims_options.append(claims_options)
            if isinstance(self.login_token, Exception):
                raise self.login_token
            return self.login_token

        async def authorize_redirect(self, request, uri):
            self._check()
            # Like authlib: the pending sign-in lives in the session cookie.
            request.session["_state_oidc_x"] = {"nonce": "n", "code_verifier": "v"}
            return RedirectResponse("https://idp.example/authorize", status_code=302)

        async def fetch_access_token(self, **kwargs):
            self.refresh_calls.append(kwargs)
            await asyncio.sleep(self.delay)
            self._check()
            if self.refresh_result is None:
                raise RuntimeError("refresh failed")
            return self.refresh_result

        async def parse_id_token(self, token, nonce, claims_options=None):
            # "userinfo" stands in for the validated ID token's claims.
            self.claims_options.append(claims_options)
            return token.get("userinfo") if "id_token" in token else None

    client = _Client()

    class _OAuth:
        oidc = client

        def register(self, **kwargs):
            client.registered = kwargs

    fake = types.ModuleType("authlib.integrations.starlette_client")
    fake.OAuth = lambda: _OAuth()
    monkeypatch.setitem(sys.modules, "authlib.integrations.starlette_client", fake)
    return client


def test_oidc_group_maps_to_role(monkeypatch):
    monkeypatch.setattr(gateway_app, "_ssl_context", lambda *a, **k: None)
    _stub_oauth(
        monkeypatch,
        {
            "id_token": "t",
            "userinfo": {"sub": "u1", "email": "x@e", "groups": ["backup-operators"]},
            "expires_at": int(time.time()) + 3600,
        },
    )
    app = gateway_app.create_app(_oauth_cfg())
    with TestClient(app, base_url="https://testserver", follow_redirects=False) as c:
        assert c.get("/auth/callback").status_code == 302
        assert c.get("/auth/me").json()["role"] == "operator"


def test_oidc_no_group_match_denies_when_no_default(monkeypatch):
    monkeypatch.setattr(gateway_app, "_ssl_context", lambda *a, **k: None)
    _stub_oauth(
        monkeypatch,
        {
            "id_token": "t",
            "userinfo": {"sub": "u1", "email": "x@e", "groups": ["unmapped"]},
            "expires_at": int(time.time()) + 3600,
        },
    )
    app = gateway_app.create_app(_oauth_cfg(default_role=None))
    with TestClient(app, base_url="https://testserver", follow_redirects=False) as c:
        assert c.get("/auth/callback").status_code == 401
        assert c.get("/auth/me").status_code == 401  # no session established


def test_oidc_no_group_match_uses_default_role(monkeypatch):
    monkeypatch.setattr(gateway_app, "_ssl_context", lambda *a, **k: None)
    _stub_oauth(
        monkeypatch,
        {
            "id_token": "t",
            "userinfo": {"sub": "u1", "email": "x@e", "groups": ["unmapped"]},
            "expires_at": int(time.time()) + 3600,
        },
    )
    app = gateway_app.create_app(_oauth_cfg(default_role="viewer"))
    with TestClient(app, base_url="https://testserver", follow_redirects=False) as c:
        assert c.get("/auth/callback").status_code == 302
        assert c.get("/auth/me").json()["role"] == "viewer"


_PINNED = {
    "iss": {"essential": True, "value": "https://idp.example"},
    "aud": {"essential": True, "value": "c"},
    "sub": {"essential": True},
}


@pytest.mark.parametrize(
    ("token", "reason"),
    [
        ({"access_token": "a"}, "no validated ID token"),  # no ID token
        (  # the provider's own `userinfo`, not one authlib validated
            {
                "userinfo": {"sub": "u1", "groups": ["backup-admins"]},
                "expires_at": int(time.time()) + 3600,
            },
            "no validated ID token",
        ),
        (
            {"id_token": "t", "userinfo": {"sub": "u1", "groups": ["backup-admins"]}},
            "no token expiry",
        ),
        ({"userinfo": {"email": "x@e", "groups": ["backup-admins"]}}, "no validated"),
        (RuntimeError("bad_signature"), "invalid OIDC response"),
    ],
)
def test_oidc_login_requires_validated_id_token(monkeypatch, token, reason):
    monkeypatch.setattr(gateway_app, "_ssl_context", lambda *a, **k: None)
    _stub_oauth(monkeypatch, token)
    app = gateway_app.create_app(_oauth_cfg(default_role="viewer"))
    with TestClient(app, base_url="https://testserver", follow_redirects=False) as c:
        assert c.get("/auth/callback").status_code == 401
        assert c.get("/auth/me").status_code == 401
        rows = app.state.store.list_auth_audit(limit=10)
        assert rows[0]["event"] == "login.failure"
        assert reason in rows[0]["detail"]


def test_oidc_id_token_pins_issuer_audience_subject(monkeypatch):
    client, app = _refreshing_session(
        monkeypatch, {"sub": "u1", "email": "x@e", "groups": ["backup-admins"]}
    )
    with TestClient(app, base_url="https://testserver", follow_redirects=False) as c:
        assert c.get("/auth/callback").status_code == 302
        assert c.get("/auth/me").status_code == 200  # refreshes
    assert client.claims_options == [_PINNED, _PINNED]  # login, then refresh


def test_oidc_login_denied_without_discovered_issuer(monkeypatch):
    monkeypatch.setattr(gateway_app, "_ssl_context", lambda *a, **k: None)
    client = _stub_oauth(
        monkeypatch,
        {"id_token": "t", "userinfo": {"sub": "u1", "groups": ["backup-admins"]}},
    )
    client.metadata = {}
    app = gateway_app.create_app(_oauth_cfg())
    with TestClient(app, base_url="https://testserver", follow_redirects=False) as c:
        assert c.get("/auth/callback").status_code == 401


@pytest.mark.parametrize(
    "bad",
    [
        {"aud": "other", "azp": "c"},  # authlib's default would let azp through
        {"iss": "https://evil.example"},
        {"sub": ""},
        {"sub": None},
    ],
)
def test_id_token_claims_options_reject(bad):
    from authlib.oidc.core import CodeIDToken
    from joserfc.errors import JoseError

    now = int(time.time())
    claims = {"iss": "https://idp.example", "aud": "c", "sub": "u1"}
    claims |= {"exp": now + 60, "iat": now}
    good = CodeIDToken(
        claims,
        {},
        gateway_app._id_token_claims_options("https://idp.example", "c"),
        {"client_id": "c"},
    )
    good.validate()
    claims |= bad
    claims = {k: v for k, v in claims.items() if v is not None}
    token = CodeIDToken(
        claims,
        {},
        gateway_app._id_token_claims_options("https://idp.example", "c"),
        {"client_id": "c"},
    )
    with pytest.raises(JoseError):
        token.validate()


def test_oauth_config_requires_openid_scope():
    with pytest.raises(ValueError, match="openid"):
        OAuthConfig.model_validate(
            {
                "issuer": "https://idp.example",
                "client_id": "c",
                "client_secret": "x",
                "redirect_base": "https://ui.example",
                "scopes": ["email"],
            }
        )


def test_oauth_refresh_token_never_in_cookie(monkeypatch):
    monkeypatch.setattr(gateway_app, "_ssl_context", lambda *a, **k: None)
    _stub_oauth(
        monkeypatch,
        {
            "id_token": "t",
            "userinfo": {"sub": "u1", "email": "x@e", "groups": ["backup-operators"]},
            "expires_at": int(time.time()) + 3600,
            "refresh_token": "rt-secret-abc",
        },
    )
    app = gateway_app.create_app(_oauth_cfg())
    with TestClient(app, base_url="https://testserver", follow_redirects=False) as c:
        assert c.get("/auth/callback").status_code == 302
        # The signed session cookie is readable by the client — the refresh
        # token must never appear in it.
        assert "rt-secret-abc" not in c.cookies.get("session", "")


def test_oauth_refresh_renews_near_expiry(monkeypatch):
    monkeypatch.setattr(gateway_app, "_ssl_context", lambda *a, **k: None)
    client = _stub_oauth(
        monkeypatch,
        {
            "id_token": "t",
            "userinfo": {"sub": "u1", "email": "x@e", "groups": ["backup-operators"]},
            "expires_at": int(time.time()) + 10,  # inside the refresh skew
            "refresh_token": "rt-1",
        },
    )
    client.refresh_result = {
        "id_token": "t",
        "userinfo": {"sub": "u1", "email": "x@e", "groups": ["backup-operators"]},
        "expires_at": int(time.time()) + 3600,
        "refresh_token": "rt-2",
    }
    app = gateway_app.create_app(_oauth_cfg())
    with TestClient(app, base_url="https://testserver", follow_redirects=False) as c:
        assert c.get("/auth/callback").status_code == 302
        # A near-expiry token is silently refreshed on the next request.
        assert c.get("/auth/me").json()["role"] == "operator"
        assert client.refresh_calls[0]["refresh_token"] == "rt-1"


def _refreshing_session(monkeypatch, refreshed_claims, groups=("backup-admins",)):
    """An admin OIDC session whose next request refreshes into `refreshed_claims`
    (the refreshed ID token's claims; None = no ID token)."""
    monkeypatch.setattr(gateway_app, "_ssl_context", lambda *a, **k: None)
    client = _stub_oauth(
        monkeypatch,
        {
            "id_token": "t",
            "userinfo": {"sub": "u1", "email": "x@e", "groups": list(groups)},
            "expires_at": int(time.time()) + 10,  # inside the refresh skew
            "refresh_token": "rt-1",
        },
    )
    client.refresh_result = {"expires_at": int(time.time()) + 3600}
    if refreshed_claims is not None:
        client.refresh_result |= {"id_token": "t", "userinfo": refreshed_claims}
    return client, gateway_app.create_app(_oauth_cfg())


def test_oauth_refresh_remaps_role(monkeypatch):
    _, app = _refreshing_session(
        monkeypatch, {"sub": "u1", "email": "x@e", "groups": ["backup-operators"]}
    )
    with TestClient(app, base_url="https://testserver", follow_redirects=False) as c:
        assert c.get("/auth/callback").status_code == 302
        # Demoted at the IdP → the next refresh demotes the session.
        assert c.get("/auth/me").json()["role"] == "operator"


@pytest.mark.parametrize(
    ("claims", "reason"),
    [
        ({"sub": "u1", "groups": ["unmapped"]}, "no group mapped to a role"),
        (None, "refresh returned no ID token"),
        ({"sub": "u2", "groups": ["backup-admins"]}, "subject changed"),
        ({"groups": ["backup-admins"]}, "subject changed"),
    ],
)
def test_oauth_refresh_ends_session_that_no_longer_qualifies(
    monkeypatch, claims, reason
):
    _, app = _refreshing_session(monkeypatch, claims)
    with TestClient(app, base_url="https://testserver", follow_redirects=False) as c:
        assert c.get("/auth/callback").status_code == 302
        assert c.get("/auth/me").status_code == 401
        rows = app.state.store.list_auth_audit(limit=10)
        assert any(
            r["event"] == "session.revoked" and reason in r["detail"] for r in rows
        )


def test_oauth_refresh_failure_forces_relogin(monkeypatch):
    monkeypatch.setattr(gateway_app, "_ssl_context", lambda *a, **k: None)
    client = _stub_oauth(
        monkeypatch,
        {
            "id_token": "t",
            "userinfo": {"sub": "u1", "email": "x@e", "groups": ["backup-operators"]},
            "expires_at": int(time.time()) + 10,
            "refresh_token": "rt-1",
        },
    )
    client.refresh_result = None  # refresh raises → fail closed
    app = gateway_app.create_app(_oauth_cfg())
    with TestClient(app, base_url="https://testserver", follow_redirects=False) as c:
        assert c.get("/auth/callback").status_code == 302
        assert c.get("/auth/me").status_code == 401


def _expiring_session(monkeypatch):
    """An operator OIDC session whose access token expires in 10 s."""
    monkeypatch.setattr(gateway_app, "_ssl_context", lambda *a, **k: None)
    client = _stub_oauth(
        monkeypatch,
        {
            "id_token": "t",
            "userinfo": {"sub": "u1", "email": "x@e", "groups": ["backup-operators"]},
            "expires_at": int(time.time()) + 10,
            "refresh_token": "rt-1",
        },
    )
    return client, gateway_app.create_app(_oauth_cfg())


def test_oauth_refresh_retries_while_token_valid(monkeypatch):
    client, app = _expiring_session(monkeypatch)
    with TestClient(app, base_url="https://testserver", follow_redirects=False) as c:
        assert c.get("/auth/callback").status_code == 302
        client.down = True
        assert c.get("/auth/me").json()["role"] == "operator"
        # Retried later, not on every request.
        assert c.get("/auth/me").status_code == 200
        assert len(client.refresh_calls) == 1


def test_oauth_session_ends_when_idp_down_past_expiry(monkeypatch):
    client, app = _expiring_session(monkeypatch)
    with TestClient(app, base_url="https://testserver", follow_redirects=False) as c:
        assert c.get("/auth/callback").status_code == 302
        client.down = True
        assert c.get("/auth/me").status_code == 200  # token still valid
        later = time.time() + 30  # past expiry and the retry delay
        monkeypatch.setattr(time, "time", lambda: later)
        assert c.get("/auth/me").status_code == 401
        assert len(client.refresh_calls) == 2
        rows = app.state.store.list_auth_audit(limit=10)
        assert any(
            r["event"] == "session.revoked" and "past token expiry" in r["detail"]
            for r in rows
        )


@pytest.mark.parametrize("path", ["/auth/login", "/auth/callback"])
def test_oidc_idp_unreachable_is_503(monkeypatch, path):
    monkeypatch.setattr(gateway_app, "_ssl_context", lambda *a, **k: None)
    client = _stub_oauth(
        monkeypatch, {"id_token": "t", "userinfo": {"sub": "u1", "email": "x@e"}}
    )
    client.down = True
    app = gateway_app.create_app(_oauth_cfg())
    with TestClient(app, base_url="https://testserver", follow_redirects=False) as c:
        r = c.get(path)
        assert r.status_code == 503
        assert "break-glass" in r.text


def test_breakglass_login_under_oauth(monkeypatch):
    monkeypatch.setattr(gateway_app, "_ssl_context", lambda *a, **k: None)
    client = _stub_oauth(monkeypatch, {})
    client.down = True
    app = gateway_app.create_app(_oauth_cfg(breakglass=True))
    with TestClient(app, base_url="https://testserver") as c:
        assert c.get("/auth/me").json()["breakglass"] is True
        r = c.post("/auth/login", json={"username": "bg", "password": "pw"})
        assert r.status_code == 200
        assert c.get("/auth/me").json()["role"] == "admin"
        events = c.get("/auth/audit").json()
        assert any(e["mechanism"] == "breakglass" for e in events)


def test_no_breakglass_without_local_users(monkeypatch):
    monkeypatch.setattr(gateway_app, "_ssl_context", lambda *a, **k: None)
    _stub_oauth(monkeypatch, {})
    app = gateway_app.create_app(_oauth_cfg())
    with TestClient(app, base_url="https://testserver") as c:
        assert c.get("/auth/me").json()["breakglass"] is False
        r = c.post("/auth/login", json={"username": "bg", "password": "pw"})
        assert r.status_code == 401


def test_failed_logins_back_off(app):
    with TestClient(app, base_url="https://testserver") as c:
        bad = {"username": "admin", "password": "wrong"}
        for _ in range(3):
            assert c.post("/auth/login", json=bad).status_code == 401
        r = c.post("/auth/login", json=bad)
        assert r.status_code == 429
        assert int(r.headers["Retry-After"]) >= 1
        # Throttled even with the right password; no other user is affected.
        good = {"username": "admin", "password": "pw"}
        assert c.post("/auth/login", json=good).status_code == 429
        other = {"username": "nobody", "password": "x"}
        assert c.post("/auth/login", json=other).status_code == 401


def test_login_rejects_non_object_body(app):
    with TestClient(app, base_url="https://testserver") as c:
        assert c.post("/auth/login", content=b"[1]").status_code == 400
        assert c.post("/auth/login", content=b"{bad").status_code == 400


def test_a_missing_bundle_skips_the_server_instead_of_crashing():
    """A configured server whose derived bundle doesn't exist must not take the
    gateway down at startup — it just gets no client (404 at the proxy)."""
    app = gateway_app.create_app(_cfg())  # no _ssl_context stub: bundles absent
    with TestClient(app, base_url="https://testserver") as client:
        client.post("/auth/login", json={"username": "admin", "password": "pw"})
        assert client.get("/s/a/health").status_code == 404


def test_auth_audit_allows_dev_role_under_mode_none(monkeypatch):
    """`mode=none` has no session, so the role comes from `dev_role`.

    The gate resolves it through `_session_role` (as the proxy and the
    server-management routes do); reading `session["role"]` directly would 403 a
    loopback dev user whose `dev_role` is admin.
    """
    monkeypatch.setattr(gateway_app, "_ssl_context", lambda *a, **k: None)
    app = gateway_app.create_app(_cfg(mode="none"))
    with TestClient(app, base_url="https://testserver", client=_LOOPBACK) as c:
        assert c.get("/auth/audit").status_code == 200


def test_auth_audit_denies_non_admin_dev_role_under_mode_none(monkeypatch):
    """Still fails closed when `dev_role` is not an admin-equivalent role."""
    monkeypatch.setattr(gateway_app, "_ssl_context", lambda *a, **k: None)
    cfg = _cfg(mode="none")
    cfg.auth.dev_role = "viewer"
    with TestClient(
        gateway_app.create_app(cfg), base_url="https://testserver", client=_LOOPBACK
    ) as c:
        assert c.get("/auth/audit").status_code == 403


def test_auth_audit_denies_custom_role_named_admin(monkeypatch):
    """The gate is a permission check, not a role-name match: a custom role is
    unknown to the built-in presets and grants nothing."""
    monkeypatch.setattr(gateway_app, "_ssl_context", lambda *a, **k: None)
    cfg = _cfg(mode="none")
    cfg.auth.dev_role = "Admin"  # not the built-in `admin`
    with TestClient(
        gateway_app.create_app(cfg), base_url="https://testserver", client=_LOOPBACK
    ) as c:
        assert c.get("/auth/audit").status_code == 403


@pytest.mark.parametrize("change", ["role", "password", "removed"])
def test_local_session_requires_current_account(monkeypatch, change):
    monkeypatch.setattr(gateway_app, "_ssl_context", lambda *a, **k: None)
    cfg = _cfg()
    with TestClient(
        gateway_app.create_app(cfg), base_url="https://testserver"
    ) as client:
        assert _login(client).status_code == 200
        assert client.get("/auth/me").status_code == 200
        users = cfg.auth.local.users
        if change == "removed":
            users.clear()
        elif change == "role":
            users[0].role = "viewer"
        else:
            users[0].password = "changed"
        assert client.get("/auth/me").status_code == 401


def test_gateway_db_is_private_on_create_and_reopen(tmp_path):
    from nc_backup.gateway.store import GatewayStore

    path = tmp_path / "gateway.db"
    store = GatewayStore(path)
    store.create_session(
        "sid",
        mechanism="oidc",
        username="u",
        role="viewer",
        refresh_token="secret",
        created_at=1,
        last_seen=1,
    )
    assert path.stat().st_mode & 0o777 == 0o600
    store.close()
    path.chmod(0o644)
    store = GatewayStore(path)
    assert store.get_session("sid")["refresh_token"] == "secret"
    assert path.stat().st_mode & 0o777 == 0o600
    store.close()


# ---- server-side sessions ---------------------------------------------------


def _session_ids(app) -> list[str]:
    rows = app.state.store._conn.execute("SELECT sid FROM auth_sessions").fetchall()
    return [r["sid"] for r in rows]


def test_cookie_carries_only_the_session_id(app):
    with TestClient(app, base_url="https://testserver") as client:
        assert _login(client).status_code == 200
        assert list(_cookie_data(client)) == ["sid"]
        assert client.get("/auth/me").json()["role"] == "admin"


def test_logout_revokes_every_copy_of_the_cookie(app):
    with TestClient(app, base_url="https://testserver") as client:
        assert _login(client).status_code == 200
        stolen = client.cookies.get("session")
        assert client.post("/auth/logout", headers=_ORIGIN).status_code == 200
        client.cookies.set("session", stolen)
        assert client.get("/auth/me").status_code == 401
        assert _session_ids(app) == []


def test_session_ends_at_its_absolute_lifetime(monkeypatch):
    monkeypatch.setattr(gateway_app, "_ssl_context", lambda *a, **k: None)
    cfg = _cfg()
    cfg.session_max_hours = 1
    clock = {"now": 1_000_000}
    monkeypatch.setattr(gateway_app.time, "time", lambda: clock["now"])
    with TestClient(
        gateway_app.create_app(cfg), base_url="https://testserver"
    ) as client:
        assert _login(client).status_code == 200
        for _ in range(2):  # active all along: 50 min
            clock["now"] += 25 * 60
            assert client.get("/auth/me").status_code == 200
        clock["now"] += 10 * 60  # 60 min since sign-in
        assert client.get("/auth/me").status_code == 401


def test_oidc_uses_pkce(monkeypatch):
    monkeypatch.setattr(gateway_app, "_ssl_context", lambda *a, **k: None)
    client = _stub_oauth(monkeypatch, {})
    gateway_app.create_app(_oauth_cfg())
    assert client.registered["client_kwargs"]["code_challenge_method"] == "S256"


def test_oidc_unverified_email_is_not_the_identity(monkeypatch):
    monkeypatch.setattr(gateway_app, "_ssl_context", lambda *a, **k: None)
    _stub_oauth(
        monkeypatch,
        {
            "id_token": "t",
            "userinfo": {
                "sub": "u1",
                "email": "boss@e",
                "email_verified": False,
                "groups": ["backup-admins"],
            },
            "expires_at": int(time.time()) + 3600,
        },
    )
    app = gateway_app.create_app(_oauth_cfg())
    with TestClient(app, base_url="https://testserver", follow_redirects=False) as c:
        assert c.get("/auth/callback").status_code == 302
        assert c.get("/auth/me").json()["user"] == "u1"
        assert app.state.store.list_auth_audit(limit=1)[0]["actor"] == "u1"


@pytest.mark.parametrize(
    "claims, name",
    [
        ({"preferred_username": "jdoe", "name": "J. Doe"}, "jdoe"),
        ({"name": " J. Doe "}, "J. Doe"),
        ({"preferred_username": "x\ny", "name": 7}, None),
    ],
)
def test_oidc_unverified_email_falls_back_to_a_name(monkeypatch, claims, name):
    monkeypatch.setattr(gateway_app, "_ssl_context", lambda *a, **k: None)
    _stub_oauth(
        monkeypatch,
        {
            "id_token": "t",
            "userinfo": {
                "sub": "u1",
                "email": "boss@e",
                "email_verified": False,
                "groups": ["backup-admins"],
                **claims,
            },
            "expires_at": int(time.time()) + 3600,
        },
    )
    app = gateway_app.create_app(_oauth_cfg())
    with TestClient(app, base_url="https://testserver", follow_redirects=False) as c:
        assert c.get("/auth/callback").status_code == 302
        assert c.get("/auth/me").json()["user"] == (name or "u1")
        actor = app.state.store.list_auth_audit(limit=1)[0]["actor"]
        assert actor == (f"{name} (sub u1)" if name else "u1")


def test_oidc_identity_pairs_email_with_sub(monkeypatch):
    monkeypatch.setattr(gateway_app, "_ssl_context", lambda *a, **k: None)
    _stub_oauth(
        monkeypatch,
        {
            "id_token": "t",
            "userinfo": {"sub": "u1", "email": "x@e", "groups": ["backup-admins"]},
            "expires_at": int(time.time()) + 3600,
        },
    )
    app = gateway_app.create_app(_oauth_cfg())
    with TestClient(app, base_url="https://testserver", follow_redirects=False) as c:
        assert c.get("/auth/callback").status_code == 302
        assert c.get("/auth/me").json()["user"] == "x@e"  # the UI shows the email
        # Audited (and asserted to backends) with the stable subject.
        assert app.state.store.list_auth_audit(limit=1)[0]["actor"] == "x@e (sub u1)"


@pytest.mark.parametrize(
    "metadata",
    [
        {"issuer": "https://idp.example/"},  # not exactly the configured issuer
        {"issuer": "https://evil.example"},
        {"issuer": "https://idp.example", "token_endpoint": "http://idp.example/t"},
        {"issuer": "https://idp.example", "jwks_uri": "http://idp.example/k"},
    ],
)
def test_oidc_login_refuses_bad_idp_metadata(monkeypatch, metadata):
    monkeypatch.setattr(gateway_app, "_ssl_context", lambda *a, **k: None)
    client = _stub_oauth(monkeypatch, {})
    client.metadata = metadata
    app = gateway_app.create_app(_oauth_cfg())
    with TestClient(app, base_url="https://testserver", follow_redirects=False) as c:
        assert c.get("/auth/login").status_code == 502


def test_oauth_refresh_without_expiry_ends_session(monkeypatch):
    client, app = _refreshing_session(
        monkeypatch, {"sub": "u1", "email": "x@e", "groups": ["backup-admins"]}
    )
    del client.refresh_result["expires_at"]
    with TestClient(app, base_url="https://testserver", follow_redirects=False) as c:
        assert c.get("/auth/callback").status_code == 302
        assert c.get("/auth/me").status_code == 401


def test_concurrent_requests_refresh_once(monkeypatch):
    client, app = _refreshing_session(
        monkeypatch, {"sub": "u1", "email": "x@e", "groups": ["backup-admins"]}
    )
    client.delay = 0.05  # both requests arrive while the first refresh runs

    async def run():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://testserver"
        ) as c:
            assert (await c.get("/auth/callback")).status_code == 302
            return await asyncio.gather(c.get("/auth/me"), c.get("/auth/me"))

    first, second = asyncio.run(run())
    assert first.status_code == second.status_code == 200
    assert len(client.refresh_calls) == 1


def test_fleet_stream_closes_when_the_session_ends(monkeypatch, app):
    monkeypatch.setattr(fleet_mod, "_SSE_KEEPALIVE", 0.02)
    with TestClient(app, base_url="https://testserver") as client:
        assert _login(client).status_code == 200
        with client.stream("GET", "/fleet/jobs/stream") as resp:
            assert resp.status_code == 200
            lines = resp.iter_lines()
            assert next(lines) == ": connected"
            app.state.store.delete_session(_session_ids(app)[0])
            assert all(line in ("", ": keepalive") for line in lines)  # then ends


def test_proxied_event_stream_stops_when_the_session_ends(monkeypatch, app):
    monkeypatch.setattr(gateway_app, "_STREAM_RECHECK", 0)

    class _Events(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"data: 1\n\n"
            app.state.store.delete_session(_session_ids(app)[0])  # logout elsewhere
            yield b"data: 2\n\n"

        async def aclose(self) -> None:
            pass

    def handler(request):
        return httpx.Response(
            200, stream=_Events(), headers={"content-type": "text/event-stream"}
        )

    app.state.clients["a"] = httpx.AsyncClient(
        base_url="https://a.example", transport=httpx.MockTransport(handler)
    )
    with TestClient(app, base_url="https://testserver") as client:
        assert _login(client).status_code == 200
        assert client.get("/s/a/api/v1/jobs/stream").text == "data: 1\n\n"


def _cookie_data(client) -> dict:
    payload = client.cookies.get("session").split(".")[0]
    return json.loads(base64.b64decode(payload + "=" * (-len(payload) % 4)))


def test_pending_oidc_login_survives_another_tab(monkeypatch):
    monkeypatch.setattr(gateway_app, "_ssl_context", lambda *a, **k: None)
    _stub_oauth(monkeypatch, {})
    app = gateway_app.create_app(_oauth_cfg())
    with TestClient(app, base_url="https://testserver", follow_redirects=False) as c:
        assert c.get("/auth/login").status_code == 302
        assert c.get("/auth/me").status_code == 401  # another tab, not signed in
        assert "_state_oidc_x" in _cookie_data(c)


def test_idle_timeout_never_ends_a_session_early(monkeypatch):
    monkeypatch.setattr(gateway_app, "_ssl_context", lambda *a, **k: None)
    cfg = _cfg()
    cfg.session_idle_timeout_minutes = 1
    clock = {"now": 1_000_000}
    monkeypatch.setattr(gateway_app.time, "time", lambda: clock["now"])
    with TestClient(
        gateway_app.create_app(cfg), base_url="https://testserver"
    ) as client:
        assert _login(client).status_code == 200
        clock["now"] += 14  # activity not yet written back
        assert client.get("/auth/me").status_code == 200
        clock["now"] += 48  # 48 s idle
        assert client.get("/auth/me").status_code == 200
        clock["now"] += 61 + gateway_app._SEEN_GRANULARITY
        assert client.get("/auth/me").status_code == 401


@pytest.mark.parametrize(
    "change",
    [
        {"client_id": "other-client"},
        {"issuer": "https://other-idp.example"},
        {"group_roles": {"backup-admins": "viewer"}},
        {},  # control: unchanged settings keep the session
    ],
)
def test_oidc_settings_change_ends_sessions(monkeypatch, change):
    monkeypatch.setattr(gateway_app, "_ssl_context", lambda *a, **k: None)
    _stub_oauth(
        monkeypatch,
        {
            "id_token": "t",
            "userinfo": {"sub": "u1", "email": "x@e", "groups": ["backup-admins"]},
            "expires_at": int(time.time()) + 3600,
        },
    )
    before = gateway_app.create_app(_oauth_cfg())
    with TestClient(before, base_url="https://testserver", follow_redirects=False) as c:
        assert c.get("/auth/callback").status_code == 302
        cookie = c.cookies.get("session")
    cfg = _oauth_cfg()
    for key, value in change.items():
        setattr(cfg.auth.oauth, key, value)
    after = gateway_app.create_app(cfg)  # a restart with edited settings
    with TestClient(after, base_url="https://testserver") as c:
        c.cookies.set("session", cookie)
        assert c.get("/auth/me").status_code == (401 if change else 200)


def test_oidc_settings_rollback_does_not_revive_sessions(monkeypatch):
    monkeypatch.setattr(gateway_app, "_ssl_context", lambda *a, **k: None)
    _stub_oauth(
        monkeypatch,
        {
            "id_token": "t",
            "userinfo": {"sub": "u1", "email": "x@e", "groups": ["backup-admins"]},
            "expires_at": int(time.time()) + 3600,
        },
    )
    with TestClient(
        gateway_app.create_app(_oauth_cfg()),
        base_url="https://testserver",
        follow_redirects=False,
    ) as c:
        assert c.get("/auth/callback").status_code == 302
        cookie = c.cookies.get("session")
    changed = _oauth_cfg()
    changed.auth.oauth.client_id = "other-client"
    gateway_app.create_app(changed)  # restarted under B, the session unused
    back = gateway_app.create_app(_oauth_cfg())  # and back to A
    with TestClient(back, base_url="https://testserver") as c:
        c.cookies.set("session", cookie)
        assert c.get("/auth/me").status_code == 401


def test_logout_keeps_a_pending_oidc_login(monkeypatch):
    monkeypatch.setattr(gateway_app, "_ssl_context", lambda *a, **k: None)
    _stub_oauth(monkeypatch, {})
    app = gateway_app.create_app(_oauth_cfg())
    with TestClient(app, base_url="https://testserver", follow_redirects=False) as c:
        assert c.get("/auth/login").status_code == 302
        assert c.post("/auth/logout", headers=_ORIGIN).status_code == 200
        assert "_state_oidc_x" in _cookie_data(c)


def test_refresh_of_one_session_does_not_hold_up_another(monkeypatch):
    client, app = _refreshing_session(
        monkeypatch, {"sub": "u1", "email": "x@e", "groups": ["backup-admins"]}
    )
    fetch = client.fetch_access_token

    async def run():
        gate = asyncio.Event()  # session A's IdP call hangs until released

        async def slow_for_a(**kwargs):
            if kwargs["refresh_token"] == "rt-a":
                await gate.wait()
            return await fetch(**kwargs)

        client.fetch_access_token = slow_for_a
        transport = httpx.ASGITransport(app=app)
        base = "https://testserver"
        async with (
            httpx.AsyncClient(transport=transport, base_url=base) as a,
            httpx.AsyncClient(transport=transport, base_url=base) as b,
        ):
            for c, refresh in ((a, "rt-a"), (b, "rt-b")):
                client.login_token = {**client.login_token, "refresh_token": refresh}
                assert (await c.get("/auth/callback")).status_code == 302
            stuck = asyncio.create_task(a.get("/auth/me"))
            await asyncio.sleep(0.05)  # A now holds its refresh
            assert (await asyncio.wait_for(b.get("/auth/me"), 2)).status_code == 200
            gate.set()
            assert (await stuck).status_code == 200

    asyncio.run(run())


def test_cron_preview_needs_a_same_origin_session(app):
    body = {"items": [{"expr": "0 1 * * mon#4"}, {"expr": "0 1 * * mon-mon"}]}
    with TestClient(app, base_url="https://testserver") as client:
        assert (
            client.post("/gateway/cron", json=body, headers=_ORIGIN).status_code == 401
        )
        _login(client)
        assert client.post("/gateway/cron", json=body).status_code == 403
        r = client.post("/gateway/cron", json=body, headers=_ORIGIN)
        assert r.status_code == 200
        first, second = r.json()["items"]
        assert first["short"] == "every 4th Mon" and len(first["next"]) == 3
        assert "one-value range" in second["error"]
        too_many = {"items": [{"expr": "0 1 * * *"}] * 501}
        assert (
            client.post("/gateway/cron", json=too_many, headers=_ORIGIN).status_code
            == 422
        )
        # One unreadable item leaves the others their answers.
        long = "0 1 * * " + "mon," * 300 + "mon"
        mixed = {"items": [{"expr": long}, {"expr": "0 1 * * *"}]}
        first, second = client.post(
            "/gateway/cron", json=mixed, headers=_ORIGIN
        ).json()["items"]
        assert "error" in first and second["short"] == "daily"
        big = b"x" * (640 * 1024 + 1)
        assert (
            client.post("/gateway/cron", content=big, headers=_ORIGIN).status_code
            == 413
        )


def test_read_body_stops_at_the_limit():
    reads = []

    async def receive():
        reads.append(1)
        return {"type": "http.request", "body": b"x" * 10, "more_body": True}

    request = Request({"type": "http", "method": "POST", "headers": []}, receive)
    assert asyncio.run(read_body(request, 25)) is None
    assert len(reads) == 3
