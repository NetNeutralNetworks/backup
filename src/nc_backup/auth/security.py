"""mTLS identity + authorization for the (single) HTTPS listener.

``serve.py`` sets ``ssl_cert_reqs=CERT_REQUIRED``, so the handshake rejects any
client without a CA-signed cert — that is the authentication boundary. This
module adds identity and authorization on top:

* ``resolve_identity`` — per route: authenticates the caller and resolves its
  permissions (see :class:`CallerIdentity`).
* ``require_perm(permission)`` — a route dependency requiring one permission.
* ``verify_assertion`` — validates a gateway user assertion (Ed25519, pinned)
  against the public key of *this connection's* peer cert (channel binding).

uvicorn doesn't expose the peer cert in the ASGI scope, so ``ClientCertProtocol``
lifts it there — see its docstring for the invariant that a certless request can
only be in-process.
"""

from __future__ import annotations

import dataclasses
import logging
import pathlib
import time
from http import HTTPStatus
from typing import Any

from cryptography import x509
from cryptography.hazmat.primitives import serialization
from fastapi import Depends, HTTPException, Request
from joserfc import jwt
from joserfc.errors import JoseError
from joserfc.jwk import OKPKey
from uvicorn.protocols.http.h11_impl import H11Protocol

from ..config import ADMIN_CN, GATEWAY_CN, METRICS_CN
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

# Request header carrying the gateway's signed user assertion.
ASSERTION_HEADER = "x-ncb-user-assertion"
# Audience the assertion must name (defence-in-depth against cross-JWT confusion).
ASSERTION_AUD = "nc-backup-api"
# The one JOSE algorithm accepted, pinned on both mint and verify. "Ed25519" is
# the RFC 9864 name (the "EdDSA" alias is deprecated).
ASSERTION_ALG = "Ed25519"
# Clock-skew tolerance (seconds) when validating exp/iat.
_ASSERTION_LEEWAY = 30
# How long a minted assertion lives (seconds).
ASSERTION_TTL = 120

_ASSERTION_CLAIMS = jwt.JWTClaimsRegistry(
    sub={"essential": True},
    role={"essential": True},
    aud={"essential": True, "value": ASSERTION_AUD},
    server={"essential": True},
    exp={"essential": True},
    leeway=_ASSERTION_LEEWAY,
)


class ClientCertProtocol(H11Protocol):
    """H11 protocol that lifts the verified peer certificate into the ASGI scope.

    The single confined adapter reaching for uvicorn/asyncio transport internals;
    everything downstream depends only on the ``_TLS_CERT_EXT`` scope-key contract.

    It relies on two uvicorn-internal contracts, both guarded by
    ``tests/test_mtls.py`` (which drives the whole chain over real TLS) and by the
    pinned uvicorn upper bound in pyproject — if an upgrade breaks either, they fail:
      1. ``connection_made(transport)`` runs once per connection and the verified
         peer cert is reachable via ``transport.get_extra_info("ssl_object")``.
      2. uvicorn assigns ``self.scope = {...}`` once per request on this instance —
         intercepted by the ``scope`` setter to inject the cert.

    Because the setter runs for *every* request on the connection, the key is always
    present on a real listener request. Its absence therefore means the request never
    went through this protocol (e.g. an in-process Starlette TestClient call): it is
    rejected unless `trust_in_process` is set.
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


# Requests that never went through the mTLS listener are rejected unless this is
# set. Only tests set it (tests/conftest.py), for in-process TestClient calls.
trust_in_process = False


def cert_identity(peer_cert: dict[str, Any] | None) -> str | None:
    """The identity a client cert presents: its one CN.

    `pki` issues client certs with a single CN and no SANs; anything else is
    ambiguous and yields None. ``getpeercert()`` shapes: subject is a tuple of
    RDN tuples ``((('commonName', 'x'),), ...)``.
    """
    if not peer_cert or peer_cert.get("subjectAltName"):
        return None
    cns = [
        value
        for rdn in peer_cert.get("subject", ())
        for attr, value in rdn
        if attr == "commonName"
    ]
    return cns[0] if len(cns) == 1 else None


def peer_cert_from_scope(request: Request) -> dict[str, Any] | None:
    """The verified peer cert, or None — both when the request never went through
    the mTLS listener and when it did but presented none. Use
    `_came_through_listener` to tell those apart."""
    return request.scope.get("extensions", {}).get(_TLS_CERT_EXT)


def peer_cert_der_from_scope(request: Request) -> bytes | None:
    """The verified peer cert's DER bytes for this request, or None."""
    return request.scope.get("extensions", {}).get(_TLS_DER_EXT)


