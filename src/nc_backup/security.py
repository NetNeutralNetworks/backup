"""mTLS identity + authorization for the (single) HTTPS listener.

The API is served only over **HTTPS with mandatory mTLS** (``serve.py``): uvicorn
is configured with ``ssl_cert_reqs=CERT_REQUIRED`` so the TLS handshake rejects
any client without a CA-signed certificate (the authentication boundary). This
module adds *identity* and *authorization*:

* ``require_client`` — every route: the caller's cert identity must be the admin
  (``api.admin_cn``), or in ``api.allowed_clients`` (empty = any CA-signed cert).
* ``require_admin_local`` — the cert-issuance route only: the caller must be the
  admin **and** connecting from a loopback address.

uvicorn doesn't expose the peer cert in the ASGI scope by default. We capture it
in a tiny ``H11Protocol`` subclass at ``connection_made`` and inject it into the
per-request scope via a ``scope`` property setter — a minimal seam that avoids
reimplementing uvicorn's request-parsing loop. Requests with no peer cert only
occur in-process (Starlette ``TestClient``); they're treated as trusted since no
network listener can produce them.
"""

from __future__ import annotations

import ipaddress
import logging
from typing import Any

from fastapi import HTTPException, Request
from uvicorn.protocols.http.h11_impl import H11Protocol

logger = logging.getLogger(__name__)

# ASGI scope `extensions` key under which ClientCertProtocol stashes the verified
# peer cert. Namespaced so it can't collide with a standard ASGI `tls` extension
# (were uvicorn to ship one) or other middleware. Its *presence* on a scope also
# marks a request that came through the mTLS listener — see `_came_through_listener`.
_TLS_CERT_EXT = "nc_backup.tls"


class ClientCertProtocol(H11Protocol):
    """H11 protocol that lifts the verified peer certificate into the ASGI scope.

    This is the single, confined transport-specific adapter — the only place that
    reaches for uvicorn/asyncio transport internals. Everything downstream depends
    solely on the ``_TLS_CERT_EXT`` scope-key contract (via ``peer_cert_from_scope``),
    never on uvicorn internals.

    It relies on two uvicorn-internal contracts, both guarded by
    ``tests/test_mtls.py`` (which drives the whole chain over real TLS) and by the
    pinned uvicorn upper bound in pyproject — if an upgrade breaks either, they fail:
      1. ``connection_made(transport)`` runs once per connection and the verified
         peer cert is reachable via ``transport.get_extra_info("ssl_object")``.
      2. uvicorn assigns ``self.scope = {...}`` once per request on this instance —
         intercepted by the ``scope`` setter to inject the cert.

    The setter runs for *every* request on the connection, so the key is always
    present on a real listener request (a cert dict, or ``None`` if — impossibly
    under CERT_REQUIRED — none was presented); its absence means the request never
    went through this protocol (an in-process Starlette TestClient call).
    """

    def connection_made(self, transport: Any) -> None:  # type: ignore[override]
        super().connection_made(transport)
        ssl_object = transport.get_extra_info("ssl_object")
        # getpeercert() returns {} for an unverified peer and a populated dict
        # once verified; None when there's no TLS at all. Normalize to None.
        self._peer_cert: dict[str, Any] | None = (
            ssl_object.getpeercert() or None if ssl_object is not None else None
        )

    @property
    def scope(self) -> dict[str, Any]:
        return self._scope

    @scope.setter
    def scope(self, value: dict[str, Any]) -> None:
        # uvicorn assigns `self.scope = {...}` once per request; splice the
        # captured cert into an ASGI `extensions` entry so a dependency can read it.
        if isinstance(value, dict):
            extensions = value.setdefault("extensions", {})
            extensions[_TLS_CERT_EXT] = getattr(self, "_peer_cert", None)
        self._scope = value


def cert_identities(peer_cert: dict[str, Any] | None) -> list[str]:
    """Identities a client cert presents: its CN plus every DNS/URI/IP SAN.

    ``getpeercert()`` shapes:
      subject: ((('commonName', 'x'),), ...)   # tuple of RDN tuples
      subjectAltName: (('DNS', 'x'), ('IP Address', 'y'), ...)
    """
    if not peer_cert:
        return []
    identities: list[str] = []
    for rdn in peer_cert.get("subject", ()):
        for attr, value in rdn:
            if attr == "commonName":
                identities.append(value)
    for san_type, value in peer_cert.get("subjectAltName", ()):
        if san_type in ("DNS", "URI", "IP Address"):
            identities.append(value)
    return identities


def peer_cert_from_scope(request: Request) -> dict[str, Any] | None:
    """The verified peer cert for this request, or None if none was presented.

    None both when the request never went through the mTLS listener (in-process)
    and when it did but presented no cert — use `_came_through_listener` to tell
    those apart before trusting a certless request.
    """
    return request.scope.get("extensions", {}).get(_TLS_CERT_EXT)


