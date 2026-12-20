"""SSH host-key trust: scan hypervisors, review fingerprints, confirm/reject.

Scanning stages fingerprints for review but trusts nothing (`hostkey.scan`);
**confirming or rejecting a key is a trust decision and requires
`hostkey.trust`** (admin-tier). See `nc_backup.hypervisor.hostkeys`.
"""

from __future__ import annotations

import asyncio
import datetime
import enum
from dataclasses import asdict
from http import HTTPStatus
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from ..auth.rbac import Permission
from ..auth.security import CallerIdentity, require_perm
from ..config import Hypervisor, qemu_ssh_dir
from ..hypervisor import clientkey, hostkeys
from .errors import errors
from .common import RequestModel, audit, child_or_404, reached_cluster_or_404, effective

router = APIRouter(
    prefix="/api/v1",
    tags=["hostkeys"],
    dependencies=[Depends(require_perm(Permission.ALL_READ))],
)


class ScanRequest(RequestModel):
    cluster: str | None = None  # limit to one cluster
    hypervisor: str | None = None  # limit to one hypervisor (requires cluster)


class SelectRequest(RequestModel):
    """Selects pending entries: exactly one of the three."""

    fingerprints: list[str] | None = None  # specific pending fingerprints
    host: str | None = None  # every pending key for this host
    all: bool = False  # every pending key


class HostkeyAction(str, enum.Enum):
    confirm = "confirm"  # trust the selected pending keys (write known_hosts)
    reject = "reject"  # drop the selected pending keys without trusting them


class TrustedKey(BaseModel):
    """known_hosts entry, key blob omitted."""

    host: str
    key_type: str
    fingerprint: str


class TrustedList(BaseModel):
    hostkeys: list[TrustedKey]


class PendingList(BaseModel):
    pending: list[hostkeys.PendingEntry]


class ClientKey(BaseModel):
    """Both None when no key is there."""

    public_key: str | None  # OpenSSH line for the hypervisors' authorized_keys
    fingerprint: str | None


class ScanReport(BaseModel):
    results: list[hostkeys.ScanResult]
    pending_total: int
    changed_total: int  # `status: changed` entries staged by this sweep


class ConfirmResult(BaseModel):
    confirmed: list[hostkeys.PendingEntry]
    remaining_pending: int


class RejectResult(BaseModel):
    rejected: list[hostkeys.PendingEntry]
    remaining_pending: int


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


@router.get("/hostkeys", response_model=TrustedList)
def list_trusted() -> Any:
    """Host keys currently trusted (known_hosts), without the key blobs."""
    ssh_dir = qemu_ssh_dir()
    return {
        "hostkeys": [
            {"host": k.host, "key_type": k.key_type, "fingerprint": k.fingerprint}
            for k in hostkeys.list_trusted(ssh_dir)
        ]
    }


@router.get("/ssh-key", response_model=ClientKey)
def client_key() -> Any:
    """Public half of the key nc-backup logs in to hypervisors with."""
    try:
        found = clientkey.public_key(qemu_ssh_dir())
    except (ValueError, OSError) as exc:
        raise HTTPException(HTTPStatus.INTERNAL_SERVER_ERROR, str(exc))
    line, fp = found or (None, None)
    return {"public_key": line, "fingerprint": fp}


@router.get("/hostkeys/pending", response_model=PendingList)
def list_pending() -> Any:
    """Scanned keys awaiting review; `status: changed` = possible MITM."""
    ssh_dir = qemu_ssh_dir()
    return {"pending": [asdict(e) for e in hostkeys.list_pending(ssh_dir)]}


@router.post(
    "/hostkeys/scan",
    response_model=ScanReport,
    dependencies=[Depends(require_perm(Permission.HOSTKEY_SCAN))],
    responses=errors(404),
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
        raise HTTPException(
            HTTPStatus.UNPROCESSABLE_ENTITY, "'hypervisor' requires 'cluster'"
        )
    hvs: list[Hypervisor] = []
    if body.cluster is not None:
        c = reached_cluster_or_404(state, body.cluster)
        if body.hypervisor is not None:
            hvs = [
                child_or_404(
                    c.hypervisors, "name", body.hypervisor, "hypervisor", body.cluster
                )[1]
            ]
        else:
            hvs = list(c.hypervisors)
    else:
        hvs = [h for c in effective(state).clusters for h in c.hypervisors]
    cfg = state.config
    results = await asyncio.to_thread(
        hostkeys.scan,
        hvs,
        qemu_ssh_dir(),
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


def _resolve_pending(
    request: Request,
    action: HostkeyAction,
    body: SelectRequest,
    ident: CallerIdentity,
) -> Any:
    """Confirm (trust) or reject selected pending host keys.

    Select the entries via the body: exactly one of `fingerprints`, `host` or
    `all`. Both actions need `hostkey.trust`."""
    ssh_dir = qemu_ssh_dir()
    op = hostkeys.confirm if action is HostkeyAction.confirm else hostkeys.reject
    try:
        entries = op(ssh_dir, **_selection(body))
    except ValueError as exc:
        raise HTTPException(HTTPStatus.NOT_FOUND, str(exc))
    except OSError as exc:
        what = (
            "write known_hosts"
            if action is HostkeyAction.confirm
            else "update the pending store"
        )
        raise HTTPException(
            HTTPStatus.INTERNAL_SERVER_ERROR, f"could not {what}: {exc}"
        )
    audit(
        request.app.state,
        ident,
        f"hostkey.{action.value}",
        detail=", ".join(e.fingerprint for e in entries),
    )
    result_key = "confirmed" if action is HostkeyAction.confirm else "rejected"
    return {
        result_key: [asdict(e) for e in entries],
        "remaining_pending": len(hostkeys.list_pending(ssh_dir)),
    }


@router.post("/hostkeys/confirm", response_model=ConfirmResult, responses=errors(404))
def confirm_pending(
    request: Request,
    body: SelectRequest,
    ident: CallerIdentity = Depends(require_perm(Permission.HOSTKEY_TRUST)),
) -> Any:
    """Trust selected pending host keys (writes known_hosts).

    Select via the body: exactly one of `fingerprints`, `host` or `all`."""
    return _resolve_pending(request, HostkeyAction.confirm, body, ident)


@router.post("/hostkeys/reject", response_model=RejectResult, responses=errors(404))
def reject_pending(
    request: Request,
    body: SelectRequest,
    ident: CallerIdentity = Depends(require_perm(Permission.HOSTKEY_TRUST)),
) -> Any:
    """Drop selected pending host keys without trusting them.

    Same body selection as confirm; both actions need `hostkey.trust`."""
    return _resolve_pending(request, HostkeyAction.reject, body, ident)
