"""Protected VMs with their effective settings and state, and VM CRUD within a
cluster.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import uuid as uuidlib
from collections import Counter
from http import HTTPStatus
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel

from ..auth.rbac import Permission
from ..auth.security import CallerIdentity, require_perm, resolve_identity
from ..config import (
    Vm,
    qemu_ssh_dir,
    qemu_tls_dir,
)
from ..hypervisor import discovery
from ..repository import catalog
from .common import (
    catalog_write,
    VmUuid,
    VmUuidFilter,
    all_vm_uuids,
    audit,
    child_or_404,
    cluster_or_404,
    disk_engine,
    dump,
    effective,
    find_vm,
    orphan_vm_backups,
    reached_cluster_or_404,
    replace_cluster,
    require_backupable,
    require_body_matches,
    vm_or_404,
)


logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/api/v1",
    tags=["clusters"],
    dependencies=[Depends(require_perm(Permission.ALL_READ))],
)

# Cluster/hypervisor/VM mutations all edit the inventory.
_INVENTORY = [Depends(require_perm(Permission.INVENTORY_WRITE))]


class VmList(BaseModel):
    vms: list[Vm]


class VmLocation(BaseModel):
    cluster: str
    hypervisor: str
    name: str  # current libvirt domain name on that host
    state: str  # e.g. "running", "shut off"
    engine: str | None = None  # rbd | virtnbd, from the VM's disks
    problem: str | None = None  # why the VM is not backed up as it is


class VmRow(Vm):
    """A protected VM: its effective settings and what was last seen of it."""

    cluster: str
    state: str | None
    hypervisor: str | None
    last_backup_at: str | None
    last_backup_status: str | None
    last_backup_ok_at: str | None  # last succeeded/skipped backup
    next_run: str | None


class VmPage(BaseModel):
    total: int  # VMs that match, on every page
    vms: list[VmRow]


class VmNames(BaseModel):
    names: dict[str, str]  # uuid → name; a VM with no name known is left out


_SEEN = (
    "state",
    "hypervisor",
    "last_backup_at",
    "last_backup_status",
    "last_backup_ok_at",
)


_MAX_PAGE = 5000  # the gateway merges servers' first pages into one
_MAX_NAMES = 200


@router.get("/vms/names", response_model=VmNames)
def vm_names(
    request: Request,
    uuid: Annotated[list[uuidlib.UUID], Query(max_length=_MAX_NAMES)],
) -> dict[str, Any]:
    """The names of the VMs asked for (at most 200): as protected, else as
    last backed up, for one that is gone from the config."""
    state = request.app.state
    cfg = effective(state)
    known = {vm.uuid: vm.name for c in cfg.clusters for vm in c.vms}
    names = {}
    for wanted in map(str, uuid):
        name = known.get(wanted)
        if wanted not in known:
            for repo in cfg.repositories.repositories:
                name = name or (catalog.read_meta(repo.dir, wanted) or {}).get("name")
        if isinstance(name, str) and name:
            names[wanted] = name
    return {"names": names}


@router.get("/vms", response_model=VmPage)
async def list_protected_vms(
    request: Request,
    q: Annotated[str, Query(max_length=200)] = "",
    cluster: Annotated[str | None, Query(max_length=200)] = None,
    uuid: VmUuidFilter = None,
    limit: Annotated[int, Query(ge=1, le=_MAX_PAGE)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> dict[str, Any]:
    """The protected VMs by name, a page at a time, each with its effective
    settings, its last-seen state and backup, and its next scheduled run.
    Nothing is read from a hypervisor, but for a cluster never looked at.
    `q` keeps the VMs whose name, UUID or cluster contains it; `cluster`
    those of one cluster; `uuid` the one VM."""
    state = request.app.state
    needle = q.strip().casefold()
    found = sorted(
        (
            (c.name, vm)
            for c in effective(state).clusters
            if cluster in (None, c.name)
            for vm in c.vms
            if uuid in (None, vm.uuid)
            and needle in f"{vm.name or ''} {vm.uuid} {c.name}".casefold()
        ),
        key=lambda f: ((f[1].name or f[1].uuid).casefold(), f[1].uuid),
    )
    page = found[offset : offset + limit]
    store = state.metrics()

    def last_seen() -> dict[str, dict[str, Any]]:
        rows = store.vm_state(uuids=[vm.uuid for _, vm in page]) if store else []
        return {r["uuid"]: r for r in rows}

    seen = last_seen()
    # A cluster never looked at is read once, when its VMs are first listed.
    cold = {name for name, vm in page if vm.uuid not in seen} if store else ()
    for name in cold:
        await state.discovery_cache.get(name)
    if cold:
        seen = last_seen()
    next_runs = state.scheduler.next_runs() if state.scheduler is not None else {}
    return {
        "total": len(found),
        "vms": [
            {
                **dump(vm),
                "cluster": name,
                **{k: seen.get(vm.uuid, {}).get(k) for k in _SEEN},
                "next_run": next_runs.get(vm.uuid),
            }
            for name, vm in page
        ],
    }


@router.get("/clusters/{cluster}/vms", response_model=VmList)
def list_vms(request: Request, cluster: str) -> Any:
    """List a cluster's VMs."""
    return {"vms": [dump(v) for v in cluster_or_404(request.app.state, cluster)[1].vms]}


