"""SSH host-key trust: scan hypervisors, review fingerprints, confirm/reject.

Scanning stages fingerprints for review but trusts nothing (`hostkey.scan`);
**confirming or rejecting a key is a trust decision and requires
`hostkey.trust`** (admin-tier). See `nc_backup.hostkeys`.
"""

from __future__ import annotations

import asyncio
import datetime
from dataclasses import asdict
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from .. import hostkeys
from ..config import Hypervisor
from ..rbac import Permission
from ..security import CallerIdentity, require_perm
from .common import audit, child_or_404, cluster_or_404

router = APIRouter(
    prefix="/api/v1", dependencies=[Depends(require_perm(Permission.ALL_READ))]
)


class ScanRequest(BaseModel):
    cluster: str | None = None  # limit to one cluster
    hypervisor: str | None = None  # limit to one hypervisor (requires cluster)


class SelectRequest(BaseModel):
    """Selects pending entries: exactly one of the three."""

    fingerprints: list[str] | None = None
    host: str | None = None
    all: bool = False


def _selection(body: SelectRequest) -> dict[str, Any]:
    given = [
        body.fingerprints is not None,
        body.host is not None,
        body.all,
    ]
    if sum(given) != 1:
        raise HTTPException(
            422, "select exactly one of 'fingerprints', 'host' or 'all'"
        )
    return {
        "fingerprints": body.fingerprints,
        "host": body.host,
        "select_all": body.all,
    }


@router.get("/hostkeys")
def list_trusted(request: Request) -> Any:
    """Host keys currently trusted (known_hosts), without the key blobs."""
    ssh_dir = request.app.state.config.config.system.qemu_ssh
    return [
        {"host": k.host, "key_type": k.key_type, "fingerprint": k.fingerprint}
        for k in hostkeys.list_trusted(ssh_dir)
    ]


@router.post("/hostkeys/confirm")
def confirm(
    request: Request,
    body: SelectRequest,
    ident: CallerIdentity = Depends(require_perm(Permission.HOSTKEY_TRUST)),
) -> Any:
    """Trust selected pending keys: write them to known_hosts."""
    ssh_dir = request.app.state.config.config.system.qemu_ssh
    try:
        confirmed = hostkeys.confirm(ssh_dir, **_selection(body))
    except ValueError as exc:
        raise HTTPException(404, str(exc))
    except OSError as exc:
        raise HTTPException(500, f"could not write known_hosts: {exc}")
    audit(
        request.app.state,
        ident,
        "hostkey.confirm",
        detail=", ".join(e.fingerprint for e in confirmed),
    )
    return {
        "confirmed": [asdict(e) for e in confirmed],
        "remaining_pending": len(hostkeys.list_pending(ssh_dir)),
    }


@router.get("/hostkeys/pending")
def list_pending(request: Request) -> Any:
    """Scanned keys awaiting review; `status: changed` = possible MITM."""
    ssh_dir = request.app.state.config.config.system.qemu_ssh
    return [asdict(e) for e in hostkeys.list_pending(ssh_dir)]


@router.post("/hostkeys/reject")
def reject(
    request: Request,
    body: SelectRequest,
    ident: CallerIdentity = Depends(require_perm(Permission.HOSTKEY_TRUST)),
) -> Any:
    """Drop selected pending keys without trusting them."""
    ssh_dir = request.app.state.config.config.system.qemu_ssh
    try:
        rejected = hostkeys.reject(ssh_dir, **_selection(body))
    except ValueError as exc:
        raise HTTPException(404, str(exc))
    except OSError as exc:
        raise HTTPException(500, f"could not update the pending store: {exc}")
    audit(
        request.app.state,
        ident,
        "hostkey.reject",
        detail=", ".join(e.fingerprint for e in rejected),
    )
    return {
        "rejected": [asdict(e) for e in rejected],
        "remaining_pending": len(hostkeys.list_pending(ssh_dir)),
    }


@router.post(
    "/hostkeys/scan",
    dependencies=[Depends(require_perm(Permission.HOSTKEY_SCAN))],
)
async def scan(request: Request, body: ScanRequest | None = None) -> Any:
    """Scan hypervisors' SSH host keys and stage unknown ones for review.

    Body narrows the sweep to a cluster or single hypervisor; no body scans
    every hypervisor in every cluster. Nothing is trusted by this call —
    confirm the returned fingerprints via POST /api/v1/hostkeys/confirm.
    """
    state = request.app.state
    body = body or ScanRequest()
    if body.hypervisor is not None and body.cluster is None:
        raise HTTPException(422, "'hypervisor' requires 'cluster'")
    hvs: list[Hypervisor] = []
    if body.cluster is not None:
        _, c = cluster_or_404(state, body.cluster)
        if body.hypervisor is not None:
            hvs = [
                child_or_404(
                    c.hypervisors, "name", body.hypervisor, "hypervisor", body.cluster
                )[1]
            ]
        else:
            hvs = list(c.hypervisors)
    else:
        hvs = [h for c in state.config.clusters for h in c.hypervisors]
    cfg = state.config
    results = await asyncio.to_thread(
        hostkeys.scan,
        hvs,
        cfg.config.system.qemu_ssh,
        keyscan_command=cfg.config.runner.keyscan_command,
        timeout=cfg.config.runner.discovery_timeout,
        now=datetime.datetime.now(datetime.UTC).isoformat(timespec="seconds"),
    )
    pending = [p for r in results for p in r.pending]
    return {
        "results": [asdict(r) for r in results],
        "pending_total": len(pending),
        "changed_total": sum(1 for p in pending if p.status == "changed"),
    }
