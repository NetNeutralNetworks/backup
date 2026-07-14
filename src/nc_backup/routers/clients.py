"""Server-side client-certificate issuance (admin-only, localhost-only)."""

from __future__ import annotations

import logging
import pathlib
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from .. import ca
from ..config import AppConfig
from ..security import require_admin_local
from .common import persist_config

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1")


class ClientCertRequest(BaseModel):
    cn: str  # common name / primary identity of the client
    sans: list[str] = []  # optional extra DNS/IP identities
    days: int = 365  # validity period
    authorize: bool = False  # also add `cn` to api.allowed_clients (and persist)


@router.post("/clients", status_code=201, dependencies=[Depends(require_admin_local)])
def create_client_cert(request: Request, body: ClientCertRequest) -> dict[str, Any]:
    """Generate + sign a client certificate.

    Admin-only and localhost-only (see `require_admin_local`): only the admin
    certificate, connecting from a loopback address, may call this. Returns
    the certificate, its **private key**, and the CA cert (all PEM), so the
    bundle can authenticate to the HTTPS listener directly. With
    `authorize: true`, the CN is also added to `api.allowed_clients` and
    persisted (so removing it later revokes access) — note an empty allowlist
    means "any CA-signed cert", so authorizing the first CN restricts access
    to only that identity.
    """
    state = request.app.state
    config: AppConfig = state.config
    if body.cn == config.api.admin_cn:
        raise HTTPException(
            400, f"cannot issue another admin certificate (cn '{body.cn}')"
        )
    # SANs count as full identities during authorization (see
    # `security.cert_identities`), so an admin or allowlisted name smuggled
    # into a SAN would grant that identity to a different key. Refuse it.
    smuggled = sorted(
        san
        for san in body.sans
        if san == config.api.admin_cn or san in config.api.allowed_clients
    )
    if smuggled:
        raise HTTPException(
            400, "SAN(s) would grant an existing identity: " + ", ".join(smuggled)
        )
    # The CA (cert + key) that signs client certs lives in system.pki.
    pki_dir = pathlib.Path(config.system.pki)
    ca_cert_path = pki_dir / "cacert.pem"
    ca_key_path = pki_dir / "cacert.key"
    if not (ca_cert_path.exists() and ca_key_path.exists()):
        raise HTTPException(
            400,
            "certificate issuance requires the CA (cacert.pem + cacert.key) in "
            f"system.pki ({pki_dir})",
        )
    try:
        ca_cert_pem = ca_cert_path.read_bytes()
        ca_key_pem = ca_key_path.read_bytes()
    except OSError as exc:
        raise HTTPException(500, f"cannot read CA material: {exc}")
    try:
        cert_pem, key_pem = ca.issue_client_cert(
            ca_cert_pem, ca_key_pem, body.cn, body.sans, body.days
        )
    except ca.CertIssueError as exc:
        raise HTTPException(400, str(exc))

    if body.authorize:
        with state.config_lock:
            current: AppConfig = state.config  # re-read under the lock
            if body.cn not in current.api.allowed_clients:
                updated = current.model_copy(deep=True)
                updated.api.allowed_clients.append(body.cn)
                persist_config(state, updated)

    # Audit trail: a new key can now authenticate to this API.
    logger.info(
        "issued client certificate cn=%s sans=%s days=%d authorized=%s",
        body.cn, body.sans, body.days, body.authorize,
    )
    return {
        "cn": body.cn,
        "cert": cert_pem,
        "key": key_pem,
        "ca": ca_cert_pem.decode(),
        "authorized": body.authorize,
    }
