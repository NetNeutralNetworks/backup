"""The gateway ASGI app.

Serves the static SPA and reverse-proxies ``/s/{server}/*`` to the matching backup
server over HTTPS with that server's client certificate, behind an auth gate (local
user or OIDC). Certs and secrets come from ``GatewayConfig`` and never touch the
browser. Built by ``nc-backup serve-gateway``; the backup API's config schema is
served at ``/ui/schema`` for the SPA's typed forms.
"""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import ipaddress
import logging
import math
import pathlib
import re
import secrets
import ssl
import sys
import time
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from urllib.parse import urlsplit

import httpx2 as httpx
from starlette.applications import Starlette
from starlette.background import BackgroundTask
from starlette.middleware import Middleware
from starlette.middleware.gzip import GZipMiddleware
from starlette.middleware.sessions import SessionMiddleware
from starlette.requests import Request
from starlette.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
    Response,
    StreamingResponse,
)
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from joserfc.jwk import OKPKey

from .. import __version__
from ..config import AuthMode, CoreConfig, GatewayConfig, server_bundle, state_dir
from ..auth.passwords import hash_password, verify_password
from ..auth.rbac import Permission, role_grants
from ..auth.security import ASSERTION_HEADER, ASSERTION_TTL, mint_assertion
from ..util import GZIP_OPTIONS
from .broker import EventBroker
from .cache import FleetCache
from .fleet import SharedResults, make_fleet_routes
from .servers import make_server_routes, restart_required
from .ingest import FleetIngest
from .metrics_relay import MetricsRelay
from .store import GatewayStore
from .responses import admin_required, cross_origin_refused, unauthorized

logger = logging.getLogger(__name__)

STATIC_DIR = pathlib.Path(__file__).parent / "static"
# A relative `src`/`href` of the UI's page: one of its own files.
_OWN_FILE = re.compile(r'\b(src|href)="(?![a-z]+:|[/#])([^"]+)"')
_IMPORT = re.compile(r'(?:from|import) "\./([\w-]+\.js)"')


class _KeptFiles(StaticFiles):
    """The UI's files under `/static/<stamp>/`. The stamp changes with the
    files, so a browser may keep what it got under one."""

    def file_response(self, *args: object, **kwargs: object) -> Response:
        response = super().file_response(*args, **kwargs)
        response.headers["cache-control"] = "public, max-age=31536000, immutable"
        return response


def _modules() -> list[str]:
    """`main.js` and every module it loads, directly or not."""
    found: list[str] = []
    todo = ["main.js"]
    while todo:
        name = todo.pop()
        if name not in found:
            found.append(name)
            text = (STATIC_DIR / "js" / name).read_text(encoding="utf-8")
            todo += _IMPORT.findall(text)
    return found


def index(request: Request) -> Response:
    """The UI's page, pointing at its files under the current stamp (their
    names, sizes and change times) and preloading its modules."""
    stats = [(p, p.stat()) for p in sorted(STATIC_DIR.rglob("*")) if p.is_file()]
    seen = [(str(p), stat.st_size, stat.st_mtime_ns) for p, stat in stats]
    base = f"/static/{hashlib.sha256(repr(seen).encode()).hexdigest()[:16]}/"
    html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    preload = "".join(
        f'<link rel="modulepreload" href="{base}js/{name}">' for name in _modules()
    )
    html = _OWN_FILE.sub(rf'\1="{base}\2"', html)
    return HTMLResponse(html.replace("</head>", f"{preload}</head>", 1))


# A valid hash to verify against when a login names an unknown user, so the
# response time doesn't reveal whether the username exists.
_DUMMY_PW_HASH = hash_password(secrets.token_hex(16))

# Re-mint a cached assertion when it has less than this long left to live.
_MINT_SKEW = 30

# Refresh an OAuth access token this many seconds before it expires.
_TOKEN_REFRESH_SKEW = 60
# Drop server-side refresh tokens untouched for this long (dead sessions).
_TOKEN_RETENTION = timedelta(days=1)
# While the IdP is unreachable, retry a due refresh this often (seconds) until
# the access token expires.
_IDP_RETRY = 15


# Discovery endpoints the gateway may contact or send the browser to.
_IDP_ENDPOINTS = (
    "authorization_endpoint",
    "token_endpoint",
    "jwks_uri",
    "userinfo_endpoint",
    "end_session_endpoint",
)


def _check_idp_metadata(metadata: dict, issuer: str) -> None:
    """Fail closed on discovery metadata that isn't exactly the configured
    issuer's, or that points at a non-https endpoint (OIDC Discovery §4.3)."""
    if metadata.get("issuer") != issuer:
        raise ValueError(
            f"IdP discovery reports issuer {metadata.get('issuer')!r}, "
            f"configured {issuer!r}"
        )
    for key in _IDP_ENDPOINTS:
        url = metadata.get(key)
        if url is not None and urlsplit(str(url)).scheme != "https":
            raise ValueError(f"IdP discovery {key} is not https: {url!r}")


