"""Hypervisor CRUD within a cluster, and a hypervisor's storage pools and
networks.
"""

from __future__ import annotations

import datetime
import logging
from dataclasses import asdict
from http import HTTPStatus
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from ..auth.rbac import Permission
from ..auth.security import CallerIdentity, require_perm, resolve_identity
from ..config import (
    Hypervisor,
    qemu_ssh_dir,
)
from ..hypervisor import discovery, hostkeys, nics
from ..virtual_infrastructure.inventory import host_pools
from .errors import errors
from .common import (
    child_or_404,
    cluster_or_404,
    dump,
    index_by,
    reached_cluster_or_404,
    cluster_write,
    with_cluster,
    require_body_matches,
)


logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/api/v1",
    tags=["hypervisors"],
    dependencies=[Depends(require_perm(Permission.ALL_READ))],
)

# Cluster/hypervisor/VM mutations all edit the inventory.
_INVENTORY = [Depends(require_perm(Permission.INVENTORY_WRITE))]


class HypervisorList(BaseModel):
    hypervisors: list[Hypervisor]


class HostkeyScan(BaseModel):
    """Host-key scan triggered by adding/re-pointing an ssh hypervisor."""

    trusted: list[hostkeys.HostKey]
    pending: list[hostkeys.PendingEntry]
    error: str | None = None


class HypervisorHostkeys(Hypervisor):
    """Hypervisor plus its scan summary (null for non-ssh URIs / no rescan)."""

    hostkeys: HostkeyScan | None = None


class PoolList(BaseModel):
    pools: list[discovery.StoragePool]


class HostNetworkList(BaseModel):
    networks: list[nics.HostNetwork]


def _scan_hostkeys(state: Any, hv: Hypervisor) -> dict[str, Any] | None:
    """Scan a just-added/changed hypervisor's SSH host keys (best-effort).

    Nothing is trusted here — new keys land in the pending store, and the
    returned summary tells the caller which fingerprints await confirmation
    (POST /api/v1/hostkeys/confirm). Returns None for non-ssh URIs; a scan
    failure is reported in the summary, never fails the CRUD operation.
    """
    if not hostkeys.ssh_hosts(hv):
        return None
    cfg = state.config
    try:
        results = hostkeys.scan(
            [hv],
            qemu_ssh_dir(),
            keyscan_command=cfg.config.runner.keyscan_command,
            timeout=cfg.config.runner.discovery_timeout,
            now=datetime.datetime.now(datetime.UTC).isoformat(timespec="seconds"),
        )
    except Exception as exc:  # never let a trust-scan break config CRUD
        logger.warning("hostkeys: scan of new hypervisor '%s' failed: %s", hv.name, exc)
        return {"trusted": [], "pending": [], "error": str(exc)}
    errors = [f"{r.host}: {r.error}" for r in results if r.error]
    return {
        "trusted": [asdict(k) for r in results for k in r.trusted],
        "pending": [asdict(p) for r in results for p in r.pending],
        "error": "; ".join(errors) or None,
    }


@router.get("/clusters/{cluster}/hypervisors", response_model=HypervisorList)
def list_hypervisors(request: Request, cluster: str) -> dict[str, Any]:
    """List a cluster's hypervisors."""
    hvs = cluster_or_404(request.app.state, cluster)[1].hypervisors
    return {"hypervisors": [dump(h) for h in hvs]}


@router.post(
    "/clusters/{cluster}/hypervisors",
    response_model=HypervisorHostkeys,
    status_code=HTTPStatus.CREATED,
    dependencies=_INVENTORY,
    responses=errors(400, 409),
)
def add_hypervisor(
    request: Request,
    cluster: str,
    hypervisor: Hypervisor,
    ident: CallerIdentity = Depends(resolve_identity),
) -> Any:
    """Add a hypervisor to a cluster; 409 if the name exists.

    The new host's SSH keys are scanned immediately; the response's
    `hostkeys.pending` fingerprints (if any) must be confirmed via
    POST /api/v1/hostkeys/confirm before the host can be reached.
    """
    state = request.app.state
    with cluster_write(
        state, ident, "inventory.hypervisor.add", f"{cluster}/{hypervisor.name}"
    ) as save:
        idx, c = cluster_or_404(state, cluster)
        if index_by(c.hypervisors, "name", hypervisor.name) >= 0:
            raise HTTPException(
                409, f"hypervisor '{hypervisor.name}' already exists in '{cluster}'"
            )
        save(
            with_cluster(
                state,
                idx,
                c.model_copy(update={"hypervisors": [*c.hypervisors, hypervisor]}),
            )
        )
    # Outside the lock: a keyscan is network I/O and must not block config writes.
    return {**dump(hypervisor), "hostkeys": _scan_hostkeys(state, hypervisor)}


