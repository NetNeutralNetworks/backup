"""Gateway enrollment strings: one token that carries a backup host's identity.

`nbctl pki export-gateway` packs a host's URL, its CA cert and the gateway client
bundle into a single line; `nbctl gateway servers add` unpacks it on the gateway, writes the
bundle and appends the `servers[]` entry. This module is the codec plus its
validation — neither command trusts the token before `validate()` has passed.

The token carries a **private key**: treat it as a credential.

Wire format: ``ncbhost1.<base64url(zlib(json))>``, unpadded, one line.
"""

from __future__ import annotations

import base64
import binascii
import datetime
import hashlib
import json
import pathlib
import re
import shutil
import zlib
from urllib.parse import urlsplit

from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from pydantic import BaseModel, ConfigDict, ValidationError

from ..config import (
    DEFAULT_GATEWAY_MTLS_DIR,
    GATEWAY_CN,
    BackendServer,
    GatewayConfig,
    load_gateway_config,
    save_service_section,
)
from .pki import write_private

PREFIX = "ncbhost1."
VERSION = 1
# Bound the inflate so a small token can't expand into a memory exhaustion.
_MAX_JSON_BYTES = 128 * 1024
# `id` is both a `/s/{id}/...` path segment and a directory name. Dots are allowed
# so a plain hostname is a usable id; `..` and a leading dot are not.
_ID_RE = re.compile(r"^[a-z0-9][a-z0-9.-]{0,62}$")


class EnrollmentError(Exception):
    """The token is malformed, inconsistent, or not the material we expect."""


class EnrollmentPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    v: int
    id: str
    label: str
    url: str
    # The names the host's own server cert carries, so the gateway can check the
    # URL offline: a URL the backend won't recognise in its assertion `server`
    # claim would otherwise 403 every proxied request with no clue why.
    server_names: list[str]
    cacert: str
    cert: str
    key: str


def encode(payload: EnrollmentPayload) -> str:
    body = json.dumps(payload.model_dump(), sort_keys=True, separators=(",", ":"))
    packed = zlib.compress(body.encode(), 9)
    return PREFIX + base64.urlsafe_b64encode(packed).decode().rstrip("=")