def _came_through_listener(request: Request) -> bool:
    """True if this request passed through ClientCertProtocol (the mTLS listener).

    The adapter sets `_TLS_CERT_EXT` on *every* request it handles, so the key's
    presence marks a real network request over mandatory mTLS; its absence marks a
    genuine in-process caller (Starlette TestClient), which is trusted since no
    network listener can produce a certless request.
    """
    return _TLS_CERT_EXT in request.scope.get("extensions", {})


def peer_is_loopback(request: Request) -> bool:
    """True when the request came from a loopback address (127.0.0.0/8, ::1)."""
    client = request.scope.get("client")
    if not client:
        return False
    try:
        return ipaddress.ip_address(client[0]).is_loopback
    except ValueError:
        return False


def require_client(request: Request) -> str | None:
    """Authorize the caller; return its identity label (None = in-process test).

    - Request never went through the mTLS listener (extension key absent) → an
      in-process caller (Starlette TestClient). Trusted: no network listener can
      produce such a request (mTLS is mandatory).
    - Otherwise it came through the listener. Under CERT_REQUIRED it carries a
      CA-verified cert; allowed if it's the admin, or its CN/SAN is in
      `allowed_clients` (empty allowlist = any CA-signed cert). A listener request
      with no usable identity is rejected (can't happen under CERT_REQUIRED —
      defensive, so it fails safe if a plaintext transport is ever added).
    """
    if not _came_through_listener(request):
        return None  # in-process — trusted

    identities = cert_identities(peer_cert_from_scope(request))
    if not identities:
        logger.warning("rejected mTLS request presenting no client-cert identity")
        raise HTTPException(status_code=403, detail="client certificate required")
    api = request.app.state.config.api
    if api.admin_cn in identities:
        return api.admin_cn
    if not api.allowed_clients:
        # CA trust is the boundary; no allowlist configured → any CA-signed cert.
        return identities[0]
    for identity in identities:
        if identity in api.allowed_clients:
            return identity
    logger.warning(
        "rejected client cert %s: none of its identities are in allowed_clients",
        identities,
    )
    raise HTTPException(
        status_code=403,
        detail=f"client certificate {identities} is not authorized",
    )


def is_admin(request: Request) -> bool:
    """Whether the caller is the admin — a non-raising counterpart to `require_admin`.

    A genuine in-process caller (request never went through the mTLS listener —
    Starlette TestClient) is trusted as admin. A network caller counts as admin
    only if it presents the admin certificate (`api.admin_cn`); merely being in
    `allowed_clients` grants access but confers no admin rights.
    """
    if not _came_through_listener(request):
        return True  # in-process — trusted
    admin_cn = request.app.state.config.api.admin_cn
    return admin_cn in cert_identities(peer_cert_from_scope(request))


def require_admin(request: Request) -> str | None:
    """Authorize an admin-only action (host-key trust decisions).

    Like `require_client`, a genuine in-process caller (request never went through
    the mTLS listener — Starlette TestClient) is trusted. Any network caller must
    present the admin certificate; unlike `require_admin_local` there is no loopback
    requirement, so a remote admin (or the management UI's admin bundle) can
    confirm keys.
    """
    if not _came_through_listener(request):
        return None  # in-process — trusted
    admin_cn = request.app.state.config.api.admin_cn
    identities = cert_identities(peer_cert_from_scope(request))
    if admin_cn not in identities:
        logger.warning(
            "refused admin action: caller %s from %s is not the admin",
            identities or "(no CN/SAN)", request.scope.get("client"),
        )
        raise HTTPException(
            status_code=403,
            detail="only the admin certificate may perform this action",
        )
    return admin_cn


def require_admin_local(request: Request) -> str:
    """Authorize an admin-only, localhost-only action (client-cert issuance).

    Requires BOTH: the peer cert is the admin identity (`api.admin_cn`), and the
    connection is from a loopback address. Any other cert — or the admin cert
    used from a non-loopback address — is rejected with 403.
    """
    admin_cn = request.app.state.config.api.admin_cn
    identities = cert_identities(peer_cert_from_scope(request))
    client = request.scope.get("client")
    if admin_cn not in identities:
        logger.warning(
            "refused certificate issuance: caller %s from %s is not the admin",
            identities or "(no CN/SAN)", client,
        )
        raise HTTPException(
            status_code=403,
            detail="only the admin certificate may issue client certificates",
        )
    if not peer_is_loopback(request):
        logger.warning(
            "refused certificate issuance: admin cert used from non-loopback %s",
            client,
        )
        raise HTTPException(
            status_code=403,
            detail="certificate issuance is only permitted from localhost",
        )
    return admin_cn
