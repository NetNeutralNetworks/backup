"""First-boot PKI bootstrap.

On startup the service ensures it has a CA, a server certificate, and an admin
client certificate under a TLS directory — generating any that are missing
(idempotent; existing material is never overwritten). This lets the service run
with mandatory mTLS out of the box without an operator hand-running ``openssl``.

Layout (under ``tls_dir``):
  ca.crt / ca.key          the CA (ca.key is 0600)
  server.crt / server.key  the HTTPS server cert (serverAuth)
  admin.crt / admin.key    the admin client cert (the only identity allowed to
                           issue further certs, and only from localhost)
  ui-user.crt / ui-user.key  a non-admin client cert for the management UI to
                           authenticate to the API over mTLS (any CA-signed cert
                           is accepted unless ``api.allowed_clients`` restricts it)

The admin bundle to hand to the local operator is ``admin.crt`` + ``admin.key``
+ ``ca.crt`` in this directory.
"""

from __future__ import annotations

import dataclasses
import logging
import pathlib

from . import ca

logger = logging.getLogger(__name__)

# CN of the client cert minted for the management UI (non-admin identity).
UI_USER_CN = "nc-backup-ui"


@dataclasses.dataclass(frozen=True)
class ResolvedTls:
    tls_dir: pathlib.Path
    ca_cert: pathlib.Path
    ca_key: pathlib.Path
    server_cert: pathlib.Path
    server_key: pathlib.Path
    admin_cert: pathlib.Path
    admin_key: pathlib.Path
    ui_user_cert: pathlib.Path
    ui_user_key: pathlib.Path


def _write(path: pathlib.Path, text: str, mode: int) -> None:
    path.write_text(text, encoding="utf-8")
    path.chmod(mode)


def bootstrap(
    tls_dir: pathlib.Path | str,
    admin_cn: str,
    server_names: list[str] | None = None,
    hostname: str = "localhost",
) -> ResolvedTls:
    """Ensure CA + server + admin certs exist under `tls_dir`; return their paths."""
    tls_dir = pathlib.Path(tls_dir)
    tls_dir.mkdir(parents=True, exist_ok=True)
    tls_dir.chmod(0o700)

    r = ResolvedTls(
        tls_dir=tls_dir,
        ca_cert=tls_dir / "ca.crt",
        ca_key=tls_dir / "ca.key",
        server_cert=tls_dir / "server.crt",
        server_key=tls_dir / "server.key",
        admin_cert=tls_dir / "admin.crt",
        admin_key=tls_dir / "admin.key",
        ui_user_cert=tls_dir / "ui-user.crt",
        ui_user_key=tls_dir / "ui-user.key",
    )

    if not (r.ca_cert.exists() and r.ca_key.exists()):
        logger.info("bootstrap: generating CA in %s", tls_dir)
        cert, key = ca.generate_ca()
        _write(r.ca_cert, cert, 0o644)
        _write(r.ca_key, key, 0o600)

    ca_cert_pem = r.ca_cert.read_bytes()
    ca_key_pem = r.ca_key.read_bytes()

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