def _came_through_listener(request: Request) -> bool:
    """True if this request passed through ClientCertProtocol (the mTLS listener),
    which sets `_TLS_CERT_EXT` on every request it handles."""
    return _TLS_CERT_EXT in request.scope.get("extensions", {})


# ---- RBAC: user assertions + permission resolution --------------------------


def server_cert_names(cert_path: pathlib.Path | str) -> frozenset[str]:
    """The names (CN + DNS/IP SANs, lowercased) this server's TLS cert carries.

    These are the hostnames a gateway can have TLS-verified this backend as, so
    they are the values its `server` assertion claim may name (audience binding).
    """
    cert = x509.load_pem_x509_certificate(pathlib.Path(cert_path).read_bytes())
    names = {
        str(attr.value).lower()
        for attr in cert.subject.get_attributes_for_oid(x509.NameOID.COMMON_NAME)
    }
    try:
        san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName)
    except x509.ExtensionNotFound:
        return frozenset(names)
    names.update(n.lower() for n in san.value.get_values_for_type(x509.DNSName))
    names.update(
        str(ip).lower() for ip in san.value.get_values_for_type(x509.IPAddress)
    )
    return frozenset(names)


def mint_assertion(key: OKPKey, *, user: str, role: str, server: str) -> str:
    """Sign a user assertion for one backend, as `verify_assertion` expects it.

    `key` is the gateway's mTLS client key for that backend (channel binding:
    the backend verifies the signature against the public key of the client
    cert the request arrived on). `server` must be a TLS cert name of the
    target backend — any other backend rejects the token. Lives next to
    `verify_assertion` so the mint/verify invariants stay in one place.
    """
    now = int(time.time())
    return jwt.encode(
        {"alg": ASSERTION_ALG, "typ": "JWT"},
        {
            "sub": user,
            "role": role,
            "aud": ASSERTION_AUD,
            "server": server,
            "iat": now,
            "exp": now + ASSERTION_TTL,
        },
        key,
        algorithms=[ASSERTION_ALG],
    )


def verify_assertion(
    token: str, peer_der: bytes | None, allowed_servers: frozenset[str]
) -> tuple[str, str]:
    """Verify a gateway user assertion against the connection's peer key.

    Returns ``(user, role)``. Checked against the public key of the TLS peer cert
    this request arrived on (channel binding), so a stolen assertion is useless
    without the gateway private key. The algorithm is pinned to Ed25519, the claims
    validated, and `server` must name one of this backend's own TLS cert names — an
    assertion minted for another backend is rejected. Any failure raises 403; the
    reason is logged, never the token.
    """
    if not peer_der:
        # No channel key to bind to (can't happen on the real listener).
        raise HTTPException(
            status_code=HTTPStatus.FORBIDDEN, detail="invalid user assertion"
        )
    try:
        public_key = x509.load_der_x509_certificate(peer_der).public_key()
        pem = public_key.public_bytes(
            serialization.Encoding.PEM,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        decoded = jwt.decode(token, OKPKey.import_key(pem), algorithms=[ASSERTION_ALG])
        _ASSERTION_CLAIMS.validate(decoded.claims)
        server = str(decoded.claims["server"]).lower()
        if server not in allowed_servers:
            logger.warning("rejected user assertion for other server %r", server)
            raise HTTPException(
                status_code=HTTPStatus.FORBIDDEN, detail="invalid user assertion"
            )
        return str(decoded.claims["sub"]), str(decoded.claims["role"])
    except (JoseError, ValueError, TypeError, KeyError) as exc:
        logger.warning("rejected user assertion: %s", type(exc).__name__)
        raise HTTPException(
            status_code=HTTPStatus.FORBIDDEN, detail="invalid user assertion"
        ) from exc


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
                status_code=HTTPStatus.FORBIDDEN,
                detail=f"permission '{perm.value}' required",
            )


