"""Local PKI bootstrap for the CLI.

`nbctl pki init` generates a CA, a server certificate, and the three fixed client
certificates (admin, gateway, metrics), then stages the gateway's client bundle. The
backup **server** never generates anything; it only consumes the resulting files. This
lets the service run with mandatory mTLS without hand-running ``openssl``.

**The CA key is never written to disk.** It exists only in memory for the single
issuance pass, then is discarded. The host authorizes exactly three fixed CNs (see
security.py) and never gains new identities, so nothing needs to issue again — and a
key that is never persisted cannot be stolen to mint an admin cert. The cost is that
the PKI is immutable: no renewal, no reissue, no per-leaf rotation.

That makes bootstrap all-or-nothing rather than per-file idempotent. A complete PKI is
a no-op; an absent one is generated whole; a **partial** one is refused, because
without the key the missing pieces can't be recreated to match the surviving CA.

The material is split across two directories so the client bundles aren't distributed
alongside the server-facing cert:

  ``pki_dir`` (the API's private PKI — ``system.pki``):
    cacert.pem               the CA cert (verifies server + clients)
    admin.pem / admin.key    the admin client cert (superuser; the only identity
                             allowed to run `pki init`, and only from localhost)
    gateway.pem / gateway.key  the gateway's client cert (carries per-user
                             roles via a signed assertion)
    nc-backup-metrics.pem / .key  a scrape identity limited to the /metrics/*
                             router

  ``tls_dir`` (server-facing, presented by both listeners):
    server.pem / server.key  the HTTPS server cert (serverAuth; key is 0600)
    cacert.pem               a copy of the CA cert (the listener's ssl_ca_certs)

The admin bundle to hand to the local operator is ``pki_dir/admin.pem`` +
``pki_dir/admin.key`` + ``pki_dir/cacert.pem``.

Revoking a host's certificates means replacing its whole PKI — there is no CRL and no
OCSP. Each host runs its own CA, so the blast radius is that one host:

  1. clear ``pki_dir`` (and the server cert, to re-mint it) and re-run `nbctl pki init`
  2. `nbctl gateway servers rm <id>` on each enrolled gateway — this must come first, since
     `enroll.check_duplicate` rejects a host already configured by id, URL or CA
     fingerprint
  3. `nbctl pki export-gateway` on the host, then `nbctl gateway servers add <token>`
"""

from __future__ import annotations

import dataclasses
import datetime
import logging
import os
import pathlib
import shutil
from collections.abc import Iterable

from cryptography import x509

from ..config import ADMIN_CN, GATEWAY_CN, GATEWAY_LEAF_DAYS, METRICS_CN
from . import ca

logger = logging.getLogger(__name__)


class PkiIncompleteError(Exception):
    """Some PKI material is present and some is missing.

    Unrecoverable: the CA key was discarded at bootstrap, so the missing pieces can't
    be reissued to match the surviving CA. The only fix is to replace the whole PKI.
    """


class GatewayTlsError(Exception):
    """The gateway's server cert can't be written where it was asked to go."""


@dataclasses.dataclass(frozen=True)
class ResolvedTls:
    tls_dir: pathlib.Path
    pki_dir: pathlib.Path
    ca_cert: pathlib.Path  # server-facing copy of the CA cert (in tls_dir)
    pki_ca_cert: pathlib.Path  # the CA cert in the private PKI (in pki_dir)
    server_cert: pathlib.Path
    server_key: pathlib.Path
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


