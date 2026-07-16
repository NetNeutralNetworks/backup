"""The management gateway ASGI app.

Serves the static SPA and reverse-proxies ``/s/{server}/*`` to the matching
backup server over HTTPS with that server's client certificate, behind an auth
gate (local fixed user or OIDC). Certs and secrets come from the unified config
(``ManagementConfig``) and never touch the browser.

Built by ``nc-backup serve-ui`` (see ``serve.py``). The backup API's config
schema is served at ``/ui/schema`` for the SPA's typed forms.
"""

from __future__ import annotations

import contextlib
import logging
import pathlib
import secrets
import ssl
import time
from collections.abc import AsyncIterator

import httpx2 as httpx
from starlette.applications import Starlette
from starlette.background import BackgroundTask
from starlette.middleware import Middleware
from starlette.middleware.sessions import SessionMiddleware
from starlette.requests import Request
from starlette.responses import (
    JSONResponse,
    RedirectResponse,
    Response,
    StreamingResponse,
)
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from ..config import AuthMode, CoreConfig, ManagementConfig
from ..passwords import verify_password

logger = logging.getLogger(__name__)

STATIC_DIR = pathlib.Path(__file__).parent / "static"

# End-to-end hop-by-hop headers we must not blindly copy through.
_SKIP_REQUEST_HEADERS = {"host", "connection", "keep-alive", "transfer-encoding"}
# Hop-by-hop headers only. Content-Length is END-TO-END and must be forwarded:
# dropping it forced every proxied response (including file downloads) into
# chunked framing with no definite length, which some browsers mishandle on
# reused connections. `transfer-encoding` is dropped because we re-stream the
# body ourselves (Starlette re-adds chunked when there's no Content-Length).
_SKIP_RESPONSE_HEADERS = {"connection", "keep-alive", "transfer-encoding"}
# Methods with no request body, safe to transparently retry once when a pooled
# upstream connection was closed by the backend and fails on reuse.
_RETRIABLE_METHODS = {"GET", "HEAD", "OPTIONS"}


def _ssl_context(cert: str, key: str, cacert: str) -> ssl.SSLContext:
    """One context carrying both the client identity and the server trust.

    (httpx can't combine ``verify=<cafile>`` with ``cert=``.)
    """
    ctx = ssl.create_default_context(cafile=cacert)
    ctx.load_cert_chain(certfile=cert, keyfile=key)
    return ctx


