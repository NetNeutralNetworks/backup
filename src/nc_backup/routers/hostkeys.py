"""SSH host-key trust: scan hypervisors, review fingerprints, confirm/reject.

Read/scan is open to any authorized client; **confirming or rejecting a key is
a trust decision and requires the admin certificate** (`require_admin` — no
loopback requirement, so the management UI's admin bundle works remotely).
The scan itself never trusts anything; see `nc_backup.hostkeys`.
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
from ..security import require_admin
from .common import child_or_404, cluster_or_404

router = APIRouter(prefix="/api/v1")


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


@router.get("/hostkeys/pending")
def list_pending(request: Request) -> Any:
    """Scanned keys awaiting review; `status: changed` = possible MITM."""
    ssh_dir = request.app.state.config.config.system.qemu_ssh
    return [asdict(e) for e in hostkeys.list_pending(ssh_dir)]


@router.post("/hostkeys/scan")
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


@router.post("/hostkeys/confirm", dependencies=[Depends(require_admin)])
def confirm(request: Request, body: SelectRequest) -> Any:
    """Trust selected pending keys (admin only): write them to known_hosts."""
    ssh_dir = request.app.state.config.config.system.qemu_ssh
    try:
        confirmed = hostkeys.confirm(ssh_dir, **_selection(body))
    except ValueError as exc:
        raise HTTPException(404, str(exc))
    except OSError as exc:
        raise HTTPException(500, f"could not write known_hosts: {exc}")
    return {
        "confirmed": [asdict(e) for e in confirmed],
        "remaining_pending": len(hostkeys.list_pending(ssh_dir)),
    }


@router.post("/hostkeys/reject", dependencies=[Depends(require_admin)])
def reject(request: Request, body: SelectRequest) -> Any:
    """Drop selected pending keys without trusting them (admin only)."""
    ssh_dir = request.app.state.config.config.system.qemu_ssh
    try:
        rejected = hostkeys.reject(ssh_dir, **_selection(body))
    except ValueError as exc:
        raise HTTPException(404, str(exc))
    except OSError as exc:
        raise HTTPException(500, f"could not update the pending store: {exc}")
    return {
        "rejected": [asdict(e) for e in rejected],
        "remaining_pending": len(hostkeys.list_pending(ssh_dir)),
    }