def _id_token_claims_options(issuer: str | None, client_id: str) -> dict:
    """Claims every ID token must carry: the IdP's issuer, this client in `aud`,
    and a subject. authlib alone pins only `iss`, never `aud`."""
    if not issuer:
        raise ValueError("IdP discovery metadata names no issuer")
    return {
        "iss": {"essential": True, "value": issuer},
        "aud": {"essential": True, "value": client_id},
        "sub": {"essential": True},
    }


_IDP_DOWN_PAGE = (
    "<!doctype html><title>Sign-in unavailable</title>"
    "<p>The identity provider is unreachable. Use the break-glass login, "
    'or try again later.</p><p><a href="/">Back</a></p>'
)


class _LoginThrottle:
    """Back-off after failed password logins, per (username, source): no
    lockout, just a doubling wait (capped) between attempts once `_FREE`
    failures are used up."""

    _FREE = 3
    _MAX_DELAY = 30
    _FORGET = 900  # seconds after the last failure that the count resets
    _CAP = 4096  # tracked keys; the oldest is dropped beyond this

    def __init__(self) -> None:
        self._fails: dict[tuple[str, str], tuple[int, float]] = {}

    def _count(self, key: tuple[str, str], now: float) -> tuple[int, float]:
        n, last = self._fails.get(key, (0, 0.0))
        return (n, last) if now - last < self._FORGET else (0, 0.0)

    def retry_after(self, key: tuple[str, str]) -> int:
        """Seconds until `key` may try again (0 = now)."""
        now = time.monotonic()
        n, last = self._count(key, now)
        if n < self._FREE:
            return 0
        delay = min(2 ** (n - self._FREE), self._MAX_DELAY)
        return max(0, math.ceil(last + delay - now))

    def failed(self, key: tuple[str, str]) -> None:
        now = time.monotonic()
        n, _ = self._count(key, now)
        self._fails.pop(key, None)  # re-insert so dict order is oldest-first
        if len(self._fails) >= self._CAP:
            self._fails.pop(next(iter(self._fails)))
        self._fails[key] = (n + 1, now)

    def succeeded(self, key: tuple[str, str]) -> None:
        self._fails.pop(key, None)


# Never copied through: the hop-by-hop set, the inbound assertion (always
# re-minted, so a browser can't smuggle one), and the browser's credentials —
# the backend authenticates by mTLS plus the assertion, and forwarding our
# bearer-equivalent session cookie would give every server a replayable login.
_SKIP_REQUEST_HEADERS = {
    "host",
    "connection",
    "keep-alive",
    "transfer-encoding",
    "cookie",
    "authorization",
    ASSERTION_HEADER,
}
# Hop-by-hop headers only. Content-Length is END-TO-END and must be forwarded:
# without it every proxied response falls back to chunked framing with no definite
# length, which some browsers mishandle on reused connections. `transfer-encoding`
# goes because we re-stream the body ourselves.
_SKIP_RESPONSE_HEADERS = {"connection", "keep-alive", "transfer-encoding"}
# Methods with no request body, safe to transparently retry once when a pooled
# upstream connection was closed by the backend and fails on reuse.
_RETRIABLE_METHODS = {"GET", "HEAD", "OPTIONS"}

# Response security headers stamped on every gateway response. The gateway is
# HTTPS-only, so HSTS is unconditional. Keys are lowercase (ASGI convention).
#
# `script-src`/`style-src` carry 'unsafe-inline' because the SPA uses an inline
# theme-bootstrap script, inline event handlers and inline `style=` attributes.
# Everything else is locked to same-origin.
_CSP = "; ".join(
    (
        "default-src 'self'",
        "base-uri 'self'",
        "object-src 'none'",
        "frame-ancestors 'none'",
        "img-src 'self' data:",  # favicon is an inline data: SVG
        "font-src 'self'",
        "style-src 'self' 'unsafe-inline'",
        "script-src 'self' 'unsafe-inline'",
        "connect-src 'self'",  # API/SSE are all same-origin via the proxy
        "form-action 'self'",
    )
)
# The docs viewer (`/s/{server}/docs`, vendored ReDoc) runs no inline script, so
# its page drops 'unsafe-inline' from script-src. Set per-response on that page
# only; SecurityHeadersMiddleware skips headers a response already set.
_DOCS_CSP = "; ".join(
    (
        "default-src 'self'",
        "base-uri 'self'",
        "object-src 'none'",
        "frame-ancestors 'none'",
        "img-src 'self' data:",
        "font-src 'self'",
        "style-src 'self' 'unsafe-inline'",
        "script-src 'self'",
        "connect-src 'self'",
        "form-action 'self'",
    )
)
_SECURITY_HEADERS: dict[str, str] = {
    "content-security-policy": _CSP,
    "strict-transport-security": "max-age=63072000; includeSubDomains",
    "x-content-type-options": "nosniff",
    "x-frame-options": "DENY",  # redundant with frame-ancestors, kept for old UAs
    "referrer-policy": "no-referrer",
    "cross-origin-opener-policy": "same-origin",
    "permissions-policy": "geolocation=(), camera=(), microphone=(), payment=()",
    # Force revalidation instead of stale caches: the UI's page and a static
    # file asked for outside `/static/<stamp>/` answer 304 via StaticFiles'
    # ETag/Last-Modified,
    # and API responses are dynamic. Skipped when a response sets its own.
    "cache-control": "no-cache",
}