def create_app(mgmt: ManagementConfig) -> Starlette:
    mode = mgmt.auth.mode
    servers_meta = [{"id": s.id, "label": s.label, "url": s.url} for s in mgmt.servers]

    # One mTLS client per configured backend, keyed by id.
    clients: dict[str, httpx.AsyncClient] = {
        s.id: httpx.AsyncClient(
            base_url=s.url.rstrip("/"),
            verify=_ssl_context(str(s.cert), str(s.key), str(s.cacert)),
            timeout=httpx.Timeout(30.0, read=None),
        )
        for s in mgmt.servers
    }

    # OIDC client (prod). Registered lazily so `local`/`none` need no authlib.
    oauth_client = None
    if mode == AuthMode.OAUTH:
        from authlib.integrations.starlette_client import OAuth

        oa = mgmt.auth.oauth
        oauth = OAuth()
        oauth.register(
            name="oidc",
            server_metadata_url=f"{oa.issuer.rstrip('/')}/.well-known/openid-configuration",
            client_id=oa.client_id,
            client_secret=oa.client_secret,
            client_kwargs={"scope": " ".join(oa.scopes)},
        )
        oauth_client = oauth.oidc

    # Idle-session timeout (seconds) for local auth; 0 disables it.
    idle_timeout = mgmt.session_idle_timeout_minutes * 60

    def _authed(request: Request) -> bool:
        """Whether the request carries a still-valid session.

        `none` is always authed (no session). Both `local` and `oauth` sessions
        expire after `idle_timeout` seconds of inactivity (sliding — reset on each
        request); `oauth` is additionally capped by the IdP access token's expiry,
        whichever comes first.
        """
        if mode == AuthMode.NONE:
            return True
        if not request.session.get("user"):
            return False
        now = int(time.time())
        if mode == AuthMode.OAUTH:
            exp = request.session.get("token_expires_at")
            if exp is not None and now >= int(exp):
                request.session.clear()  # access token expired → re-authenticate
                return False
        # Sliding idle timeout (both local and oauth).
        if idle_timeout > 0:
            last = request.session.get("last_seen", now)
            if now - last > idle_timeout:
                request.session.clear()
                return False
            request.session["last_seen"] = now
        return True

    async def proxy_to(client: httpx.AsyncClient, upstream_path: str, request: Request) -> Response:
        headers = {
            k: v for k, v in request.headers.items() if k.lower() not in _SKIP_REQUEST_HEADERS
        }
        # A body-less request can be rebuilt and retried; one carrying a body
        # streams it straight through (consumed once) and is not retried.
        retriable = request.method in _RETRIABLE_METHODS
        content = None if retriable else request.stream()
        # Retry once on a connection-level error: httpx pools keepalive
        # connections to the backend, and one the backend has since closed only
        # fails when it's reused — before any bytes are sent. Without this, that
        # stale connection surfaces as a spurious 502 (e.g. a download that
        # errors right after a previous one), clearing only on the next request.
        attempts = 2 if retriable else 1
        upstream_response = None
        for attempt in range(attempts):
            upstream_request = client.build_request(
                request.method,
                upstream_path,
                params=request.url.query,
                headers=headers,
                content=content,
            )
            try:
                upstream_response = await client.send(upstream_request, stream=True)
                break
            except (httpx.ConnectError, httpx.RemoteProtocolError) as exc:
                if attempt + 1 < attempts:
                    logger.info(
                        "proxy: retrying %s %s after a stale upstream connection: %s",
                        request.method, upstream_path, exc,
                    )
                    continue
                return _bad_gateway(client, request, upstream_path, exc)
            except httpx.HTTPError as exc:
                return _bad_gateway(client, request, upstream_path, exc)
        assert upstream_response is not None
        return StreamingResponse(
            upstream_response.aiter_raw(),
            status_code=upstream_response.status_code,
            headers={
                k: v
                for k, v in upstream_response.headers.items()
                if k.lower() not in _SKIP_RESPONSE_HEADERS
            },
            background=BackgroundTask(upstream_response.aclose),
        )

    def _bad_gateway(
        client: httpx.AsyncClient, request: Request, upstream_path: str, exc: Exception
    ) -> Response:
        # The browser gets the 502; leave a server-side trace too so backend
        # connectivity problems show up in the UI's own log.
        logger.warning(
            "proxy: upstream %s unreachable (%s %s): %s",
            client.base_url, request.method, upstream_path, exc,
        )
        return Response(
            f"upstream backup API unreachable: {exc}", status_code=502, media_type="text/plain"
        )

    async def proxy(request: Request) -> Response:
        if not _authed(request):
            return JSONResponse({"detail": "authentication required"}, status_code=401)
        server = request.path_params["server"]
        client = clients.get(server)
        if client is None:
            return JSONResponse({"detail": f"unknown server '{server}'"}, status_code=404)
        rest = request.path_params.get("path")
        upstream_path = "/health" if rest is None else f"/api/{rest}"
        return await proxy_to(client, upstream_path, request)

    # ---- /ui (proxy-local, gated) ----

    config_schema = CoreConfig.model_json_schema()

    async def schema(request: Request) -> Response:
        if not _authed(request):
            return JSONResponse({"detail": "authentication required"}, status_code=401)
        return JSONResponse(config_schema)

    # ---- /auth ----

    async def auth_me(request: Request) -> Response:
        if not _authed(request):
            return JSONResponse({"detail": "not authenticated"}, status_code=401)
        return JSONResponse(
            {"user": request.session.get("user", "dev"), "mode": mode.value, "servers": servers_meta}
        )

    async def auth_login(request: Request) -> Response:
        if mode == AuthMode.LOCAL:
            body = await request.json()
            cfg = mgmt.auth.local
            ok = body.get("username") == cfg.username and verify_password(
                str(body.get("password", "")), str(cfg.password)
            )
            if not ok:
                client_host = request.client.host if request.client else "?"
                logger.warning(
                    "failed login for user '%s' from %s",
                    body.get("username", ""), client_host,
                )
                return JSONResponse({"detail": "invalid credentials"}, status_code=401)
            request.session["user"] = cfg.username
            request.session["last_seen"] = int(time.time())  # start the idle clock
            return JSONResponse({"user": cfg.username})
        if mode == AuthMode.OAUTH:
            redirect_uri = mgmt.auth.oauth.redirect_base.rstrip("/") + "/auth/callback"
            return await oauth_client.authorize_redirect(request, redirect_uri)
        return JSONResponse({"detail": "auth disabled"}, status_code=400)

    async def auth_callback(request: Request) -> Response:
        if mode != AuthMode.OAUTH:
            return JSONResponse({"detail": "auth disabled"}, status_code=400)
        token = await oauth_client.authorize_access_token(request)
        claims = token.get("userinfo") or {}
        request.session["user"] = claims.get("email") or claims.get("sub") or "user"
        # Bound the session by the access token's lifetime (absolute epoch, if the
        # IdP provided one); _authed expires the session when it passes.
        request.session["token_expires_at"] = token.get("expires_at")
        request.session["last_seen"] = int(time.time())  # start the idle clock too
        return RedirectResponse("/", status_code=302)

    async def auth_logout(request: Request) -> Response:
        request.session.clear()
        return JSONResponse({"ok": True})

    @contextlib.asynccontextmanager
    async def lifespan(_: Starlette) -> AsyncIterator[None]:
        yield
        for client in clients.values():
            await client.aclose()

    methods = ["GET", "POST", "PUT", "DELETE", "PATCH"]
    routes = [
        Route("/auth/me", auth_me, methods=["GET"]),
        Route("/auth/login", auth_login, methods=["GET", "POST"]),
        Route("/auth/callback", auth_callback, methods=["GET"]),
        Route("/auth/logout", auth_logout, methods=["POST"]),
        Route("/ui/schema", schema, methods=["GET"]),
        Route("/s/{server}/health", proxy, methods=["GET"]),
        Route("/s/{server}/api/{path:path}", proxy, methods=methods),
        Mount("/", StaticFiles(directory=STATIC_DIR, html=True), name="static"),
    ]
    # SessionMiddleware needs itsdangerous. A random secret means sessions drop
    # on restart — warn so operators set a stable one in prod.
    secret = mgmt.session_secret
    if not secret:
        secret = secrets.token_hex(32)
        logger.warning(
            "management.session_secret unset — using a random secret; "
            "logins will not survive a restart"
        )
    # Management is HTTPS-only, so the session cookie is always Secure — the
    # browser never sends it in cleartext.
    middleware = [
        Middleware(
            SessionMiddleware,
            secret_key=secret,
            same_site="lax",
            https_only=True,
        )
    ]
    app = Starlette(routes=routes, middleware=middleware, lifespan=lifespan)
    app.state.clients = clients  # exposed for tests / introspection
    return app