@router.post(
    "/clusters/{cluster}/vms",
    response_model=VmList,
    status_code=HTTPStatus.CREATED,
    dependencies=_INVENTORY,
)
def add_vm(
    request: Request,
    cluster: str,
    vm: Vm | list[Vm],
    ident: CallerIdentity = Depends(resolve_identity),
) -> Any:
    """Add one VM or a batch to a cluster (all-or-nothing).

    409 if any uuid already exists in any cluster, or the batch repeats a
    uuid; on conflict nothing is added. The response is always a list of the
    added VMs, whichever body shape was sent.
    """
    batch = vm if isinstance(vm, list) else [vm]
    if not batch:
        raise HTTPException(HTTPStatus.UNPROCESSABLE_ENTITY, "empty VM list")
    state = request.app.state
    require_backupable(state, reached_cluster_or_404(state, cluster), batch)
    with state.config_lock:
        idx, c = cluster_or_404(state, cluster)
        existing = all_vm_uuids(state.config.clusters)
        uuids = [v.uuid for v in batch]
        counts = Counter(uuids)
        dupes = sorted({u for u in uuids if u in existing or counts[u] > 1})
        if dupes:
            raise HTTPException(
                409, f"VM uuid(s) already exist or repeat: {', '.join(dupes)}"
            )
        replace_cluster(state, idx, c.model_copy(update={"vms": [*c.vms, *batch]}))
    audit(
        state,
        ident,
        "inventory.vm.add",
        target=cluster,
        detail=", ".join(v.uuid for v in batch),
    )
    return {"vms": [dump(v) for v in batch]}


@router.delete(
    "/clusters/{cluster}/vms/{uuid}",
    status_code=HTTPStatus.NO_CONTENT,
    dependencies=_INVENTORY,
)
def delete_vm(
    request: Request,
    cluster: str,
    uuid: VmUuid,
    ident: CallerIdentity = Depends(resolve_identity),
) -> None:
    """Delete a VM from config. Unless a rule still backs it up, its backups
    are trimmed to the newest chain and left on disk as an orphan. 404 if
    unknown; 409 while a job is running."""
    state = request.app.state
    with contextlib.ExitStack() as claims:
        with state.config_lock:
            idx, c = cluster_or_404(state, cluster)
            j, vm = child_or_404(c.vms, "uuid", uuid, "VM", cluster)
            claims.enter_context(catalog_write(state, uuid))
            c, vm = find_vm(effective(state), uuid) or (c, vm)  # as it was backed up
            vms = [v for k, v in enumerate(state.config.clusters[idx].vms) if k != j]
            replace_cluster(
                state, idx, state.config.clusters[idx].model_copy(update={"vms": vms})
            )
        audit(state, ident, "inventory.vm.delete", target=f"{cluster}/{uuid}")
        if find_vm(effective(state), uuid) is not None:
            return  # a rule still backs it up
        logger.info(
            "VM %s deleted from cluster %s; orphaning its backups", uuid, cluster
        )
        # Disk phase outside the lock (can be slow; see delete_cluster).
        error = orphan_vm_backups(state, c, vm)
        if error:
            raise HTTPException(
                500, f"VM removed from config, but trimming backups failed: {error}"
            )


@router.get("/clusters/{cluster}/vms/{uuid}", response_model=Vm)
def get_vm(request: Request, cluster: str, uuid: VmUuid) -> Any:
    """Get one VM in a cluster; 404 if unknown."""
    _, c = cluster_or_404(request.app.state, cluster)
    return dump(child_or_404(c.vms, "uuid", uuid, "VM", cluster)[1])


@router.put(
    "/clusters/{cluster}/vms/{uuid}", response_model=Vm, dependencies=_INVENTORY
)
def put_vm(
    request: Request,
    cluster: str,
    uuid: VmUuid,
    body: Vm,
    ident: CallerIdentity = Depends(resolve_identity),
) -> Any:
    """Replace a VM (body uuid must match the URL)."""
    require_body_matches(body.uuid, uuid, "VM uuid")
    state = request.app.state
    require_backupable(state, reached_cluster_or_404(state, cluster), [body])
    with state.config_lock:
        idx, c = cluster_or_404(state, cluster)
        j, _ = child_or_404(c.vms, "uuid", uuid, "VM", cluster)
        vms = list(c.vms)
        vms[j] = body
        replace_cluster(state, idx, c.model_copy(update={"vms": vms}))
    audit(state, ident, "inventory.vm.update", target=f"{cluster}/{uuid}")
    return dump(body)


@router.get("/vms/{uuid}/location", response_model=VmLocation)
async def vm_location(request: Request, uuid: VmUuid) -> Any:
    """Find which hypervisor currently defines the VM (via virsh discovery)."""
    state = request.app.state
    cluster, _ = vm_or_404(state, uuid)
    runner_cfg = state.config.config.runner
    loc = await asyncio.to_thread(
        discovery.locate,
        cluster.hypervisors,
        uuid,
        runner_cfg.virsh_command,
        timeout=runner_cfg.discovery_timeout,
        ssh_dir=qemu_ssh_dir(),
        tls_dir=qemu_tls_dir(),
    )
    engine, problem = await asyncio.to_thread(disk_engine, state, loc.hypervisor, uuid)
    return {
        "cluster": cluster.name,
        "hypervisor": loc.hypervisor.name,
        "name": loc.name,
        "state": loc.state,
        "engine": engine,
        "problem": problem,
    }
