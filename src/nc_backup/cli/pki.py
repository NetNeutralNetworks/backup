"""Local PKI + server-TLS bootstrap for the CLI. Two independent generators:

`nbctl pki init` (``bootstrap``) — the mTLS client PKI: a CA plus the three fixed
client certs (admin, gateway, metrics) in ``pki_dir()``. The API listener verifies
clients against this CA; nothing else trusts it.

`nbctl tls init` (``bootstrap_tls``) — the server cert both listeners present, plus
the CA that signed it (``tls_dir()/cacert.pem``) as the anchor clients and browsers
trust. Independent of the client PKI, so the server cert is replaceable without
touching client identities.

**Neither CA key is ever written to disk** — each lives in memory for its single
issuance pass and is discarded, so it cannot be stolen to mint an admin cert. The
host authorizes exactly three fixed CNs (see auth/security.py) and never gains new
identities, so nothing needs to issue again. The cost is an immutable PKI:
bootstrap is all-or-nothing, and a *partial* PKI is refused because the missing
pieces can't be recreated to match the surviving CA. See SPEC.md for the
revocation procedure.
"""

from __future__ import annotations

import contextlib
import dataclasses
import datetime
import logging
import os
import pathlib
import shutil
import time
from collections.abc import Iterable

from cryptography import x509
from cryptography.x509.oid import NameOID

from .. import config
from ..config import ADMIN_CN, GATEWAY_CN, SERVER_LEAF_DAYS, METRICS_CN
from . import ca

logger = logging.getLogger(__name__)

# How long a concurrent `tls init` waits for the lock holder to finish minting
# (containers sharing the tls volume race on first boot).
_LOCK_WAIT_SECONDS = 30.0


class PkiIncompleteError(Exception):
    """Some PKI material is present and some missing. Unrecoverable — the CA key
    was discarded at bootstrap, so the only fix is to replace the whole PKI."""


class TlsInitError(Exception):
    """The server cert can't be written where it was asked to go."""


@dataclasses.dataclass(frozen=True)
class ResolvedPki:
    pki_dir: pathlib.Path
    ca_cert: pathlib.Path  # the client CA the API listener verifies against
    admin_cert: pathlib.Path
    admin_key: pathlib.Path
    gateway_cert: pathlib.Path
    gateway_key: pathlib.Path
    metrics_cert: pathlib.Path
    metrics_key: pathlib.Path


def write_private(path: pathlib.Path, text: str, mode: int = 0o600) -> None:
    """Write `text` to `path`, created with `mode` from the start.

    Uses os.open so a private key (0600) is never briefly world-readable
    between a default-umask create and a chmod. The trailing chmod fixes an
    already-existing file's mode too.
    """
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(text)
    os.chmod(path, mode)


