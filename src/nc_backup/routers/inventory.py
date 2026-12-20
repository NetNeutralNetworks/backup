"""What is backed up: the effective inventory, and each cluster's protection
decisions.
"""

from __future__ import annotations

from dataclasses import asdict
from typing import Any

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel

from ..auth.rbac import Permission
from ..auth.security import require_perm
from ..config import (
    CloudStackZone,
    Hypervisor,
    Vm,
)
from ..virtual_infrastructure.inventory import zone_hosts
from .common import (
    VmUuidFilter,
    cluster_or_404,
    dump,
    effective,
)


router = APIRouter(
    prefix="/api/v1",
    tags=["inventory"],
    dependencies=[Depends(require_perm(Permission.ALL_READ))],
)


class BackedUpCluster(BaseModel):
    """A cluster as it is backed up: see `GET /inventory`."""

    name: str
    cloudstack: CloudStackZone | None
    hypervisors: list[Hypervisor]
    vms: list[Vm]
    protected: int  # its protected VMs, counted also when `vms` is left out


class InventoryList(BaseModel):
    clusters: list[BackedUpCluster]


class InventoryVm(BaseModel):
    """A VM picked by hand or seen on the cluster, and whether it is backed up."""

    uuid: str
    name: str | None
    state: str | None
    hypervisor: str | None  # the host it was seen on
    account: str | None  # CloudStack
    project: str | None  # CloudStack
    status: str  # protected | excluded | unprotected
    rule: str | None  # the rule that decided the status or the settings
    listed: bool  # picked by hand: in the cluster's `vms`
    settings: Vm | None  # effective, when protected
    sources: dict[str, str]  # setting -> default | rule | vm; absent: built in
    last_backup_at: str | None
    last_backup_status: str | None


class InventoryHost(BaseModel):
    """A CloudStack host and the hypervisor entry it is reached with."""

    name: str
    ip: str | None
    state: str | None
    resource_state: str | None
    hypervisor: Hypervisor | None
    error: str | None  # why it can't be reached as CloudStack names it


class ClusterInventory(BaseModel):
    vms: list[InventoryVm]
    hosts: list[InventoryHost]  # of a CloudStack zone
    as_of: str | None
    errors: list[str]


@router.get("/inventory", response_model=InventoryList)
def list_inventory(request: Request, vms: bool = True) -> dict[str, Any]:
    """The clusters as they are backed up: each with the hypervisors it is
    reached on (a CloudStack zone's hosts filled in) and every protected VM,
    picked by hand or by a rule, with its effective settings. `?vms=false`
    leaves the VMs out and only counts them."""
    return {
        "clusters": [
            {
                "name": c.name,
                "cloudstack": c.cloudstack,
                "hypervisors": c.hypervisors,
                "vms": c.vms if vms else [],
                "protected": len(c.vms),
            }
            for c in effective(request.app.state).clusters
        ]
    }


@router.get("/clusters/{cluster}/inventory", response_model=ClusterInventory)
async def cluster_inventory(
    request: Request, cluster: str, refresh: bool = False, uuid: VmUuidFilter = None
) -> Any:
    """Every VM picked by hand or seen on the cluster: whether it is backed
    up, which rule decided that, and its effective settings with where each
    comes from. A CloudStack zone's hosts are listed too.

    Served from the last read. `?refresh=true` reads CloudStack or the
    cluster's hypervisors first, as does a cluster never read. `?uuid=` keeps
    the one VM.
    """
    state = request.app.state
    _, c = cluster_or_404(state, cluster)
    inventory = state.inventory
    if refresh or inventory.seen(c) is None:
        await inventory.refresh(only=cluster, missing=not refresh)
        _, c = cluster_or_404(state, cluster)
    seen = inventory.seen(c)
    store = state.metrics()
    last = {r["uuid"]: r for r in store.vm_state(cluster)} if store else {}
    vms = [
        {
            **asdict(item.candidate),
            "status": item.status,
            "rule": item.rule,
            "listed": item.listed,
            "settings": dump(item.vm) if item.vm else None,
            "sources": item.sources,
            "last_backup_at": last.get(item.candidate.uuid, {}).get("last_backup_at"),
            "last_backup_status": last.get(item.candidate.uuid, {}).get(
                "last_backup_status"
            ),
        }
        for item in inventory.resolved(c)
        if uuid in (None, item.candidate.uuid)
    ]
    hosts = [
        {**h.host.model_dump(), "hypervisor": h.hypervisor, "error": h.error}
        for h in zone_hosts(c, seen)
    ]
    return {
        "vms": sorted(vms, key=lambda v: ((v["name"] or "").lower(), v["uuid"])),
        "hosts": hosts,
        "as_of": seen.as_of if seen else None,
        "errors": list(seen.errors) if seen else [],
    }