def bootstrap(
    tls_dir: pathlib.Path | str,
    server_names: list[str] | None = None,
    hostname: str = "localhost",
    pki_dir: pathlib.Path | str | None = None,
) -> ResolvedTls:
    """Ensure the CA, server cert and the three client certs exist; return paths.

    The CA cert lives in `pki_dir` alongside the admin, gateway and metrics client
    bundles; its key is never written (see the module docstring). Server-facing
    material (server.pem/key) lands in `tls_dir`, and the CA cert is copied there as
    cacert.pem so the listener can verify clients. `pki_dir` defaults to `tls_dir`.

    All-or-nothing: a complete PKI is left untouched, an absent one is generated
    whole. Anything in between raises PkiIncompleteError — without the CA key the
    gaps can't be filled to match the CA that is still there.
    """
    tls_dir = pathlib.Path(tls_dir)
    pki_dir = pathlib.Path(pki_dir) if pki_dir is not None else tls_dir
    for d in {tls_dir, pki_dir}:
        d.mkdir(parents=True, exist_ok=True)
        d.chmod(0o700)

    r = ResolvedTls(
        tls_dir=tls_dir,
        pki_dir=pki_dir,
        ca_cert=tls_dir / "cacert.pem",
        pki_ca_cert=pki_dir / "cacert.pem",
        server_cert=tls_dir / "server.pem",
        server_key=tls_dir / "server.key",
        admin_cert=pki_dir / "admin.pem",
        admin_key=pki_dir / "admin.key",
        gateway_cert=pki_dir / "gateway.pem",
        gateway_key=pki_dir / "gateway.key",
        metrics_cert=pki_dir / "nc-backup-metrics.pem",
        metrics_key=pki_dir / "nc-backup-metrics.key",
    )

    # The CA cert and the three client bundles are one unit: issued in a single pass
    # and unrepairable apart. A set, because pki_ca_cert and ca_cert are the same
    # file when pki_dir defaults to tls_dir.
    group = {
        r.pki_ca_cert,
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
        # The server cert is issued by the same discarded key, so a complete PKI
        # missing its server cert is just as unrepairable.
        if not (r.server_cert.exists() and r.server_key.exists()):
            raise PkiIncompleteError(
                _incomplete(pki_dir, [r.server_cert, r.server_key])
            )
        return r
    if have:
        raise PkiIncompleteError(_incomplete(pki_dir, group - have))

    logger.info("bootstrap: generating CA in %s (key is not persisted)", pki_dir)
    ca_cert, ca_key = ca.generate_ca()
    ca_cert_pem, ca_key_pem = ca_cert.encode(), ca_key.encode()
    write_private(r.pki_ca_cert, ca_cert, 0o644)
    # Place the CA cert alongside the server certs so the HTTPS listener's
    # ssl_ca_certs (and clients) can verify against it without reaching into pki.
    write_private(r.ca_cert, ca_cert, 0o644)

    # Operator-supplied server TLS: an externally managed cert chains to its own CA
    # and is not ours to replace.
    if not (r.server_cert.exists() and r.server_key.exists()):
        host = hostname or "localhost"
        sans: list[str] = []
        for name in [host, "localhost", "127.0.0.1", "::1", *(server_names or [])]:
            if name and name not in sans:
                sans.append(name)
        logger.info("bootstrap: generating server cert (CN=%s, SANs=%s)", host, sans)
        cert, key = ca.issue_server_cert(ca_cert_pem, ca_key_pem, cn=host, sans=sans)
        write_private(r.server_cert, cert, 0o644)
        write_private(r.server_key, key, 0o600)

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
        "after bootstrap by design, so these cannot be reissued. Clear the PKI and "
        "server certs, re-run `nbctl pki init`, and re-enroll any gateways."
    )


@dataclasses.dataclass(frozen=True)
class GatewayTls:
    cert: pathlib.Path
    key: pathlib.Path
    cacert: pathlib.Path
    common_name: str
    sans: list[str]
    not_after: datetime.datetime