_SUPERUSER = frozenset(ALL_PERMISSIONS)


def resolve_identity(request: Request) -> CallerIdentity:
    """Authenticate the caller and resolve its role → permissions.

    Order (fail closed):
      1. In-process (no mTLS listener) → 403, or superuser when a test set
         `trust_in_process`.
      2. No unambiguous cert identity (exactly one CN, no SANs) → 403.
      3. `admin` cert → superuser; the assertion header is never read for it
         (break-glass).
      4. `gateway` cert → the role named in a valid signed assertion; **rejected (403)
         when no assertion is presented**.
      5. `metrics` cert → the `metrics` role (the /metrics/* router only); no
         assertion header is read.
      6. Otherwise → 403.
    """
    if not _came_through_listener(request):
        if not trust_in_process:
            logger.error("rejected a request that bypassed the mTLS listener")
            raise HTTPException(
                status_code=HTTPStatus.FORBIDDEN, detail="client certificate required"
            )
        return CallerIdentity(
            subject="in-process",
            user=None,
            role=None,
            permissions=_SUPERUSER,
            mechanism="in-process",
        )

    identity = cert_identity(peer_cert_from_scope(request))
    if identity is None:
        logger.warning("rejected mTLS request presenting no unambiguous identity")
        raise HTTPException(
            status_code=HTTPStatus.FORBIDDEN, detail="client certificate required"
        )

    if identity == ADMIN_CN:
        return CallerIdentity(
            subject=ADMIN_CN,
            user=None,
            role=None,
            permissions=_SUPERUSER,
            mechanism="admin-cert",
        )

    roles = effective_roles(request.app.state.config.config.api.rbac.roles)

    if identity == GATEWAY_CN:
        token = request.headers.get(ASSERTION_HEADER)
        if not token:
            logger.warning("rejected gateway cert presenting no user assertion")
            raise HTTPException(
                status_code=HTTPStatus.FORBIDDEN, detail="user assertion required"
            )
        # This backend's own TLS cert names (set at serve start); empty set →
        # every assertion's `server` claim mismatches → fail closed.
        allowed = getattr(request.app.state, "assertion_servers", frozenset())
        user, role = verify_assertion(token, peer_cert_der_from_scope(request), allowed)
        perms = roles.get(role)
        if perms is None:
            logger.warning("user assertion names unknown role %r", role)
            raise HTTPException(status_code=HTTPStatus.FORBIDDEN, detail="unknown role")
        return CallerIdentity(
            subject=f"{user} (via {GATEWAY_CN})",
            user=user,
            role=role,
            permissions=perms,
            mechanism="gateway-assertion",
        )

    if identity == METRICS_CN:
        return CallerIdentity(
            subject=METRICS_CN,
            user=None,
            role="metrics",
            permissions=roles.get("metrics", frozenset()),
            mechanism="metrics-cert",
        )

    logger.warning("rejected client cert %r: not a built-in identity", identity)
    raise HTTPException(
        status_code=HTTPStatus.FORBIDDEN,
        detail=f"client certificate {identity!r} is not authorized",
    )


def require_perm(perm: Permission):
    """A dependency resolving the caller and requiring `perm`, returning the
    `CallerIdentity` so a handler can read the actor for audit. FastAPI caches
    `resolve_identity` per request, so the caller is resolved once."""

    def dependency(
        identity: CallerIdentity = Depends(resolve_identity),
    ) -> CallerIdentity:
        identity.require(perm)
        return identity

    dependency.__name__ = f"require_{perm.name.lower()}"
    dependency.permission = perm  # read back for the OpenAPI schema
    return dependency