class SecurityHeadersMiddleware:
    """Stamp fixed security headers on every HTTP response.

    Pure-ASGI (not ``BaseHTTPMiddleware``) so it never buffers the proxy's
    streamed SSE / downloads — it only rewrites the ``http.response.start``
    headers. Skips any header a response already set, so it can't clobber an
    upstream value.
    """

    def __init__(self, app: object, headers: dict[str, str]) -> None:
        self.app = app
        self._headers = [
            (k.encode("latin-1"), v.encode("latin-1")) for k, v in headers.items()
        ]

    async def __call__(self, scope: dict, receive: object, send: object) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_wrapper(message: dict) -> None:
            if message["type"] == "http.response.start":
                raw = message.setdefault("headers", [])
                present = {k.lower() for k, _ in raw}
                raw.extend((k, v) for k, v in self._headers if k not in present)
            await send(message)

        await self.app(scope, receive, send_wrapper)


def _ssl_context(cert: str, key: str, cacert: str) -> ssl.SSLContext:
    """One context carrying both the client identity and the server trust.

    (httpx can't combine ``verify=<cafile>`` with ``cert=``.)
    """
    ctx = ssl.create_default_context(cafile=cacert)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    ctx.load_cert_chain(certfile=cert, keyfile=key)
    return ctx


def _client_is_loopback(request: Request) -> bool:
    """True only when the request's transport peer is a loopback address.

    Uses the real connection peer (``request.client``), never a forwarded
    header, so it can't be spoofed. IPv4-mapped IPv6 peers (``::ffff:127.0.0.1``,
    as a dual-stack ``::`` bind reports v4 clients) are unwrapped first. Fails
    closed when the peer is unknown or unparseable.
    """
    if request.client is None:
        return False
    try:
        ip = ipaddress.ip_address(request.client.host)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip.is_loopback


def same_origin(request: Request) -> bool:
    """True when the request carries an Origin matching this gateway's own.

    The only CSRF defence on gateway-local state-changing routes beyond the
    session cookie's SameSite=lax. Fails closed on a missing Origin: browsers send
    it on every `fetch` that isn't a plain GET, and nothing else legitimately POSTs
    here — the CLI edits the config file directly.
    """
    origin = request.headers.get("origin")
    return bool(origin) and origin == f"{request.url.scheme}://{request.url.netloc}"


