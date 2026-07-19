"""mTLS identity + authorization for the (single) HTTPS listener.

The API is served only over **HTTPS with mandatory mTLS** (``serve.py``): uvicorn
is configured with ``ssl_cert_reqs=CERT_REQUIRED`` so the TLS handshake rejects
any client without a CA-signed certificate (the authentication boundary). This
module adds *identity* and *authorization*:

* ``resolve_identity`` — every route: authenticates the caller and resolves the
  permissions it holds (see :class:`CallerIdentity`). The admin ``api.admin_cn``
  cert is a superuser; the management UI's ``ui-user`` cert carries per-user roles
  via a signed assertion (else the ``ui_default_role``); an ``allowed_clients``
  cert gets its ``rbac.client_roles`` role (else ``default_client_role``); an
  in-process caller (Starlette ``TestClient``) is trusted.
* ``require_perm(permission)`` — a route dependency requiring one permission.
* ``verify_assertion`` — validates a gateway user assertion (Ed25519, pinned)
  against the public key of *this connection's* peer cert (channel binding).

uvicorn doesn't expose the peer cert in the ASGI scope by default. We capture it
(parsed dict + DER) in a tiny ``H11Protocol`` subclass at ``connection_made`` and
inject it into the per-request scope via a ``scope`` property setter — a minimal
seam that avoids reimplementing uvicorn's request-parsing loop. Requests with no
peer cert only occur in-process (Starlette ``TestClient``); they're trusted since
no network listener can produce them.
"""

from __future__ import annotations

import dataclasses
import logging
from typing import Any

from cryptography import x509
from cryptography.hazmat.primitives import serialization
from fastapi import Depends, HTTPException, Request
from joserfc import jwt
from joserfc.errors import JoseError
from joserfc.jwk import OKPKey
from uvicorn.protocols.http.h11_impl import H11Protocol

from .config import UI_USER_CN
from .rbac import ALL_PERMISSIONS, Permission, effective_roles

logger = logging.getLogger(__name__)

# ASGI scope `extensions` key under which ClientCertProtocol stashes the verified
# peer cert. Namespaced so it can't collide with a standard ASGI `tls` extension
# (were uvicorn to ship one) or other middleware. Its *presence* on a scope also
# marks a request that came through the mTLS listener — see `_came_through_listener`.
_TLS_CERT_EXT = "nc_backup.tls"
# Companion key holding the peer cert's DER bytes (binary_form). Needed to
# recover the peer's public key for user-assertion verification (the parsed dict
# under _TLS_CERT_EXT carries CN/SANs but not the key).
_TLS_DER_EXT = "nc_backup.tls_der"

# Request header carrying the management gateway's signed user assertion.
ASSERTION_HEADER = "x-ncb-user-assertion"
# Audience the assertion must name (defence-in-depth against cross-JWT confusion).
ASSERTION_AUD = "nc-backup-api"
# The one JOSE algorithm accepted, pinned on both mint and verify. "Ed25519" is
# the RFC 9864 name (the "EdDSA" alias is deprecated).
ASSERTION_ALG = "Ed25519"
# Clock-skew tolerance (seconds) when validating exp/iat.
_ASSERTION_LEEWAY = 30