def bootstrap() -> ResolvedPki:
    """Ensure the client CA and the three client certs exist; return paths.

    Everything lands in the fixed PKI dir; the CA key is never written (see the
    module docstring). All-or-nothing: a complete PKI is left untouched, an
    absent one is generated whole. Anything in between raises PkiIncompleteError
    — without the CA key the gaps can't be filled to match the CA that is still
    there.
    """
    pki_dir = config.pki_dir()
    pki_dir.mkdir(parents=True, exist_ok=True)
    pki_dir.chmod(0o700)

    r = ResolvedPki(
        pki_dir=pki_dir,
        ca_cert=config.client_ca_cert(),
        admin_cert=pki_dir / "admin.pem",
        admin_key=pki_dir / "admin.key",
        gateway_cert=pki_dir / "gateway.pem",
        gateway_key=pki_dir / "gateway.key",
        metrics_cert=pki_dir / "nc-backup-metrics.pem",
        metrics_key=pki_dir / "nc-backup-metrics.key",
    )

    # The CA cert and the three client bundles are one unit: issued in a single
    # pass and unrepairable apart.
    group = {
        r.ca_cert,
        r.admin_cert,
        r.admin_key,
        r.gateway_cert,
        r.gateway_key,
        r.metrics_cert,
        r.metrics_key,
    }
    have = {p for p in group if p.exists()}

    if have == group:
        return r
    if have:
        raise PkiIncompleteError(_incomplete(pki_dir, group - have))

    logger.info("bootstrap: generating client CA in %s (key is not persisted)", pki_dir)
    ca_cert, ca_key = ca.generate_ca(cn="nc-backup client CA")
    ca_cert_pem, ca_key_pem = ca_cert.encode(), ca_key.encode()
    write_private(r.ca_cert, ca_cert, 0o644)

    for cn, cert_path, key_path in (
        (ADMIN_CN, r.admin_cert, r.admin_key),
        (GATEWAY_CN, r.gateway_cert, r.gateway_key),
        (METRICS_CN, r.metrics_cert, r.metrics_key),
    ):
        logger.info("bootstrap: generating client cert (CN=%s)", cn)
        cert, key = ca.issue_client_cert(ca_cert_pem, ca_key_pem, cn=cn)
        write_private(cert_path, cert, 0o644)
        write_private(key_path, key, 0o600)

    return r


def _incomplete(pki_dir: pathlib.Path, missing: Iterable[pathlib.Path]) -> str:
    names = ", ".join(sorted(str(p) for p in missing))
    return (
        f"PKI in {pki_dir} is incomplete (missing {names}). The CA key is discarded "
        "after bootstrap by design, so these cannot be reissued. Clear the PKI, "
        "re-run `nbctl pki init`, and re-enroll any gateways."
    )


@dataclasses.dataclass(frozen=True)
class ServerTls:
    cert: pathlib.Path
    key: pathlib.Path
    cacert: pathlib.Path
    common_name: str
    sans: list[str]
    not_after: datetime.datetime
    created: bool  # False: complete material already existed (idempotent no-op)


def _existing_tls(
    cert: pathlib.Path, key: pathlib.Path, cacert: pathlib.Path
) -> ServerTls:
    """Describe the server cert already on disk (the idempotent-return path)."""
    leaf = x509.load_pem_x509_certificate(cert.read_bytes())
    cns = leaf.subject.get_attributes_for_oid(NameOID.COMMON_NAME)
    sans: list[str] = []
    with contextlib.suppress(x509.ExtensionNotFound):
        san = leaf.extensions.get_extension_for_class(x509.SubjectAlternativeName)
        sans = [
            *san.value.get_values_for_type(x509.DNSName),
            *(str(ip) for ip in san.value.get_values_for_type(x509.IPAddress)),
        ]
    cn = str(cns[0].value) if cns else ""
    return ServerTls(cert, key, cacert, cn, sans, leaf.not_valid_after_utc, False)