def decode(text: str) -> EnrollmentPayload:
    """Parse a token into a payload. Raises EnrollmentError on anything malformed.

    Whitespace anywhere is ignored, so a copy-paste that wrapped across lines and a
    file with a trailing newline both work (the base64url alphabet has none).
    """
    token = "".join(text.split())
    if not token.startswith(PREFIX):
        raise EnrollmentError(
            f"not an enrollment string (expected a {PREFIX!r} prefix)"
        )
    blob = token[len(PREFIX) :]
    try:
        # validate=True: without it, base64 silently drops any character outside
        # the alphabet, so a mangled token would decode to something plausible.
        raw = base64.b64decode(
            blob + "=" * (-len(blob) % 4), altchars=b"-_", validate=True
        )
    except (binascii.Error, ValueError) as exc:
        raise EnrollmentError(f"enrollment string is not valid base64: {exc}") from exc

    try:
        inflater = zlib.decompressobj()
        body = inflater.decompress(raw, _MAX_JSON_BYTES)
        if inflater.unconsumed_tail:
            raise EnrollmentError("enrollment string is implausibly large")
        if not inflater.eof:
            # A truncated copy-paste inflates to a valid prefix; only the stream's
            # own end marker proves we have the whole thing.
            raise EnrollmentError("enrollment string is truncated or corrupt")
    except zlib.error as exc:
        raise EnrollmentError(f"enrollment string is corrupt: {exc}") from exc

    try:
        data = json.loads(body)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise EnrollmentError(f"enrollment string is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise EnrollmentError("enrollment string is not an object")
    # Check the version before the shape, so a future format gets the useful error.
    if data.get("v") != VERSION:
        raise EnrollmentError(
            f"unsupported enrollment format v{data.get('v')!r} (expected v{VERSION})"
        )
    try:
        return EnrollmentPayload.model_validate(data)
    except ValidationError as exc:
        raise EnrollmentError(f"enrollment string has the wrong shape: {exc}") from exc


def validate(payload: EnrollmentPayload) -> None:
    """Fail closed on anything that isn't a coherent, in-date gateway bundle.

    Checks the id is path/filename-safe, the URL is https and covered by the host's
    server cert, and that the three PEMs are mutually consistent: a CA cert, a
    `nc-backup-gateway` client cert it actually signed, and that cert's own key.
    """
    if not _ID_RE.match(payload.id) or ".." in payload.id:
        raise EnrollmentError(
            f"invalid server id {payload.id!r}: lowercase letters, digits, dots and "
            "dashes only, starting with a letter or digit, no '..'"
        )
    if not payload.label.strip():
        raise EnrollmentError("label must not be empty")

    parts = urlsplit(payload.url)
    if parts.scheme != "https":
        raise EnrollmentError(f"url must be https, got {payload.url!r}")
    if not parts.hostname:
        raise EnrollmentError(f"url has no host: {payload.url!r}")
    names = {n.lower() for n in payload.server_names}
    if parts.hostname.lower() not in names:
        raise EnrollmentError(
            f"url host {parts.hostname!r} is not one of the backup server's "
            f"certificate names ({', '.join(sorted(names)) or 'none'}) — the backend "
            "would reject every request"
        )

    ca = _load_cert(payload.cacert, "cacert")
    cert = _load_cert(payload.cert, "cert")
    try:
        basic = ca.extensions.get_extension_for_class(x509.BasicConstraints).value
        is_ca = basic.ca
    except x509.ExtensionNotFound:
        is_ca = False
    if not is_ca:
        raise EnrollmentError("cacert is not a CA certificate")

    cns = [
        str(a.value)
        for a in cert.subject.get_attributes_for_oid(x509.NameOID.COMMON_NAME)
    ]
    if cns != [GATEWAY_CN]:
        raise EnrollmentError(
            f"client cert CN is {cns or ['(none)']}, expected [{GATEWAY_CN!r}] — the "
            "backend authorizes no other identity"
        )

    try:
        # Every host's CA shares the default subject name, so a cert from another
        # host fails on the signature (InvalidSignature), not the issuer name.
        cert.verify_directly_issued_by(ca)
    except (ValueError, TypeError, InvalidSignature) as exc:
        raise EnrollmentError(
            f"client cert was not issued by the bundled CA{f': {exc}' if exc else ''}"
        ) from exc

    now = datetime.datetime.now(datetime.UTC)
    if cert.not_valid_after_utc < now:
        raise EnrollmentError(
            f"client cert expired on {cert.not_valid_after_utc:%Y-%m-%d}"
        )
    if ca.not_valid_after_utc < now:
        raise EnrollmentError(f"CA cert expired on {ca.not_valid_after_utc:%Y-%m-%d}")

    try:
        key = serialization.load_pem_private_key(payload.key.encode(), password=None)
    except (ValueError, TypeError) as exc:
        raise EnrollmentError(f"could not load the client private key: {exc}") from exc
    if _spki(key.public_key()) != _spki(cert.public_key()):
        raise EnrollmentError("the client private key does not match the client cert")


def ca_fingerprint(cacert_pem: str) -> str:
    """SHA-256 of a CA cert's DER — the identity of the host that issued a bundle.

    Each backup host runs its own CA, so two entries sharing a fingerprint are two
    routes to the same host.
    """
    der = _load_cert(cacert_pem, "cacert").public_bytes(serialization.Encoding.DER)
    return hashlib.sha256(der).hexdigest()


def ca_fingerprint_file(path: pathlib.Path | str) -> str | None:
    """`ca_fingerprint` of a CA cert on disk; None if it is missing or unreadable."""
    try:
        return ca_fingerprint(pathlib.Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, EnrollmentError):
        return None


def normalized_url(url: str) -> str:
    """scheme://host:port, lowercased with the default port made explicit.

    Two entries that normalize the same are the same backend however they were
    typed (case, trailing slash, an explicit :443).
    """
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    port = parts.port or (443 if parts.scheme == "https" else 80)
    return f"{parts.scheme.lower()}://{host}:{port}"


def build(
    pki_dir: pathlib.Path | str,
    server_cert: pathlib.Path | str,
    *,
    port: int,
    configured_names: list[str] | None = None,
    url: str | None = None,
    server_id: str | None = None,
    label: str | None = None,
) -> EnrollmentPayload:
    """Package this host's gateway bundle for export. Raises EnrollmentError.

    The URL defaults to the first configured `tls.server_names` entry — the
    operator's declared advertised name, already a SAN in the server cert — falling
    back to the cert's CN. A loopback default is refused: it would be useless to a
    remote gateway.
    """
    pki_dir = pathlib.Path(pki_dir)
    material = {
        "cacert": pki_dir / "cacert.pem",
        "cert": pki_dir / "gateway.pem",
        "key": pki_dir / "gateway.key",
    }
    missing = [str(p) for p in material.values() if not p.is_file()]
    if missing:
        raise EnrollmentError(
            f"missing PKI material ({', '.join(missing)}) — run 'nbctl pki init' first"
        )

    names = server_cert_names(server_cert)
    if url is None:
        url = f"https://{_default_host(server_cert, configured_names or [])}:{port}"

    host = (urlsplit(url).hostname or "").lower()
    payload = EnrollmentPayload(
        v=VERSION,
        id=(server_id or host).lower(),
        label=label or host,
        url=url,
        server_names=sorted(names),
        cacert=material["cacert"].read_text(encoding="utf-8"),
        cert=material["cert"].read_text(encoding="utf-8"),
        key=material["key"].read_text(encoding="utf-8"),
    )
    validate(payload)
    return payload


def _default_host(server_cert: pathlib.Path | str, configured_names: list[str]) -> str:
    """The name a gateway should reach this host by.

    First `tls.server_names` entry, then the server cert's CN (which `pki init` sets
    to the hostname). Loopback names are skipped — no remote gateway can use them.
    """
    loopback = {"localhost", "127.0.0.1", "::1"}
    cert = _load_cert(
        pathlib.Path(server_cert).read_text(encoding="utf-8"), "server certificate"
    )
    cns = [
        str(a.value).lower()
        for a in cert.subject.get_attributes_for_oid(x509.NameOID.COMMON_NAME)
    ]
    for candidate in [*(n.lower() for n in configured_names), *cns]:
        if candidate and candidate not in loopback:
            return candidate
    raise EnrollmentError(
        "this server is only known by loopback names, which no remote gateway can "
        "reach — pass --url, or set tls.server_names and re-issue the server "
        "certificate"
    )


def server_cert_names(cert_path: pathlib.Path | str) -> frozenset[str]:
    """CN + DNS/IP SANs of a server cert, lowercased.

    The names a gateway may have TLS-verified this host as, and so the only values
    its assertion `server` claim may carry. Mirrors `security.server_cert_names`,
    reimplemented here to keep the CLI clear of the fastapi/uvicorn/joserfc stack
    that module pulls in.
    """
    cert = _load_cert(
        pathlib.Path(cert_path).read_text(encoding="utf-8"), "server certificate"
    )
    names = {
        str(a.value).lower()
        for a in cert.subject.get_attributes_for_oid(x509.NameOID.COMMON_NAME)
    }
    try:
        san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    except x509.ExtensionNotFound:
        return frozenset(names)
    names.update(n.lower() for n in san.get_values_for_type(x509.DNSName))
    names.update(str(ip).lower() for ip in san.get_values_for_type(x509.IPAddress))
    return frozenset(names)


def bundle_dir(mtls_dir: pathlib.Path | str, server_id: str) -> pathlib.Path:
    """Where an enrolled server's client bundle lives: one directory per id.

    A subdirectory rather than the flat layout `stage_gateway_bundle` writes, so a
    co-located install's shared bundle is never touched by an enrollment.
    """
    return pathlib.Path(mtls_dir) / server_id


def server_entry(
    payload: EnrollmentPayload,
    mtls_dir: pathlib.Path | str,
    *,
    default: bool = False,
) -> BackendServer:
    """The `servers[]` entry for `payload`, pointing at its bundle paths."""
    target = bundle_dir(mtls_dir, payload.id)
    return BackendServer(
        id=payload.id,
        label=payload.label,
        url=payload.url,
        cert=target / "client.pem",
        key=target / "client.key",
        cacert=target / "cacert.pem",
        default=default,
    )


def write_bundle(mtls_dir: pathlib.Path | str, payload: EnrollmentPayload) -> None:
    """Write the client bundle for `payload` into its own directory."""
    target = bundle_dir(mtls_dir, payload.id)
    target.mkdir(parents=True, exist_ok=True)
    target.chmod(0o700)  # holds a private key — not world-traversable
    write_private(target / "client.pem", payload.cert, 0o644)
    write_private(target / "client.key", payload.key, 0o600)
    write_private(target / "cacert.pem", payload.cacert, 0o644)


def _others(gateway: GatewayConfig, exclude_id: str | None) -> list[BackendServer]:
    """Every configured server but the one being edited."""
    return [s for s in gateway.servers if s.id != exclude_id]


def url_collision(
    gateway: GatewayConfig, url: str, *, exclude_id: str | None = None
) -> BackendServer | None:
    """The entry already pointing at `url`, comparing normalized forms."""
    target = normalized_url(url)
    for existing in _others(gateway, exclude_id):
        if normalized_url(str(existing.url)) == target:
            return existing
    return None


def check_duplicate(
    gateway: GatewayConfig,
    payload: EnrollmentPayload,
    *,
    force: bool = False,
    exclude_id: str | None = None,
) -> None:
    """Reject a backup host already configured, however it was named.

    Three distinct ways the same host shows up twice — an id collision only catches
    the last of them. A duplicate would double-count the host in every fleet rollup
    and appear twice in the picker. `exclude_id` skips the entry being updated, which
    is otherwise its own duplicate.
    """
    for existing in _others(gateway, exclude_id):
        if existing.id == payload.id:
            raise EnrollmentError(
                f"server id {payload.id!r} is already configured ({existing.url}); "
                "pass --id to name it differently, or 'nbctl gateway servers rm' first"
            )
    clash = url_collision(gateway, payload.url, exclude_id=exclude_id)
    if clash is not None:
        raise EnrollmentError(
            f"{clash.url} is already configured as {clash.id!r} — the same "
            "backup server, added twice"
        )
    if force:
        return
    fingerprint = ca_fingerprint(payload.cacert)
    for existing in _others(gateway, exclude_id):
        if ca_fingerprint_file(existing.cacert) == fingerprint:
            raise EnrollmentError(
                f"this backup server's CA is already trusted as {existing.id!r} "
                f"({existing.url}) — the same host reached by another name. Pass "
                "--force if these really are two different servers sharing a CA"
            )


def install(
    payload: EnrollmentPayload,
    config_path: pathlib.Path | str,
    *,
    mtls_dir: pathlib.Path | str = DEFAULT_GATEWAY_MTLS_DIR,
    make_default: bool = False,
    force: bool = False,
) -> BackendServer:
    """Validate, write the bundle, and add the server to the gateway config."""
    validate(payload)
    config_path = pathlib.Path(config_path)
    service = load_gateway_config(config_path)
    check_duplicate(service.gateway, payload, force=force)

    entry = server_entry(payload, mtls_dir, default=make_default)
    if make_default:
        for existing in service.gateway.servers:
            existing.default = False
    service.gateway.servers.append(entry)
    # Re-validate the whole section before touching disk: a config we'd refuse to
    # load must never be written.
    gateway = GatewayConfig.model_validate(service.gateway.model_dump(mode="json"))

    write_bundle(mtls_dir, payload)
    save_service_section(config_path, "gateway", gateway.model_dump(mode="json"))
    return entry


def update(
    server_id: str,
    config_path: pathlib.Path | str,
    *,
    mtls_dir: pathlib.Path | str = DEFAULT_GATEWAY_MTLS_DIR,
    label: str | None = None,
    url: str | None = None,
    default: bool | None = None,
    payload: EnrollmentPayload | None = None,
    force: bool = False,
) -> BackendServer:
    """Edit a configured server in place. Only the given fields change.

    `payload` replaces the credentials from a fresh enrollment string, which is
    validated in full and rewrites the bundle. A `url` given without one can only be
    checked for being https — the gateway holds the backend's CA, not the names its
    server cert carries — so a host that cert doesn't cover will 403 at first request.
    """
    config_path = pathlib.Path(config_path)
    service = load_gateway_config(config_path)
    entry = next((s for s in service.gateway.servers if s.id == server_id), None)
    if entry is None:
        raise EnrollmentError(f"no server {server_id!r} in {config_path}")

    if payload is not None:
        # The token supplies credentials for *this* entry, so it keeps its id (and
        # with it its bundle directory). A url given alongside wins over the token's.
        payload.id = server_id
        if url is not None:
            payload.url = url
        if label is not None:
            payload.label = label
        validate(payload)
        check_duplicate(service.gateway, payload, force=force, exclude_id=server_id)
        url = payload.url

    if url is not None:
        if urlsplit(url).scheme != "https":
            raise EnrollmentError(f"url must be https, got {url!r}")
        clash = url_collision(service.gateway, url, exclude_id=server_id)
        if clash is not None:
            raise EnrollmentError(
                f"{clash.url} is already configured as {clash.id!r} — the same "
                "backup server, added twice"
            )
        entry.url = url
    if label is not None:
        if not label.strip():
            raise EnrollmentError("label must not be empty")
        entry.label = label
    if default:
        for other in _others(service.gateway, server_id):
            other.default = False
    if default is not None:
        entry.default = default
    if payload is not None:
        # New credentials are managed by us, so the entry follows them into the
        # bundle directory even if it previously pointed somewhere hand-configured.
        fresh = server_entry(payload, mtls_dir, default=entry.default)
        entry.cert, entry.key, entry.cacert = fresh.cert, fresh.key, fresh.cacert

    # Re-validate the whole section before touching disk: a config we'd refuse to
    # load must never be written.
    gateway = GatewayConfig.model_validate(service.gateway.model_dump(mode="json"))

    if payload is not None:
        write_bundle(mtls_dir, payload)
    save_service_section(config_path, "gateway", gateway.model_dump(mode="json"))
    return entry


def remove(
    server_id: str,
    config_path: pathlib.Path | str,
    *,
    mtls_dir: pathlib.Path | str = DEFAULT_GATEWAY_MTLS_DIR,
) -> tuple[BackendServer, pathlib.Path | None]:
    """Drop a server from the gateway config; return it and any bundle dir removed.

    The bundle is deleted only when it is one we manage — the entry's cert must
    resolve inside `mtls_dir/<id>`. A hand-configured or shared bundle path is left
    alone (reported as None), so this can never delete arbitrary files.
    """
    config_path = pathlib.Path(config_path)
    service = load_gateway_config(config_path)
    remaining = [s for s in service.gateway.servers if s.id != server_id]
    if len(remaining) == len(service.gateway.servers):
        raise EnrollmentError(f"no server {server_id!r} in {config_path}")
    entry = next(s for s in service.gateway.servers if s.id == server_id)

    service.gateway.servers = remaining
    save_service_section(
        config_path, "gateway", service.gateway.model_dump(mode="json")
    )

    managed = bundle_dir(mtls_dir, server_id)
    try:
        owned = pathlib.Path(entry.cert).resolve().is_relative_to(managed.resolve())
    except OSError:
        owned = False
    if owned and managed.is_dir():
        shutil.rmtree(managed)
        return entry, managed
    return entry, None


def _load_cert(pem: str, what: str) -> x509.Certificate:
    try:
        return x509.load_pem_x509_certificate(pem.encode())
    except (ValueError, TypeError) as exc:
        raise EnrollmentError(f"could not load {what}: {exc}") from exc


def _spki(public_key: object) -> bytes:
    return public_key.public_bytes(
        serialization.Encoding.DER,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    )
