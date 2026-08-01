"""Local PKI bootstrap + client-cert issuance for the CLI.

`nbctl pki init` ensures a CA, a server certificate, and the three fixed client
certificates (admin, gateway, metrics) exist — generating any that are missing
(idempotent; existing material is never overwritten) — and stages the gateway's client
bundle. The backup **server** never generates anything; it only consumes the
resulting files. This lets the service run with mandatory mTLS without hand-running
``openssl``.

The material is split across two directories so the issuance key and client
bundles aren't distributed alongside the server-facing cert:

  ``pki_dir`` (the API's private PKI — ``system.pki``):
    cacert.pem               the CA cert (verifies server + clients)
    cacert.key               the CA private key (issuance; 0600)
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
"""

from __future__ import annotations

import dataclasses
import logging
import os
import pathlib
import shutil

from ..config import ADMIN_CN, GATEWAY_CN, METRICS_CN
from . import ca

logger = logging.getLogger(__name__)


@dataclasses.dataclass(frozen=True)
class ResolvedTls:
    tls_dir: pathlib.Path
    pki_dir: pathlib.Path
    ca_cert: pathlib.Path  # server-facing copy of the CA cert (in tls_dir)
    pki_ca_cert: pathlib.Path  # the CA cert alongside its key (in pki_dir)
    ca_key: pathlib.Path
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

    The CA lives in `pki_dir` (cacert.pem + cacert.key) together with the admin,
    gateway and metrics client bundles. Server-facing material (server.pem/key)
    lands in `tls_dir`, and the CA cert is copied there as cacert.pem so the
    listener can verify clients. `pki_dir` defaults to `tls_dir` when unset.
    Idempotent — existing files are never overwritten.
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
        ca_key=pki_dir / "cacert.key",
        server_cert=tls_dir / "server.pem",
        server_key=tls_dir / "server.key",
        admin_cert=pki_dir / "admin.pem",
        admin_key=pki_dir / "admin.key",
        gateway_cert=pki_dir / "gateway.pem",
        gateway_key=pki_dir / "gateway.key",
        metrics_cert=pki_dir / "nc-backup-metrics.pem",
        metrics_key=pki_dir / "nc-backup-metrics.key",
    )

    if not (r.pki_ca_cert.exists() and r.ca_key.exists()):
        logger.info("bootstrap: generating CA in %s", pki_dir)
        cert, key = ca.generate_ca()
        write_private(r.pki_ca_cert, cert, 0o644)
        write_private(r.ca_key, key, 0o600)

    ca_cert_pem = r.pki_ca_cert.read_bytes()
    ca_key_pem = r.ca_key.read_bytes()

    # Place the CA cert alongside the server certs so the HTTPS listener's
    # ssl_ca_certs (and clients) can verify against it without reaching into pki.
    if not r.ca_cert.exists():
        write_private(r.ca_cert, ca_cert_pem.decode(), 0o644)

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

    if not (r.admin_cert.exists() and r.admin_key.exists()):
        logger.info("bootstrap: generating admin client cert (CN=%s)", ADMIN_CN)
        cert, key = ca.issue_client_cert(ca_cert_pem, ca_key_pem, cn=ADMIN_CN)
        write_private(r.admin_cert, cert, 0o644)
        write_private(r.admin_key, key, 0o600)

    if not (r.gateway_cert.exists() and r.gateway_key.exists()):
        logger.info("bootstrap: generating gateway client cert (CN=%s)", GATEWAY_CN)
        cert, key = ca.issue_client_cert(ca_cert_pem, ca_key_pem, cn=GATEWAY_CN)
        write_private(r.gateway_cert, cert, 0o644)
        write_private(r.gateway_key, key, 0o600)

    if not (r.metrics_cert.exists() and r.metrics_key.exists()):
        logger.info("bootstrap: generating metrics client cert (CN=%s)", METRICS_CN)
        cert, key = ca.issue_client_cert(ca_cert_pem, ca_key_pem, cn=METRICS_CN)
        write_private(r.metrics_cert, cert, 0o644)
        write_private(r.metrics_key, key, 0o600)

    return r


def stage_gateway_bundle(
    pki_dir: pathlib.Path | str,
    cacert: pathlib.Path | str,
    gateway_dir: pathlib.Path | str,
) -> bool:
    """Copy the non-admin gateway bundle + CA cert into the gateway dir.

    The gateway authenticates to the API with the gateway client cert but
    must never see the CA key or the admin cert, so only gateway.pem/.key +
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