_ASSERTION_CLAIMS = jwt.JWTClaimsRegistry(
    sub={"essential": True},
    role={"essential": True},
    aud={"essential": True, "value": ASSERTION_AUD},
    exp={"essential": True},
    leeway=_ASSERTION_LEEWAY,
)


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
        # DER form of the same cert, for recovering the peer public key when
        # verifying a user assertion (the parsed dict has no key material).
        self._peer_cert_der: bytes | None = (
            ssl_object.getpeercert(binary_form=True) or None
            if ssl_object is not None
            else None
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
            extensions[_TLS_DER_EXT] = getattr(self, "_peer_cert_der", None)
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


def peer_cert_der_from_scope(request: Request) -> bytes | None:
    """The verified peer cert's DER bytes for this request, or None."""
    return request.scope.get("extensions", {}).get(_TLS_DER_EXT)


def _came_through_listener(request: Request) -> bool:
    """True if this request passed through ClientCertProtocol (the mTLS listener).

    The adapter sets `_TLS_CERT_EXT` on *every* request it handles, so the key's
    presence marks a real network request over mandatory mTLS; its absence marks a
    genuine in-process caller (Starlette TestClient), which is trusted since no
    network listener can produce a certless request.
    """
    return _TLS_CERT_EXT in request.scope.get("extensions", {})


# ---- RBAC: user assertions + permission resolution --------------------------


def verify_assertion(token: str, peer_der: bytes | None) -> tuple[str, str]:
    """Verify a gateway user assertion against the connection's peer key.

    Returns ``(user, role)``. The signature is checked against the public key of
    the *TLS peer certificate this request arrived on* (channel binding): a
    stolen assertion is useless without the ui-user private key at the TLS layer.
    The algorithm is pinned to Ed25519 and the claims (sub/role/aud/exp) are
    validated. Any failure raises 403 — the reason is logged, never the token.
    """
    if not peer_der:
        # No channel key to bind to (can't happen on the real listener).
        raise HTTPException(status_code=403, detail="invalid user assertion")
    try:
        public_key = x509.load_der_x509_certificate(peer_der).public_key()
        pem = public_key.public_bytes(
            serialization.Encoding.PEM,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        decoded = jwt.decode(token, OKPKey.import_key(pem), algorithms=[ASSERTION_ALG])
        _ASSERTION_CLAIMS.validate(decoded.claims)
        return str(decoded.claims["sub"]), str(decoded.claims["role"])
    except (JoseError, ValueError, TypeError, KeyError) as exc:
        logger.warning("rejected user assertion: %s", type(exc).__name__)
        raise HTTPException(status_code=403, detail="invalid user assertion") from exc


@dataclasses.dataclass(frozen=True)
class CallerIdentity:
    """The authenticated caller and the permissions it holds.

    ``role``/``user`` are None for a superuser (in-process or the admin cert).
    ``subject`` is a human-readable audit label. ``mechanism`` records how the
    identity was established (for audit/diagnostics).
    """

    subject: str
    user: str | None
    role: str | None
    permissions: frozenset[Permission]
    mechanism: str

    def has(self, perm: Permission) -> bool:
        return perm in self.permissions

    def require(self, perm: Permission) -> None:
        if perm not in self.permissions:
            raise HTTPException(
                status_code=403, detail=f"permission '{perm.value}' required"
            )


_SUPERUSER = frozenset(ALL_PERMISSIONS)


def resolve_identity(request: Request) -> CallerIdentity:
    """Authenticate the caller and resolve its role → permissions.

    Order (fail closed):
      1. In-process (no mTLS listener) → superuser. No network caller can forge
         this (mTLS is mandatory).
      2. No cert identity → 403.
      3. Admin cert (`api.admin_cn`) → superuser; the assertion header is never
         read for it (break-glass).
      4. ui-user cert → the role named in a valid signed assertion, else
         `rbac.ui_default_role` when no assertion is presented.
      5. Authorized `allowed_clients` cert → `rbac.client_roles[cn]`, else
         `rbac.default_client_role`; any assertion header is ignored.
      6. Otherwise → 403.
    """
    if not _came_through_listener(request):
        return CallerIdentity(
            subject="in-process",
            user=None,
            role=None,
            permissions=_SUPERUSER,
            mechanism="in-process",
        )

    identities = cert_identities(peer_cert_from_scope(request))
    if not identities:
        logger.warning("rejected mTLS request presenting no client-cert identity")
        raise HTTPException(status_code=403, detail="client certificate required")

    api = request.app.state.config.config.api
    if api.admin_cn in identities:
        return CallerIdentity(
            subject=api.admin_cn,
            user=None,
            role=None,
            permissions=_SUPERUSER,
            mechanism="admin-cert",
        )

    roles = effective_roles(api.rbac.roles)

    if UI_USER_CN in identities:
        token = request.headers.get(ASSERTION_HEADER)
        if token:
            user, role = verify_assertion(token, peer_cert_der_from_scope(request))
            perms = roles.get(role)
            if perms is None:
                logger.warning("user assertion names unknown role %r", role)
                raise HTTPException(status_code=403, detail="unknown role")
            return CallerIdentity(
                subject=f"{user} (via {UI_USER_CN})",
                user=user,
                role=role,
                permissions=perms,
                mechanism="ui-assertion",
            )
        role = api.rbac.ui_default_role
        return CallerIdentity(
            subject=f"{UI_USER_CN} (no assertion)",
            user=None,
            role=role,
            permissions=roles.get(role, frozenset()),
            mechanism="ui-default",
        )

    authorized = next((i for i in identities if i in api.allowed_clients), None)
    if authorized is not None:
        role = next(
            (
                api.rbac.client_roles[i]
                for i in identities
                if i in api.rbac.client_roles
            ),
            api.rbac.default_client_role,
        )
        return CallerIdentity(
            subject=authorized,
            user=None,
            role=role,
            permissions=roles.get(role, frozenset()),
            mechanism="client-cert",
        )

    logger.warning(
        "rejected client cert %s: not a built-in identity nor in allowed_clients",
        identities,
    )
    raise HTTPException(
        status_code=403,
        detail=f"client certificate {identities} is not authorized",
    )


def require_perm(perm: Permission):
    """A dependency that resolves the caller and requires `perm`.

    Depends on `resolve_identity` (FastAPI caches it per request, so the caller is
    resolved once regardless of how many permission checks a route composes).
    Returns the `CallerIdentity` so a handler can read the actor for audit.
    """

    def dependency(
        identity: CallerIdentity = Depends(resolve_identity),
    ) -> CallerIdentity:
        identity.require(perm)
        return identity

    dependency.__name__ = f"require_{perm.name.lower()}"
    return dependency
