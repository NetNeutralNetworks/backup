"""Tests for the management gateway: multi-server routing + auth gate.

Each per-server httpx client's `send` is monkeypatched, so no live backend is
needed — the tests observe which client handled a request and the upstream path
it was handed (proving the `/s/{id}` prefix is stripped).
"""

from __future__ import annotations

import httpx2 as httpx
import pytest
from starlette.testclient import TestClient

from nc_backup.config import ManagementConfig
from nc_backup.management import app as mgmt


def _cfg(mode="local"):
    return ManagementConfig.model_validate(
        {
            "session_secret": "test-secret",
            "auth": {"mode": mode, "local": {"username": "admin", "password": "pw"}},
            "servers": [
                {
                    "id": "a",
                    "label": "A",
                    "url": "https://a.example:8443",
                    "cert": "/c",
                    "key": "/k",
                    "cacert": "/ca",
                },
                {
                    "id": "b",
                    "label": "B",
                    "url": "https://b.example:8443",
                    "cert": "/c",
                    "key": "/k",
                    "cacert": "/ca",
                },
            ],
        }
    )


@pytest.fixture
def app(monkeypatch):
    # Don't build real SSL contexts from fake cert paths.
    monkeypatch.setattr(mgmt, "_ssl_context", lambda *a, **k: None)
    return mgmt.create_app(_cfg())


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


def _login(client):
    return client.post("/auth/login", json={"username": "admin", "password": "pw"})


def test_auth_gate_blocks_before_login(app):
    with TestClient(app, base_url="https://testserver") as client:
        assert client.get("/auth/me").status_code == 401
        assert client.get("/ui/schema").status_code == 401
        assert client.get("/s/a/api/v1/status").status_code == 401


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
        assert client.post("/auth/logout").status_code == 200
        assert client.get("/auth/me").status_code == 401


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
        r = tc.post("/s/a/api/v1/vms/x/backup", json={"level": "full"})
        assert r.status_code == 502
        assert len(calls) == 1  # no retry for a body-carrying request


def test_session_cookie_is_secure(monkeypatch):
    """Management is HTTPS-only, so the session cookie must be marked Secure —
    the browser never sends it over a plaintext channel."""
    monkeypatch.setattr(mgmt, "_ssl_context", lambda *a, **k: None)
    with TestClient(mgmt.create_app(_cfg()), base_url="https://testserver") as client:
        resp = _login(client)
        assert resp.status_code == 200
        set_cookie = resp.headers.get("set-cookie", "").lower()
        assert "session=" in set_cookie
        assert "secure" in set_cookie


def test_mode_none_needs_no_login(monkeypatch):
    monkeypatch.setattr(mgmt, "_ssl_context", lambda *a, **k: None)
    cfg = _cfg(mode="none")
    with TestClient(mgmt.create_app(cfg), base_url="https://testserver") as client:
        assert client.get("/auth/me").status_code == 200


def test_local_session_expires_after_idle_timeout(monkeypatch):
    """A local session times out after `session_idle_timeout_minutes` of
    inactivity, but activity slides the clock forward."""
    monkeypatch.setattr(mgmt, "_ssl_context", lambda *a, **k: None)
    cfg = _cfg()
    cfg.session_idle_timeout_minutes = 30
    clock = {"now": 1_000_000}
    monkeypatch.setattr(mgmt.time, "time", lambda: clock["now"])
    with TestClient(mgmt.create_app(cfg), base_url="https://testserver") as client:
        assert _login(client).status_code == 200
        clock["now"] += 20 * 60  # active before the window closes
        assert client.get("/auth/me").status_code == 200  # slides last_seen forward
        clock["now"] += 20 * 60  # 20 min since that request: still inside 30 min
        assert client.get("/auth/me").status_code == 200
        clock["now"] += 31 * 60  # now idle past the timeout
        assert client.get("/auth/me").status_code == 401


def test_local_timeout_zero_disables_expiry(monkeypatch):
    monkeypatch.setattr(mgmt, "_ssl_context", lambda *a, **k: None)
    cfg = _cfg()
    cfg.session_idle_timeout_minutes = 0  # disabled
    clock = {"now": 1_000_000}
    monkeypatch.setattr(mgmt.time, "time", lambda: clock["now"])
    with TestClient(mgmt.create_app(cfg), base_url="https://testserver") as client:
        assert _login(client).status_code == 200
        clock["now"] += 100 * 3600  # days later
        assert client.get("/auth/me").status_code == 200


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
            # HTTPS-only gateway → HSTS is unconditional.
            assert "max-age=" in h["strict-transport-security"]
            csp = h["content-security-policy"]
            assert "default-src 'self'" in csp
            assert "object-src 'none'" in csp
            assert "frame-ancestors 'none'" in csp
            assert "img-src 'self' data:" in csp  # inline data: favicon


def test_login_works_against_a_hashed_stored_password(monkeypatch):
    from nc_backup.passwords import hash_password

    monkeypatch.setattr(mgmt, "_ssl_context", lambda *a, **k: None)
    cfg = _cfg()
    cfg.auth.local.password = hash_password("pw")
    with TestClient(mgmt.create_app(cfg), base_url="https://testserver") as c:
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
        assert (
            c.post(
                "/auth/login", json={"username": "admin", "password": "no"}
            ).status_code
            == 401
        )