def bootstrap_tls(
    *,
    hostname: str = "localhost",
    server_names: list[str] | None = None,
    days: int = SERVER_LEAF_DAYS,
    force: bool = False,
) -> ServerTls:
    """Issue the server cert both listeners present, from a throwaway CA.

    At the fixed tls paths. The CA cert is written alongside as cacert.pem — the
    anchor clients (nbctl --cacert, enrolled gateways, browsers) verify the
    server cert against. Independent of the client PKI in ``pki_dir()``.

    Like `bootstrap`, the CA key is never persisted: it signs one leaf and is
    dropped. Reissuing (`force`) therefore mints a whole new CA, which callers
    must say out loud — everything that trusts the old one must re-trust (and
    enrolled gateways re-enroll). Since renewal is impossible, `days` defaults
    to the CA's own 10 years; a directly browser-facing gateway passes 397 (see
    SERVER_LEAF_DAYS). Complete existing material is returned as-is
    (idempotent); partial material is refused.

    Concurrency-safe for containers sharing the tls volume: a lock file
    serializes minting, and a contender waits for the winner's material.
    """
    cert, key, cacert = config.server_cert(), config.server_key(), config.ca_cert()

    for parent in {cert.parent, key.parent, cacert.parent}:
        parent.mkdir(parents=True, exist_ok=True)
        parent.chmod(0o700)  # holds a private key — not world-traversable

    lock = config.tls_dir() / ".tls-init.lock"
    deadline = time.monotonic() + _LOCK_WAIT_SECONDS
    while True:
        try:
            os.close(os.open(lock, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
            break
        except FileExistsError:
            # Another process is minting right now. Take its result once the
            # lock is gone (not just the files — a PEM may be half-written), or
            # reclaim the lock if it exited without producing one.
            if time.monotonic() >= deadline:
                raise TlsInitError(
                    f"timed out waiting for a concurrent tls init ({lock}); if "
                    "no other process is running, remove the lock file and retry"
                ) from None
            time.sleep(0.2)
            if not lock.exists() and config.tls_files_present():
                return _existing_tls(cert, key, cacert)

    try:
        existing = [p for p in (cert, key, cacert) if p.exists()]
        if existing and not force:
            if len(existing) == 3:
                return _existing_tls(cert, key, cacert)
            missing = ", ".join(
                str(p) for p in (cert, key, cacert) if p not in existing
            )
            raise TlsInitError(
                f"server TLS material in {config.tls_dir()} is incomplete "
                f"(missing {missing}) — remove the leftovers or pass --force to "
                "reissue all three"
            )

        cn = (
            next((n for n in (server_names or []) if n), None)
            or hostname
            or "localhost"
        )
        sans: list[str] = []
        for name in [cn, *(server_names or []), "localhost", "127.0.0.1", "::1"]:
            if name and name not in sans:
                sans.append(name)

        logger.info("tls init: generating server cert (CN=%s, SANs=%s)", cn, sans)
        ca_cert, ca_key = ca.generate_ca(cn="nc-backup server CA")
        leaf, leaf_key = ca.issue_server_cert(
            ca_cert.encode(), ca_key.encode(), cn=cn, sans=sans, days=days
        )
        write_private(cert, leaf, 0o644)
        write_private(key, leaf_key, 0o600)
        write_private(cacert, ca_cert, 0o644)

        not_after = x509.load_pem_x509_certificate(leaf.encode()).not_valid_after_utc
        return ServerTls(cert, key, cacert, cn, sans, not_after, True)
    finally:
        with contextlib.suppress(OSError):
            lock.unlink()


def stage_gateway_bundle() -> bool:
    """Copy the non-admin gateway bundle + CA cert into the gateway mtls dir.

    The gateway authenticates to the API with the gateway client cert but
    must never see the admin cert, so only gateway.pem/.key +
    cacert.pem are copied into the gateway mtls dir (keys 0600). These are
    managed mirrors of the PKI, so they are refreshed to match it. Returns False
    if any source is missing (e.g. operator-supplied server TLS with no minted
    gateway cert).
    """
    pki_dir = config.pki_dir()
    gateway_dir = config.gateway_mtls_dir()
    sources = {
        "gateway.pem": pki_dir / "gateway.pem",
        "gateway.key": pki_dir / "gateway.key",
        "cacert.pem": config.ca_cert(),
    }
    if not all(src.exists() for src in sources.values()):
        return False
    gateway_dir.mkdir(parents=True, exist_ok=True)
    gateway_dir.chmod(0o700)  # holds a private key — not world-traversable
    for name, src in sources.items():
        dst = gateway_dir / name
        if name.endswith(".key"):
            # Recreate the key at 0600 (never a world-readable copy window).
            write_private(dst, src.read_text(encoding="utf-8"), 0o600)
        else:
            shutil.copyfile(src, dst)
            dst.chmod(0o644)
    logger.info("staged gateway mTLS bundle in %s", gateway_dir)
    return True
