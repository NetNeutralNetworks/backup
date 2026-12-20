"""Domains found on a cluster's hypervisors, and the backup engine a domain
takes.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel

from ..auth.rbac import Permission
from ..auth.security import require_perm
from .errors import errors
from .common import (
    VmUuid,
    all_vm_uuids,
    cluster_or_404,
    domain_engine,
    effective,
    reached_cluster_or_404,
)


router = APIRouter(
    prefix="/api/v1",
    tags=["discovery"],
    dependencies=[Depends(require_perm(Permission.ALL_READ))],
)

# Cluster/hypervisor/VM mutations all edit the inventory.
_INVENTORY = [Depends(require_perm(Permission.INVENTORY_WRITE))]


class CloudStackRef(BaseModel):
    """The CloudStack VM a domain is: its id is the domain UUID."""

    server: str
    name: str  # as the CloudStack UI lists it
    display_name: str | None


class DiscoveredDomain(BaseModel):
    uuid: str
    name: str | None  # libvirt domain name
    state: str | None
    hypervisor: str | None
    configured: bool
    last_backup_at: str | None
    last_backup_status: str | None
    last_backup_level: str | None
    last_backup_job_id: str | None
    last_backup_ok_at: str | None  # last succeeded/skipped backup
    cloudstack: CloudStackRef | None = None


class DiscoverList(BaseModel):
    domains: list[DiscoveredDomain]
    as_of: str | None
    errors: list[str]


class DomainEngine(BaseModel):
    engine: str | None  # rbd | virtnbd; None when the domain can't be asked
    problem: str | None


@router.get("/clusters/{cluster}/discover", response_model=DiscoverList)
async def list_cluster_discovered_vms(
    request: Request, cluster: str, refresh: bool = False
) -> Any:
    """The cluster's VMs from the persisted discovery read-model (`vm_state`).

    Served instantly from the last-known snapshot (survives a restart) with its
    `as_of` timestamp; each domain is flagged `configured` when its uuid is a VM
    in any cluster, and carries the CloudStack VM of its uuid, if any. A KVM
    cluster leaves out the domains CloudStack runs, unless picked by hand in it.
    `?refresh=true` forces a live `virsh` fan-out and a CloudStack read first and
    updates the snapshot. A cold snapshot is computed inline on first read.
    """
    state = request.app.state
    _, c = cluster_or_404(state, cluster)
    errors: list[str] = []
    if refresh:
        errors = await state.discovery_cache.refresh_cluster(cluster)
    snapshot = await state.discovery_cache.get(cluster)
    infra = await state.virtual_infrastructure.all(refresh=refresh)
    picked = {vm.uuid for vm in c.vms}
    cloud = set() if c.cloudstack else {u for s in infra for u in s.domains} - picked
    errors += [f"{s.server}: {s.error}" for s in infra if s.error]
    known = {
        vm.id: {"server": s.server, "name": vm.name, "display_name": vm.display_name}
        for s in infra
        for vm in s.vms
    }
    configured = all_vm_uuids(effective(state).clusters)
    fields = tuple(DiscoveredDomain.model_fields)
    return {
        "domains": [
            {
                **{k: r.get(k) for k in fields},
                "configured": r["uuid"] in configured,
                "cloudstack": known.get(r["uuid"]),
            }
            for r in snapshot["domains"]
            if r["uuid"] not in cloud
        ],
        "as_of": snapshot["as_of"],
        "errors": errors,
    }


@router.get(
    "/clusters/{cluster}/domains/{uuid}/engine",
    response_model=DomainEngine,
    dependencies=_INVENTORY,
    responses=errors(409),
)
def get_domain_engine(request: Request, cluster: str, uuid: VmUuid) -> Any:
    """Which engine would back up a domain on this cluster, configured or
    not, and why it would not be backed up (e.g. Ceph RBD and file disks)."""
    state = request.app.state
    c = reached_cluster_or_404(state, cluster)
    engine, problem = domain_engine(state, c, uuid)
    return {"engine": engine, "problem": problem}