@router.delete(
    "/clusters/{cluster}/hypervisors/{hypervisor}",
    status_code=HTTPStatus.NO_CONTENT,
    dependencies=_INVENTORY,
    responses=errors(400, 409),
)
def delete_hypervisor(
    request: Request,
    cluster: str,
    hypervisor: str,
    ident: CallerIdentity = Depends(resolve_identity),
) -> None:
    """Delete a hypervisor from a cluster; 404 if unknown."""
    state = request.app.state
    with cluster_write(
        state, ident, "inventory.hypervisor.delete", f"{cluster}/{hypervisor}"
    ) as save:
        idx, c = cluster_or_404(state, cluster)
        j, _ = child_or_404(c.hypervisors, "name", hypervisor, "hypervisor", cluster)
        hvs = [h for k, h in enumerate(c.hypervisors) if k != j]
        save(with_cluster(state, idx, c.model_copy(update={"hypervisors": hvs})))


@router.get("/clusters/{cluster}/hypervisors/{hypervisor}", response_model=Hypervisor)
def get_hypervisor(request: Request, cluster: str, hypervisor: str) -> Hypervisor:
    """Get one hypervisor in a cluster; 404 if unknown."""
    _, c = cluster_or_404(request.app.state, cluster)
    return dump(
        child_or_404(c.hypervisors, "name", hypervisor, "hypervisor", cluster)[1]
    )


@router.put(
    "/clusters/{cluster}/hypervisors/{hypervisor}",
    response_model=HypervisorHostkeys,
    dependencies=_INVENTORY,
    responses=errors(400, 409),
)
def put_hypervisor(
    request: Request,
    cluster: str,
    hypervisor: str,
    body: Hypervisor,
    ident: CallerIdentity = Depends(resolve_identity),
) -> Any:
    """Replace a hypervisor (body name must match the URL).

    When the replacement changes where the host is reached (fqdn/uri), its SSH
    keys are re-scanned — see `add_hypervisor` for the `hostkeys` field.
    """
    require_body_matches(body.name, hypervisor, "hypervisor name")
    state = request.app.state
    with cluster_write(
        state, ident, "inventory.hypervisor.update", f"{cluster}/{hypervisor}"
    ) as save:
        idx, c = cluster_or_404(state, cluster)
        j, old = child_or_404(c.hypervisors, "name", hypervisor, "hypervisor", cluster)
        hvs = list(c.hypervisors)
        hvs[j] = body
        save(with_cluster(state, idx, c.model_copy(update={"hypervisors": hvs})))
    rescan = body.fqdn != old.fqdn or body.uri != old.uri
    return {**dump(body), "hostkeys": _scan_hostkeys(state, body) if rescan else None}


@router.get(
    "/clusters/{cluster}/hypervisors/{hypervisor}/pools",
    response_model=PoolList,
    dependencies=[Depends(require_perm(Permission.RESTORE_RUN))],
    responses=errors(400, 409, 502),
)
async def list_hypervisor_pools(
    request: Request,
    cluster: str,
    hypervisor: str,
    kind: Literal["file", "rbd"] = "file",
) -> dict[str, Any]:
    """Storage pools on a hypervisor a restore can target.

    `kind=file`: the dir/fs/netfs pools, for a chain of qcow2/file disks.
    `kind=rbd`: the Ceph RBD pools, for a Ceph RBD chain; `path` is the Ceph
    pool. These are the valid `pool` choices for a restore onto this host.

    A KVM cluster's host is asked for its libvirt pools. A zone's host gets the
    pools CloudStack last listed for it (zone, cluster and host scope): `name`
    is the pool's id, which is the libvirt pool's name, `title` its CloudStack
    name and `path` as CloudStack has it.
    """
    state = request.app.state
    c = reached_cluster_or_404(state, cluster)
    _, hv = child_or_404(c.hypervisors, "name", hypervisor, "hypervisor", cluster)
    if (zone := c.cloudstack) is not None:
        servers = state.config.virtual_infrastructure
        server = next((s for s in servers if s.name == zone.server), None)
        snap = await state.virtual_infrastructure.get(server) if server else None
        if snap is None or snap.as_of is None:
            why = snap.error if snap else "unknown server"
            raise HTTPException(
                HTTPStatus.BAD_GATEWAY,
                f"CloudStack server '{zone.server}' is not read: {why}",
            )
        return {
            "pools": [asdict(p) for p in host_pools(snap, zone.zone, hv.name, kind)]
        }
    pools = await state.jobs.list_pools(hv, kind)
    return {"pools": [asdict(p) for p in pools]}


@router.get(
    "/clusters/{cluster}/hypervisors/{hypervisor}/networks",
    response_model=HostNetworkList,
    dependencies=[Depends(require_perm(Permission.RESTORE_RUN))],
    responses=errors(502),
)
async def list_hypervisor_networks(
    request: Request, cluster: str, hypervisor: str
) -> dict[str, Any]:
    """What a VM defined on a KVM cluster's host can connect its NICs to: the
    host's libvirt networks and, where commands can be run on it, its bridges.
    These are the valid `network` and `bridge` choices of a restore's `nics`."""
    state = request.app.state
    c = reached_cluster_or_404(state, cluster)
    _, hv = child_or_404(c.hypervisors, "name", hypervisor, "hypervisor", cluster)
    try:
        return {"networks": await state.jobs.host_networks(hv)}
    except (RuntimeError, OSError) as exc:
        raise HTTPException(HTTPStatus.BAD_GATEWAY, str(exc))
