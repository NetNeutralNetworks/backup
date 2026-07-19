"""Local PKI bootstrap + client-cert issuance for the CLI.

`nbctl pki init` ensures a CA, a server certificate, and the admin +
ui-user client certificates exist — generating any that are missing (idempotent;
existing material is never overwritten) — and stages the UI's client bundle. The
backup **server** never generates anything; it only consumes the resulting files.
This lets the service run with mandatory mTLS without hand-running ``openssl``.

The material is split across two directories so the issuance key and client
bundles aren't distributed alongside the server-facing cert:

  ``pki_dir`` (the API's private PKI — ``system.pki``):
    cacert.pem               the CA cert (verifies server + clients)
    cacert.key               the CA private key (issuance; 0600)
    admin.pem / admin.key    the admin client cert (the only identity allowed to
                             issue further certs, and only from localhost)
    ui-user.pem / ui-user.key  a non-admin client cert for the management UI to
                             authenticate to the API over mTLS (a built-in
                             identity, always authorized like the admin CN,
                             independent of ``api.allowed_clients``)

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

from ..config import UI_USER_CN as UI_USER_CN  # re-export: the UI's non-admin CN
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
    ui_user_cert: pathlib.Path
    ui_user_key: pathlib.Path


def _write(path: pathlib.Path, text: str, mode: int) -> None:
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
    admin_cn: str,
    server_names: list[str] | None = None,
    hostname: str = "localhost",
    pki_dir: pathlib.Path | str | None = None,
) -> ResolvedTls:
    """Ensure the CA, server cert and client certs exist; return their paths.

    The CA lives in `pki_dir` (cacert.pem + cacert.key) together with the admin
    and ui-user client bundles. Server-facing material (server.pem/key) lands in
    `tls_dir`, and the CA cert is copied there as cacert.pem so the listener can
    verify clients. `pki_dir` defaults to `tls_dir` when unset. Idempotent —
    existing files are never overwritten.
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
        ui_user_cert=pki_dir / "ui-user.pem",
        ui_user_key=pki_dir / "ui-user.key",
    )

    if not (r.pki_ca_cert.exists() and r.ca_key.exists()):
        logger.info("bootstrap: generating CA in %s", pki_dir)
        cert, key = ca.generate_ca()
        _write(r.pki_ca_cert, cert, 0o644)
        _write(r.ca_key, key, 0o600)

    ca_cert_pem = r.pki_ca_cert.read_bytes()
    ca_key_pem = r.ca_key.read_bytes()

    # Place the CA cert alongside the server certs so the HTTPS listener's
    # ssl_ca_certs (and clients) can verify against it without reaching into pki.
    if not r.ca_cert.exists():
        _write(r.ca_cert, ca_cert_pem.decode(), 0o644)

    if not (r.server_cert.exists() and r.server_key.exists()):
        host = hostname or "localhost"
        sans: list[str] = []
        for name in [host, "localhost", "127.0.0.1", "::1", *(server_names or [])]:
            if name and name not in sans:
                sans.append(name)
        logger.info("bootstrap: generating server cert (CN=%s, SANs=%s)", host, sans)
        cert, key = ca.issue_server_cert(ca_cert_pem, ca_key_pem, cn=host, sans=sans)
        _write(r.server_cert, cert, 0o644)
        _write(r.server_key, key, 0o600)

    if not (r.admin_cert.exists() and r.admin_key.exists()):
        logger.info("bootstrap: generating admin client cert (CN=%s)", admin_cn)
        cert, key = ca.issue_client_cert(ca_cert_pem, ca_key_pem, cn=admin_cn)
        _write(r.admin_cert, cert, 0o644)
        _write(r.admin_key, key, 0o600)

    if not (r.ui_user_cert.exists() and r.ui_user_key.exists()):
        logger.info("bootstrap: generating UI client cert (CN=%s)", UI_USER_CN)
        cert, key = ca.issue_client_cert(ca_cert_pem, ca_key_pem, cn=UI_USER_CN)
        _write(r.ui_user_cert, cert, 0o644)
        _write(r.ui_user_key, key, 0o600)

    return r


def stage_management_bundle(
    pki_dir: pathlib.Path | str,
    cacert: pathlib.Path | str,
    mgmt_dir: pathlib.Path | str,
) -> bool:
    """Copy the non-admin ui-user bundle + CA cert into the management dir.

    The management UI authenticates to the API with the ui-user client cert but
    must never see the CA key or the admin cert, so only ui-user.pem/.key +
    cacert.pem are copied into `mgmt_dir` (keys 0600). These are managed mirrors
    of the PKI, so they are refreshed to match it. Returns False if any source is
    missing (e.g. operator-supplied server TLS with no minted ui-user).
    """
    pki_dir = pathlib.Path(pki_dir)
    mgmt_dir = pathlib.Path(mgmt_dir)
    sources = {
        "ui-user.pem": pki_dir / "ui-user.pem",
        "ui-user.key": pki_dir / "ui-user.key",
        "cacert.pem": pathlib.Path(cacert),
    }
    if not all(src.exists() for src in sources.values()):
        return False
    mgmt_dir.mkdir(parents=True, exist_ok=True)
    mgmt_dir.chmod(0o700)  # holds a private key — not world-traversable
    for name, src in sources.items():
        dst = mgmt_dir / name
        if name.endswith(".key"):
            # Recreate the key at 0600 (never a world-readable copy window).
            _write(dst, src.read_text(encoding="utf-8"), 0o600)
        else:
            shutil.copyfile(src, dst)
            dst.chmod(0o644)
    logger.info("staged management mTLS bundle (ui-user) in %s", mgmt_dir)
    return True


def issue_client(
    pki_dir: pathlib.Path | str,
    cn: str,
    sans: list[str] | None = None,
    days: int = 365,
) -> tuple[str, str, str]:
    """Mint a client cert from the local CA in `pki_dir`.

    Returns ``(cert_pem, key_pem, ca_cert_pem)``. Raises ``FileNotFoundError`` if
    the CA material is absent (run ``pki init`` first). Callers enforce policy
    (e.g. refusing the admin CN) before calling this.
    """
    pki_dir = pathlib.Path(pki_dir)
    ca_cert = pki_dir / "cacert.pem"
    ca_key = pki_dir / "cacert.key"
    if not (ca_cert.exists() and ca_key.exists()):
        raise FileNotFoundError(
            f"no CA in {pki_dir} (expected cacert.pem + cacert.key); "
            "run `nbctl pki init` first"
        )
    ca_cert_pem = ca_cert.read_bytes()
    cert, key = ca.issue_client_cert(
        ca_cert_pem, ca_key.read_bytes(), cn, sans or [], days
    )
    return cert, key, ca_cert_pem.decode()