def bootstrap_gateway_tls(
    cert: pathlib.Path | str,
    key: pathlib.Path | str,
    cacert: pathlib.Path | str,
    *,
    hostname: str = "localhost",
    server_names: list[str] | None = None,
    days: int = GATEWAY_LEAF_DAYS,
    force: bool = False,
    api_cacert: pathlib.Path | str | None = None,
) -> GatewayTls:
    """Issue the gateway's browser-facing server cert from a throwaway CA.

    The gateway listener presents `cert`/`key` and never verifies clients, but
    `_require_tls_present` demands a loadable `cacert` too — so the CA cert is written
    alongside as the thing an operator imports to silence browser warnings.

    Like `bootstrap`, the CA key is never persisted: it signs one leaf and is dropped.
    Reissuing therefore mints a whole new CA, which callers must say out loud. Unlike
    `bootstrap` that is safe here, because nothing pins this cert — no enrolled backend
    depends on it and no client verifies it.
    """
    cert, key, cacert = pathlib.Path(cert), pathlib.Path(key), pathlib.Path(cacert)

    # The gateway's tls paths default to the same dir `pki init` writes. Replacing the
    # API's cacert.pem there would swap the CA its listener verifies clients against,
    # rejecting admin, metrics and every enrolled gateway at once. There is no safe
    # in-place replacement, so --force does not reach this.
    if api_cacert is not None:
        api_cacert = pathlib.Path(api_cacert)
        if api_cacert.exists() and _same_file(cacert, api_cacert):
            raise GatewayTlsError(
                f"{cacert} is the backup API's CA certificate. Overwriting it would "
                "make the API reject every client certificate it has issued. Point the "
                "gateway config's tls.cert/key/cacert at a gateway-only directory."
            )

    existing = [p for p in (cert, key, cacert) if p.exists()]
    if existing and not force:
        names = ", ".join(str(p) for p in existing)
        raise GatewayTlsError(
            f"refusing to overwrite {names} — pass --force to reissue (this mints a "
            "new CA, which every browser must trust again)"
        )

    for parent in {cert.parent, key.parent, cacert.parent}:
        parent.mkdir(parents=True, exist_ok=True)
        parent.chmod(0o700)  # holds a private key — not world-traversable

    cn = next((n for n in (server_names or []) if n), None) or hostname or "localhost"
    sans: list[str] = []
    for name in [cn, *(server_names or []), "localhost", "127.0.0.1", "::1"]:
        if name and name not in sans:
            sans.append(name)

    logger.info("gateway tls: generating cert (CN=%s, SANs=%s)", cn, sans)
    ca_cert, ca_key = ca.generate_ca(cn="nc-backup gateway CA")
    leaf, leaf_key = ca.issue_server_cert(
        ca_cert.encode(), ca_key.encode(), cn=cn, sans=sans, days=days
    )
    write_private(cert, leaf, 0o644)
    write_private(key, leaf_key, 0o600)
    write_private(cacert, ca_cert, 0o644)

    not_after = x509.load_pem_x509_certificate(leaf.encode()).not_valid_after_utc
    return GatewayTls(cert, key, cacert, cn, sans, not_after)


def _same_file(a: pathlib.Path, b: pathlib.Path) -> bool:
    """True when two paths name the same file, following symlinks."""
    try:
        return a.resolve() == b.resolve()
    except OSError:
        return False


def stage_gateway_bundle(
    pki_dir: pathlib.Path | str,
    cacert: pathlib.Path | str,
    gateway_dir: pathlib.Path | str,
) -> bool:
    """Copy the non-admin gateway bundle + CA cert into the gateway dir.

    The gateway authenticates to the API with the gateway client cert but
    must never see the admin cert, so only gateway.pem/.key +
    cacert.pem are copied into `gateway_dir` (keys 0600). These are managed
    mirrors of the PKI, so they are refreshed to match it. Returns False if any
    source is missing (e.g. operator-supplied server TLS with no minted gateway
    cert).
    """
    pki_dir = pathlib.Path(pki_dir)
    gateway_dir = pathlib.Path(gateway_dir)
    sources = {
        "gateway.pem": pki_dir / "gateway.pem",
        "gateway.key": pki_dir / "gateway.key",
        "cacert.pem": pathlib.Path(cacert),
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