def create_app(
    gateway: GatewayConfig, config_path: pathlib.Path | str | None = None
) -> Starlette:
    """Build the gateway app.

    `config_path` is the gateway config file the server-management routes edit;
    without it they refuse to write and nothing can report a pending restart.
    """
    mode = gateway.auth.mode
    if mode == AuthMode.LOCAL and not (gateway.auth.local and gateway.auth.local.users):
        logger.warning(
            "auth.mode=local with no users configured — every login is rejected; "
            "add auth.local.users to the gateway config"
        )
    servers_meta = [
        {"id": s.id, "label": s.label, "url": s.url} for s in gateway.servers
    ]

    # Server-side session state: OAuth refresh tokens live here, keyed by an
    # opaque sid the cookie carries, so the token is never sent to the browser.
    store = GatewayStore(state_dir() / "gateway.db")

    # Cross-server aggregation cache: a separate, disposable SQLite file mirroring
    # each backend's read-models (jobs/metrics rollups/audit), keyed by server_id.
    # Own file so wiping it never drops OAuth sessions and its churn doesn't
    # contend with the auth write path.
    cache = FleetCache(state_dir() / "fleet-cache.db")

    # One mTLS client per configured backend, keyed by id; each server's bundle
    # lives at its derived server_bundle(id) paths. A server whose bundle is
    # missing or unloadable gets no client — it 404s at the proxy and shows as
    # not live in the UI — rather than taking the whole gateway down.
    bundles = {s.id: server_bundle(s.id) for s in gateway.servers}
    clients: dict[str, httpx.AsyncClient] = {}
    for s in gateway.servers:
        b = bundles[s.id]
        try:
            ctx = _ssl_context(str(b.cert), str(b.key), str(b.cacert))
        except (OSError, ssl.SSLError) as exc:
            logger.error(
                "gateway: server '%s' has no usable mTLS bundle in %s (%s); "
                "it will not be proxied — enroll it and restart",
                s.id,
                b.cert.parent,
                exc,
            )
            continue
        clients[s.id] = httpx.AsyncClient(
            base_url=s.url.rstrip("/"),
            verify=ctx,
            timeout=httpx.Timeout(30.0, read=None),
        )

    # The gateway private key each backend authenticates us with is also the key
    # we sign that backend's user assertions with (channel binding). A server
    # whose key can't be loaded proxies without an assertion — the backend then
    # rejects those requests (403), since a gateway cert must carry an assertion.
    signing_keys: dict[str, OKPKey] = {}
    for s in gateway.servers:
        try:
            signing_keys[s.id] = OKPKey.import_key(bundles[s.id].key.read_bytes())
        except (OSError, ValueError) as exc:
            logger.error(
                "gateway: no signing key for server '%s' (%s); its requests "
                "will carry no user assertion",
                s.id,
                exc,
            )

    # The `server` assertion claim: the hostname we TLS-verify the backend as.
    # The backend accepts only its own TLS cert names, so an assertion minted
    # for one backend is rejected by every other. An unparseable URL yields ""
    # which matches no backend (fail closed).
    server_hosts: dict[str, str] = {
        s.id: (urlsplit(s.url).hostname or "").lower() for s in gateway.servers
    }

    # Caching wrapper around security.mint_assertion: one token per
    # (server, user, role), re-minted when near expiry.
    _mint_cache: dict[tuple[str, str, str], tuple[str, int]] = {}

    def _mint_assertion(server_id: str, user: str, role: str) -> str | None:
        key = signing_keys.get(server_id)
        if key is None:
            return None
        now = int(time.time())
        cache_key = (server_id, user, role)
        cached = _mint_cache.get(cache_key)
        if cached is not None and cached[1] - now > _MINT_SKEW:
            return cached[0]
        token = mint_assertion(
            key, user=user, role=role, server=server_hosts.get(server_id, "")
        )
        _mint_cache[cache_key] = (token, now + ASSERTION_TTL)
        return token

    # Live event fan-out: ingest publishes job/audit events here as they land and
    # the /fleet/*/stream endpoints subscribe. Same event loop, so no locking.
    broker = EventBroker()

    # On-demand relay of each backend's /metrics/stream to the all-scope Metrics
    # page (host/repo telemetry is fanned out, never stored). Authenticates as a
    # fixed least-privilege metrics-read identity; upstream connections open only
    # while a browser is watching. Independent of the fleet cache.
    metrics_relay = (
        MetricsRelay(
            clients=clients,
            mint_assertion=_mint_assertion,
            servers=[s.id for s in gateway.servers],
            user="gateway-metrics",
            role="metrics",
        )
        if gateway.servers
        else None
    )
    # Shared fan-out results for the /fleet/* live sweeps (clusters,
    # repositories, host/repo metrics): single-flight + short TTL across
    # viewers; invalidated by the proxy after any mutating backend call so a
    # post-edit cross-server read is never stale.
    shared_results = SharedResults()

    ingest: FleetIngest | None = None
    if gateway.cache.enabled and gateway.servers:
        ingest = FleetIngest(
            cache=cache,
            clients=clients,
            mint_assertion=_mint_assertion,
            servers=[s.id for s in gateway.servers],
            settings=gateway.cache,
            broker=broker,
        )

    dev_role = gateway.auth.dev_role

    # OIDC client (prod). Registered lazily so `local`/`none` need no authlib.
    oauth_client = None
    idp_error: type[Exception] = httpx.HTTPError
    if mode == AuthMode.OAUTH:
        # authlib's Starlette/OIDC client does a plain `import httpx`. We ship
        # httpx2 (aliased as httpx everywhere), so register it under the "httpx"
        # module name before importing authlib. setdefault: a real classic httpx
        # still wins if it's ever installed.
        sys.modules.setdefault("httpx", httpx)
        # Network / 5xx failures reaching the IdP, from the module authlib uses.
        idp_error = sys.modules["httpx"].HTTPError
        from authlib.integrations.starlette_client import OAuth

        oa = gateway.auth.oauth
        oauth = OAuth()
        oauth.register(
            name="oidc",
            server_metadata_url=f"{oa.issuer.rstrip('/')}/.well-known/openid-configuration",
            client_id=oa.client_id,
            client_secret=oa.client_secret,
            client_kwargs={
                "scope": " ".join(oa.scopes),
                "code_challenge_method": "S256",
            },
        )
        oauth_client = oauth.oidc

    async def _claims_options() -> dict:
        """Checked IdP metadata → the claims every ID token must carry. Also the
        gate before any IdP endpoint from discovery is used."""
        metadata = await oauth_client.load_server_metadata()
        _check_idp_metadata(metadata, gateway.auth.oauth.issuer)
        return _id_token_claims_options(
            metadata.get("issuer"), gateway.auth.oauth.client_id
        )

    def _oidc_role(claims: dict) -> str | None:
        """Map an OIDC user's groups to a role (first declared match wins).

        No match → `default_role`, or None to deny login (fail closed).
        """
        oa = gateway.auth.oauth
        groups = claims.get(oa.groups_claim) or []
        if isinstance(groups, str):
            groups = [groups]
        group_set = set(groups)
        for group, role in oa.group_roles.items():
            if group in group_set:
                return role
        return oa.default_role

    # Idle-session timeout (seconds) for local auth; 0 disables it.
    idle_timeout = gateway.session_idle_timeout_minutes * 60

    throttle = _LoginThrottle()
    # Local users alongside oauth are break-glass accounts.
    breakglass = mode == AuthMode.OAUTH and bool(
        gateway.auth.local and gateway.auth.local.users
    )

    def _local_stamp(user) -> str:
        # Bind the session to the current account without exposing its password hash.
        data = (user.username, user.role, user.password, mode.value)
        return hmac.digest(secret.encode(), repr(data).encode(), "sha256").hex()

    def _authed(request: Request) -> bool:
        """Whether the request carries a still-valid session.

        `none` (dev only) has no session and is authed only for loopback peers,
        so a wide bind can't expose the unauthenticated UI to the network. Both
        `local` and `oauth` sessions expire after `idle_timeout` seconds of
        inactivity (sliding — reset on each request); `oauth` is additionally
        capped by the IdP access token's expiry, whichever comes first.
        """
        if mode == AuthMode.NONE:
            request.session.clear()
            return _client_is_loopback(request)
        username = request.session.get("user")
        if not username:
            return False
        if request.session.get("mechanism") == "local":
            local = gateway.auth.local
            user = (
                next((u for u in local.users if u.username == username), None)
                if local
                else None
            )
            if user is None or not secrets.compare_digest(
                request.session.get("account", ""), _local_stamp(user)
            ):
                request.session.clear()
                return False
        elif mode != AuthMode.OAUTH or request.session.get("mechanism") != "oidc":
            request.session.clear()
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

    def _end_session(request: Request, sid: str | None, reason: str) -> bool:
        """Revoke an OAuth session: drop its refresh token, audit, clear it."""
        user = request.session.get("user")
        logger.info("ending OIDC session of '%s': %s", user, reason)
        store.record_auth(
            "session.revoked", actor=user, mechanism="oidc", detail=reason
        )
        if sid:
            store.delete_session(sid)
        request.session.clear()
        return False

    async def _refresh_oauth_token(request: Request) -> bool:
        """Silently renew the OAuth access token when it's near expiry.

        Uses the refresh token captured at login (oauth mode only). Each refresh
        must carry a valid ID token for the same `sub`; the role is re-mapped
        from its groups. Returns False (and clears the session) when the IdP
        rejected the refresh, the identity no longer qualifies, or the IdP was
        unreachable past the access token's expiry. True when nothing was due,
        the refresh succeeded, or the IdP was unreachable while the token is
        still valid (retried after `_IDP_RETRY`).
        """
        if mode != AuthMode.OAUTH or not request.session.get("user"):
            return True
        exp = request.session.get("token_expires_at")
        sid = request.session.get("sid")
        now = int(time.time())
        # No expiry to track, or still comfortably fresh → nothing to do.
        if exp is None or int(exp) - now > _TOKEN_REFRESH_SKEW:
            return True
        # A refresh just failed on an unreachable IdP: wait before the next try.
        if now < int(exp) and now < request.session.get("refresh_retry_at", 0):
            return True
        # The refresh token lives server-side, never in the cookie.
        refresh = store.get_refresh_token(sid) if sid else None
        if not refresh:
            return True  # IdP issued none, or the row is gone → ends at expiry
        try:
            token = await oauth_client.fetch_access_token(
                grant_type="refresh_token", refresh_token=refresh
            )
        except idp_error as exc:
            # IdP unreachable: retry while the access token is still valid, but
            # never extend the session past it. Break-glass covers longer outages.
            if now >= int(exp):
                return _end_session(
                    request, sid, f"IdP unreachable past token expiry: {exc}"
                )
            logger.warning("oauth token refresh failed, IdP unreachable: %s", exc)
            request.session["refresh_retry_at"] = now + _IDP_RETRY
            return True
        except Exception as exc:  # invalid_grant / revoked
            return _end_session(request, sid, f"refresh rejected: {exc}")
        # Rotate the stored refresh token if the IdP returned a new one.
        new_refresh = token.get("refresh_token")
        if new_refresh:
            store.put_refresh_token(sid, new_refresh)
        # Re-check who the user is and what they may do, so group removals and
        # group_roles changes reach live sessions. No nonce: a refreshed ID
        # token need not carry one; signature, iss, aud and exp are checked.
        try:
            claims = await oauth_client.parse_id_token(
                token, nonce=None, claims_options=await _claims_options()
            )
        except Exception as exc:
            return _end_session(request, sid, f"invalid refreshed ID token: {exc}")
        if not claims:
            return _end_session(request, sid, "refresh returned no ID token")
        if claims.get("sub") != request.session.get("sub"):
            return _end_session(request, sid, "refreshed ID token subject changed")
        role = _oidc_role(claims)
        if role is None:
            return _end_session(request, sid, "no group mapped to a role")
        if role != request.session.get("role"):
            logger.info(
                "OIDC role of '%s' changed: %s → %s",
                request.session.get("user"),
                request.session.get("role"),
                role,
            )
            request.session["role"] = role
        request.session["token_expires_at"] = token.get("expires_at")
        request.session.pop("refresh_retry_at", None)
        return True

    async def _authed_ok(request: Request) -> bool:
        """Async auth gate: renew the OAuth token if due, then check validity."""
        if not await _refresh_oauth_token(request):
            return False
        return _authed(request)

    def _session_role(request: Request) -> str | None:
        """The session's backend role (dev role under mode=none, matching proxy)."""
        role = request.session.get("role")
        if mode == AuthMode.NONE and not role:
            return dev_role
        return role

    def _session_identity(request: Request) -> tuple[str | None, str | None]:
        """The session's (user, role) as the proxy would mint it — for fleet
        fan-out reads that hit each backend as the signed-in user."""
        user = request.session.get("user")
        role = request.session.get("role")
        if mode == AuthMode.NONE and not user:
            user, role = "dev", dev_role
        return user, role

    async def proxy_to(
        client: httpx.AsyncClient, upstream_path: str, request: Request
    ) -> Response:
        headers = {
            k: v
            for k, v in request.headers.items()
            if k.lower() not in _SKIP_REQUEST_HEADERS
        }
        # Convey this session's user + role to the backend as a signed assertion
        # (mode=none has no session → the dev user/role). The backend honors it
        # only over our gateway channel, and any inbound header was stripped above.
        server_id = request.path_params["server"]
        user, role = _session_identity(request)
        if not user or not role:
            # Unreachable behind _authed (login always sets both); fail closed.
            return unauthorized()
        token = _mint_assertion(server_id, user, role)
        if token is not None:
            headers[ASSERTION_HEADER] = token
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
                        request.method,
                        upstream_path,
                        exc,
                    )
                    continue
                return _bad_gateway(client, request, upstream_path, exc)
            except httpx.HTTPError as exc:
                return _bad_gateway(client, request, upstream_path, exc)
        assert upstream_response is not None
        if not retriable and upstream_response.status_code < 400:
            # A mutating call may have changed config-derived state (clusters,
            # repositories) — drop shared fan-out results so the next
            # cross-server read reflects it.
            shared_results.invalidate()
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
            client.base_url,
            request.method,
            upstream_path,
            exc,
        )
        return Response(
            f"upstream backup API unreachable: {exc}",
            status_code=HTTPStatus.BAD_GATEWAY,
            media_type="text/plain",
        )

    async def _gated_client(
        request: Request,
    ) -> tuple[httpx.AsyncClient | None, Response | None]:
        """Session gate + server lookup shared by the /s/{server}/* routes."""
        if not await _authed_ok(request):
            return None, unauthorized()
        server = request.path_params["server"]
        client = clients.get(server)
        if client is None:
            return None, JSONResponse(
                {"detail": f"unknown server '{server}'"},
                status_code=HTTPStatus.NOT_FOUND,
            )
        return client, None

    async def proxy(request: Request) -> Response:
        client, err = await _gated_client(request)
        if err is not None or client is None:  # client None never happens without err
            return err or Response(status_code=HTTPStatus.UNAUTHORIZED)
        # CSRF gate on mutations: a cross-site form must never reach the
        # backend's mutating API through the session cookie.
        if request.method not in ("GET", "HEAD") and not same_origin(request):
            return JSONResponse(
                {"detail": "cross-origin request refused"},
                status_code=HTTPStatus.FORBIDDEN,
            )
        rest = request.path_params.get("path")
        upstream_path = "/health" if rest is None else f"/api/{rest}"
        return await proxy_to(client, upstream_path, request)

    async def proxy_openapi(request: Request) -> Response:
        client, err = await _gated_client(request)
        if err is not None or client is None:
            return err or Response(status_code=HTTPStatus.UNAUTHORIZED)
        return await proxy_to(client, "/openapi.json", request)

    async def api_docs(request: Request) -> Response:
        """ReDoc shell for the backend's schema — static assets plus a
        same-origin fetch of /s/{server}/openapi.json, under the docs CSP."""
        _, err = await _gated_client(request)
        if err:
            return err
        return FileResponse(
            STATIC_DIR / "docs.html",
            headers={"content-security-policy": _DOCS_CSP},
        )

    # ---- liveness ----

    async def health(request: Request) -> Response:
        """The process is up and the TLS listener is serving.

        Unauthenticated by design, so it says nothing about the session, the
        config or the managed backends.
        """
        return JSONResponse({"status": "ok"})

    # ---- /ui (proxy-local, gated) ----

    config_schema = CoreConfig.model_json_schema()

    async def schema(request: Request) -> Response:
        if not await _authed_ok(request):
            return unauthorized()
        return JSONResponse(config_schema)

    # ---- /auth ----

    async def auth_me(request: Request) -> Response:
        if not await _authed_ok(request):
            # Include mode so the logged-out SPA knows to show the SSO button
            # (oauth) vs. the username/password form (local), and whether the
            # break-glass form applies.
            return JSONResponse(
                {
                    "detail": "not authenticated",
                    "mode": mode.value,
                    "breakglass": breakglass,
                },
                status_code=HTTPStatus.UNAUTHORIZED,
            )
        return JSONResponse(
            {
                "user": request.session.get("user", "dev"),
                "role": request.session.get("role", dev_role),
                "mode": mode.value,
                # This gateway's own build, for the UI's footer. Authenticated
                # only — an unauthenticated caller learns no version from here.
                "version": __version__,
                "servers": servers_meta,
                # The SPA's boot payload and its keepalive ping, so the pending
                # -restart banner appears without polling anything new.
                "restart_required": restart_required(gateway, config_path),
            }
        )

    async def password_login(request: Request) -> Response:
        """Local username/password login: the `local` mode's login, and the
        break-glass login in `oauth` mode (for when the IdP is unreachable)."""
        try:
            body = await request.json()
        except ValueError:
            body = None
        if not isinstance(body, dict):
            return JSONResponse(
                {"detail": "expected a JSON object"},
                status_code=HTTPStatus.BAD_REQUEST,
            )
        username = str(body.get("username", ""))
        client_host = request.client.host if request.client else "?"
        mechanism = "local" if mode == AuthMode.LOCAL else "breakglass"
        key = (username, client_host)
        wait = throttle.retry_after(key)
        if wait:
            return JSONResponse(
                {"detail": f"too many failed logins, retry in {wait}s"},
                status_code=HTTPStatus.TOO_MANY_REQUESTS,
                headers={"Retry-After": str(wait)},
            )
        users = gateway.auth.local.users if gateway.auth.local else []
        user = next((u for u in users if u.username == username), None)
        # Verify against the user's hash, or a fixed dummy when the username
        # is unknown, so a bad username and a bad password cost the same time.
        stored = user.password if user is not None else _DUMMY_PW_HASH
        ok = verify_password(str(body.get("password", "")), stored)
        if user is None or not ok:
            throttle.failed(key)
            logger.warning(
                "failed %s login for user '%s' from %s",
                mechanism,
                username,
                client_host,
            )
            store.record_auth(
                "login.failure",
                actor=username,
                mechanism=mechanism,
                detail=f"from {client_host}",
            )
            return JSONResponse(
                {"detail": "invalid credentials"},
                status_code=HTTPStatus.UNAUTHORIZED,
            )
        throttle.succeeded(key)
        if mechanism == "breakglass":
            logger.warning(
                "break-glass login for user '%s' from %s", user.username, client_host
            )
        request.session.clear()
        request.session["mechanism"] = "local"
        request.session["account"] = _local_stamp(user)
        request.session["user"] = user.username
        request.session["role"] = user.role
        request.session["last_seen"] = int(time.time())  # start the idle clock
        store.record_auth(
            "login.success",
            actor=user.username,
            role=user.role,
            mechanism=mechanism,
            detail=f"from {client_host}",
        )
        return JSONResponse({"user": user.username, "role": user.role})

    async def auth_login(request: Request) -> Response:
        if mode == AuthMode.NONE:
            return JSONResponse(
                {"detail": "auth disabled"}, status_code=HTTPStatus.BAD_REQUEST
            )
        if mode == AuthMode.LOCAL or request.method == "POST":
            return await password_login(request)
        redirect_uri = gateway.auth.oauth.redirect_base.rstrip("/") + "/auth/callback"
        try:
            await _claims_options()  # check the IdP before sending the browser there
            return await oauth_client.authorize_redirect(request, redirect_uri)
        except idp_error as exc:
            logger.warning("OIDC login failed, IdP unreachable: %s", exc)
            return HTMLResponse(
                _IDP_DOWN_PAGE, status_code=HTTPStatus.SERVICE_UNAVAILABLE
            )
        except ValueError as exc:
            logger.error("OIDC login refused, IdP metadata rejected: %s", exc)
            return JSONResponse(
                {"detail": "identity provider misconfigured"},
                status_code=HTTPStatus.BAD_GATEWAY,
            )

    async def auth_callback(request: Request) -> Response:
        if mode != AuthMode.OAUTH:
            return JSONResponse(
                {"detail": "auth disabled"}, status_code=HTTPStatus.BAD_REQUEST
            )

        def denied(actor: str, reason: str, detail: str) -> Response:
            logger.warning("denied OIDC login for '%s': %s", actor, reason)
            store.record_auth(
                "login.failure", actor=actor, mechanism="oidc", detail=reason
            )
            return JSONResponse({"detail": detail}, status_code=HTTPStatus.UNAUTHORIZED)

        try:
            token = await oauth_client.authorize_access_token(
                request, claims_options=await _claims_options()
            )
        except idp_error as exc:
            logger.warning("OIDC callback failed, IdP unreachable: %s", exc)
            return HTMLResponse(
                _IDP_DOWN_PAGE, status_code=HTTPStatus.SERVICE_UNAVAILABLE
            )
        except Exception as exc:  # bad state, IdP error, invalid ID token
            return denied("?", f"invalid OIDC response: {exc}", "sign-in failed")
        # authlib validates an ID token into `userinfo`; without an `id_token` a
        # `userinfo` would be the provider's unvalidated response.
        claims = token.get("userinfo") if token.get("id_token") else None
        if not claims or not claims.get("sub"):
            return denied("?", "no validated ID token", "sign-in failed")
        role = _oidc_role(claims)
        if role is None:
            actor = str(claims.get("email") or claims["sub"])
            return denied(actor, "no group mapped to a role", "no role for your groups")
        user = str(claims.get("email") or claims["sub"])
        # The session lives no longer than the access token unless refreshed.
        expires_at = token.get("expires_at")
        if not expires_at:
            return denied(user, "IdP returned no token expiry", "sign-in failed")
        request.session.clear()
        request.session["mechanism"] = "oidc"
        request.session["user"] = user
        request.session["sub"] = claims["sub"]  # refreshes must keep it
        request.session["role"] = role
        client_host = request.client.host if request.client else "?"
        store.record_auth(
            "login.success",
            actor=user,
            role=role,
            mechanism="oidc",
            detail=f"from {client_host}",
        )
        # Bound the session by the access token's lifetime (absolute epoch, if the
        # IdP provided one); _authed expires the session when it passes, unless a
        # refresh token lets the gateway renew it first.
        request.session["token_expires_at"] = token.get("expires_at")
        # The refresh token is server-side only: mint an opaque sid for the cookie
        # and stash the token under it, so it is never exposed to the browser.
        refresh = token.get("refresh_token")
        if refresh:
            sid = secrets.token_urlsafe(32)
            request.session["sid"] = sid
            store.put_refresh_token(sid, refresh)
            store.prune_before((datetime.now(UTC) - _TOKEN_RETENTION).isoformat())
        else:
            logger.warning(
                "OIDC login for '%s' returned no refresh_token; the session will "
                "end at access-token expiry. Add 'offline_access' to "
                "auth.oauth.scopes and allow offline access at the provider.",
                user,
            )
        request.session["last_seen"] = int(time.time())  # start the idle clock too
        return RedirectResponse("/", status_code=HTTPStatus.FOUND)

    async def auth_logout(request: Request) -> Response:
        # State-changing, so it carries the same CSRF gate as the server-management
        # routes: without it any site could force a visitor's session closed.
        if not same_origin(request):
            return cross_origin_refused()
        sid = request.session.get("sid")
        if sid:
            store.delete_session(sid)  # invalidate the refresh token server-side
        user = request.session.get("user")
        if user:
            store.record_auth(
                "logout",
                actor=user,
                role=request.session.get("role"),
                mechanism=mode.value,
            )
        request.session.clear()
        return JSONResponse({"ok": True})

    async def auth_audit(request: Request) -> Response:
        """Gateway sign-in activity (login/logout), admin-only. Distinct from the
        per-backend audit log, since auth happens at the gateway."""
        if not await _authed_ok(request):
            return unauthorized()
        # Same gate as the server-management routes: the permission, resolved
        # through _session_role so mode=none's dev role counts — not a literal
        # role-name match, which a custom role could spoof.
        if not role_grants(_session_role(request), Permission.CONFIG_ADMIN):
            return admin_required()
        return JSONResponse(store.list_auth_audit(limit=200))

    @contextlib.asynccontextmanager
    async def lifespan(_: Starlette) -> AsyncIterator[None]:
        if ingest is not None:
            await ingest.start()
        yield
        if ingest is not None:
            await ingest.aclose()
        if metrics_relay is not None:
            await metrics_relay.aclose()
        for client in clients.values():
            await client.aclose()
        store.close()
        cache.close()

    methods = ["GET", "POST", "PUT", "DELETE", "PATCH"]
    routes = [
        # Unauthenticated liveness, ahead of the static mount that ends the list.
        Route("/health", health, methods=["GET"]),
        Route("/auth/me", auth_me, methods=["GET"]),
        Route("/auth/login", auth_login, methods=["GET", "POST"]),
        Route("/auth/callback", auth_callback, methods=["GET"]),
        Route("/auth/logout", auth_logout, methods=["POST"]),
        Route("/auth/audit", auth_audit, methods=["GET"]),
        Route("/ui/schema", schema, methods=["GET"]),
        # Cross-server views served from the local aggregation cache.
        *make_fleet_routes(
            cache=cache,
            gateway=gateway,
            authed_ok=_authed_ok,
            session_role=_session_role,
            ingest=ingest,
            broker=broker,
            clients=clients,
            mint_assertion=_mint_assertion,
            session_identity=_session_identity,
            relay=metrics_relay,
            shared=shared_results,
            same_origin=same_origin,
            store=store,
        ),
        *make_server_routes(
            gateway=gateway,
            authed_ok=_authed_ok,
            session_role=_session_role,
            same_origin=same_origin,
            config_path=config_path,
            store=store,
            live_ids=frozenset(clients),
            fleet_cache=cache,
        ),
        Route("/s/{server}/health", proxy, methods=["GET"]),
        Route("/s/{server}/docs", api_docs, methods=["GET"]),
        Route("/s/{server}/openapi.json", proxy_openapi, methods=["GET"]),
        Route("/s/{server}/api/{path:path}", proxy, methods=methods),
        Route("/", index, methods=["GET"]),
        Mount("/static/{stamp}", _KeptFiles(directory=STATIC_DIR)),
        Mount("/", StaticFiles(directory=STATIC_DIR, html=True), name="static"),
    ]
    # SessionMiddleware needs itsdangerous. A random secret means sessions drop
    # on restart — warn so operators set a stable one in prod.
    secret = gateway.session_secret
    if not secret:
        secret = secrets.token_hex(32)
        logger.warning(
            "gateway.session_secret unset — using a random secret; "
            "logins will not survive a restart"
        )
    # The gateway is HTTPS-only, so the session cookie is always Secure. Security
    # headers go outermost to cover every response (static, auth, proxied), with
    # cookie handling inside them.
    middleware = [
        Middleware(SecurityHeadersMiddleware, headers=_SECURITY_HEADERS),
        Middleware(
            SessionMiddleware,
            secret_key=secret,
            same_site="lax",
            https_only=True,
        ),
        Middleware(GZipMiddleware, **GZIP_OPTIONS),
    ]
    app = Starlette(routes=routes, middleware=middleware, lifespan=lifespan)
    app.state.clients = clients  # exposed for tests / introspection
    app.state.store = store
    app.state.cache = cache
    app.state.ingest = ingest
    app.state.broker = broker
    app.state.metrics_relay = metrics_relay
    return app
