"""Clusters / hypervisors / VMs CRUD, plus cluster-wide domain discovery.

Every mutation splices into the current config, re-validates the whole
`AppConfig` (uniqueness invariants) and persists atomically, holding
`state.config_lock` across the read-modify-write.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime
import logging
import uuid as uuidlib
from collections import Counter
from dataclasses import asdict
from http import HTTPStatus
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ValidationError

from ..auth.rbac import Permission
from ..auth.security import CallerIdentity, require_perm, resolve_identity
from ..config import (
    CloudStackZone,
    Cluster,
    Hypervisor,
    Protection,
    Vm,
    qemu_ssh_dir,
    qemu_tls_dir,
)
from ..hypervisor import discovery, hostkeys, nics
from ..jobs.cloudstack import server_of
from ..repository import catalog
from ..virtual_infrastructure import lookup
from ..virtual_infrastructure.cloudstack import Api, CloudStackError
from ..virtual_infrastructure.inventory import host_pools, zone_hosts
from .common import (
    catalog_write,
    VmUuid,
    VmUuidFilter,
    all_vm_uuids,
    audit,
    child_or_404,
    cluster_or_404,
    disk_engine,
    domain_engine,
    dump,
    effective,
    find_vm,
    index_by,
    merge_patch,
    orphan_vm_backups,
    reached_cluster_or_404,
    replace_cluster,
    require_backupable,
    require_body_matches,
    save_clusters,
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


# Response models. Cluster/Hypervisor/Vm are the config models; the wrappers
# name the envelope fields so the OpenAPI schema carries real shapes.
class ClusterList(BaseModel):
    clusters: list[Cluster]


class BackedUpCluster(BaseModel):
    """A cluster as it is backed up: see `GET /inventory`."""

    name: str
    cloudstack: CloudStackZone | None
    hypervisors: list[Hypervisor]
    vms: list[Vm]
    protected: int  # its protected VMs, counted also when `vms` is left out


class InventoryList(BaseModel):
    clusters: list[BackedUpCluster]


class HypervisorList(BaseModel):
    hypervisors: list[Hypervisor]


class VmList(BaseModel):
    vms: list[Vm]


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


class DomainList(BaseModel):
    domains: list[lookup.Domain]


class NetworkList(BaseModel):
    networks: list[lookup.Network]


class OfferingList(BaseModel):
    offerings: list[lookup.Offering]


class TemplateList(BaseModel):
    templates: list[lookup.Template]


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


class VmLocation(BaseModel):
    cluster: str
    hypervisor: str
    name: str  # current libvirt domain name on that host
    state: str  # e.g. "running", "shut off"
    engine: str | None = None  # rbd | virtnbd, from the VM's disks
    problem: str | None = None  # why the VM is not backed up as it is


class DomainEngine(BaseModel):
    engine: str | None  # rbd | virtnbd; None when the domain can't be asked
    problem: str | None


class HypervisorReachability(BaseModel):
    status: str  # up | down | unverified
    error: str | None = None


class ClusterStatus(BaseModel):
    as_of: str
    hypervisors: dict[str, HypervisorReachability]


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


@router.get("/clusters", response_model=ClusterList)
def list_clusters(request: Request) -> dict[str, Any]:
    """List all clusters, as configured."""
    return {"clusters": [dump(c) for c in request.app.state.config.clusters]}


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


@router.post(
    "/clusters",
    response_model=Cluster,
    status_code=HTTPStatus.CREATED,
    dependencies=_INVENTORY,
)
def add_cluster(
    request: Request,
    cluster: Cluster,
    ident: CallerIdentity = Depends(resolve_identity),
) -> Any:
    """Add a cluster; 409 if the name already exists."""
    state = request.app.state
    with state.config_lock:
        if index_by(state.config.clusters, "name", cluster.name) >= 0:
            raise HTTPException(
                HTTPStatus.CONFLICT, f"cluster '{cluster.name}' already exists"
            )
        save_clusters(state, [*state.config.clusters, cluster])
    audit(state, ident, "inventory.cluster.add", target=cluster.name)
    return dump(cluster)


@router.delete(
    "/clusters/{cluster}", status_code=HTTPStatus.NO_CONTENT, dependencies=_INVENTORY
)
def delete_cluster(
    request: Request,
    cluster: str,
    ident: CallerIdentity = Depends(resolve_identity),
) -> None:
    """Delete a cluster; its VMs' backups are trimmed to the newest chain
    and left on disk as orphans. 409 while any of its VMs has a job."""
    state = request.app.state
    with contextlib.ExitStack() as claims:
        with state.config_lock:
            idx, _ = cluster_or_404(state, cluster)
            c = reached_cluster_or_404(state, cluster)  # with the VMs its rules pick
            for vm in c.vms:
                claims.enter_context(catalog_write(state, vm.uuid))
            save_clusters(
                state, [cl for i, cl in enumerate(state.config.clusters) if i != idx]
            )
        audit(
            state,
            ident,
            "inventory.cluster.delete",
            target=cluster,
            detail=f"{len(c.vms)} VM(s) orphaned",
        )
        logger.info(
            "cluster %s deleted from config; orphaning backups of %d VM(s)",
            cluster,
            len(c.vms),
        )
        # Disk phase outside the lock — trimming chains can be slow and must not
        # block other config writes. Attempt every VM even if one fails; report
        # the failures together.
        errors = [e for vm in c.vms if (e := orphan_vm_backups(state, c, vm))]
        if errors:
            raise HTTPException(
                500,
                "cluster removed from config, but trimming backups failed for: "
                + "; ".join(errors),
            )


@router.get("/clusters/{cluster}", response_model=Cluster)
def get_cluster(request: Request, cluster: str) -> Any:
    """Get one cluster; 404 if unknown."""
    return dump(cluster_or_404(request.app.state, cluster)[1])


@router.put("/clusters/{cluster}", response_model=Cluster, dependencies=_INVENTORY)
def put_cluster(
    request: Request,
    cluster: str,
    body: Cluster,
    ident: CallerIdentity = Depends(resolve_identity),
) -> Any:
    """Replace a cluster (body name must match the URL)."""
    require_body_matches(body.name, cluster, "cluster name")
    state = request.app.state
    with state.config_lock:
        idx, _ = cluster_or_404(state, cluster)
        replace_cluster(state, idx, body)
    audit(state, ident, "inventory.cluster.update", target=cluster)
    return dump(body)


@router.patch("/clusters/{cluster}", response_model=Cluster, dependencies=_INVENTORY)
def patch_cluster(
    request: Request,
    cluster: str,
    body: dict[str, Any] = Body(...),
    ident: CallerIdentity = Depends(resolve_identity),
) -> Any:
    """Merge-patch a cluster; omitted keys keep their value. Lists, such as
    `protection.rules`, are replaced whole."""
    if "name" in body:
        require_body_matches(body["name"], cluster, "cluster name")
    state = request.app.state
    with state.config_lock:
        idx, old = cluster_or_404(state, cluster)
        try:
            new = Cluster.model_validate(merge_patch(dump(old), body))
        except ValidationError as exc:
            raise HTTPException(
                HTTPStatus.UNPROCESSABLE_ENTITY,
                exc.errors(
                    include_input=False, include_url=False, include_context=False
                ),
            )
        replace_cluster(state, idx, new)
    audit(state, ident, "inventory.cluster.update", target=cluster)
    return dump(new)


@router.get("/clusters/{cluster}/protection", response_model=Protection)
def get_protection(request: Request, cluster: str) -> Any:
    """Which of the cluster's VMs are backed up, and how: its rules."""
    return dump(cluster_or_404(request.app.state, cluster)[1].protection)


@router.put(
    "/clusters/{cluster}/protection", response_model=Protection, dependencies=_INVENTORY
)
def put_protection(
    request: Request,
    cluster: str,
    body: Protection,
    ident: CallerIdentity = Depends(resolve_identity),
) -> Any:
    """Replace the cluster's rules. A setting left out of `settings` is
    inherited; one written as null is set to nothing."""
    state = request.app.state
    with state.config_lock:
        idx, c = cluster_or_404(state, cluster)
        replace_cluster(state, idx, c.model_copy(update={"protection": body}))
    audit(state, ident, "inventory.protection.update", target=cluster)
    return dump(body)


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
    with state.config_lock:
        idx, c = cluster_or_404(state, cluster)
        if index_by(c.hypervisors, "name", hypervisor.name) >= 0:
            raise HTTPException(
                409, f"hypervisor '{hypervisor.name}' already exists in '{cluster}'"
            )
        replace_cluster(
            state,
            idx,
            c.model_copy(update={"hypervisors": [*c.hypervisors, hypervisor]}),
        )
    audit(
        state, ident, "inventory.hypervisor.add", target=f"{cluster}/{hypervisor.name}"
    )
    # Outside the lock: a keyscan is network I/O and must not block config writes.
    return {**dump(hypervisor), "hostkeys": _scan_hostkeys(state, hypervisor)}


@router.delete(
    "/clusters/{cluster}/hypervisors/{hypervisor}",
    status_code=HTTPStatus.NO_CONTENT,
    dependencies=_INVENTORY,
)
def delete_hypervisor(
    request: Request,
    cluster: str,
    hypervisor: str,
    ident: CallerIdentity = Depends(resolve_identity),
) -> None:
    """Delete a hypervisor from a cluster; 404 if unknown."""
    state = request.app.state
    with state.config_lock:
        idx, c = cluster_or_404(state, cluster)
        j, _ = child_or_404(c.hypervisors, "name", hypervisor, "hypervisor", cluster)
        hvs = [h for k, h in enumerate(c.hypervisors) if k != j]
        replace_cluster(state, idx, c.model_copy(update={"hypervisors": hvs}))
    audit(state, ident, "inventory.hypervisor.delete", target=f"{cluster}/{hypervisor}")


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
    with state.config_lock:
        idx, c = cluster_or_404(state, cluster)
        j, old = child_or_404(c.hypervisors, "name", hypervisor, "hypervisor", cluster)
        hvs = list(c.hypervisors)
        hvs[j] = body
        replace_cluster(state, idx, c.model_copy(update={"hypervisors": hvs}))
    audit(state, ident, "inventory.hypervisor.update", target=f"{cluster}/{hypervisor}")
    rescan = body.fqdn != old.fqdn or body.uri != old.uri
    return {**dump(body), "hostkeys": _scan_hostkeys(state, body) if rescan else None}


@router.get(
    "/clusters/{cluster}/hypervisors/{hypervisor}/pools",
    response_model=PoolList,
    dependencies=[Depends(require_perm(Permission.RESTORE_RUN))],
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


_CsId = Annotated[uuidlib.UUID, Query()]


async def _cloudstack(request: Request, cluster: str, ask: Any) -> Any:
    """`ask(api, zone name)` of the CloudStack server zone `cluster` is of."""
    state = request.app.state
    c = reached_cluster_or_404(state, cluster)
    if c.cloudstack is None:
        raise HTTPException(
            HTTPStatus.BAD_REQUEST, f"cluster '{cluster}' is not a CloudStack zone"
        )
    cfg = state.config
    try:
        timeout = cfg.config.runner.discovery_timeout
        async with Api(server_of(c, cfg), timeout=timeout) as api:
            return await ask(api, c.cloudstack.zone)
    except (CloudStackError, ValueError) as exc:
        raise HTTPException(
            HTTPStatus.BAD_GATEWAY, f"CloudStack server '{c.cloudstack.server}': {exc}"
        )


_RESTORE = [Depends(require_perm(Permission.RESTORE_RUN))]


def _owner(
    domain: Annotated[uuidlib.UUID | None, Query()] = None,
    account: Annotated[str | None, Query(min_length=1, max_length=255)] = None,
    project: Annotated[uuidlib.UUID | None, Query()] = None,
) -> dict[str, str]:
    """An owner as CloudStack takes it: `domain` and `account`, or `project`;
    without either, the API key's own view."""
    if project is not None:
        return {"projectid": str(project)}
    if domain is not None and account is not None:
        return {"account": account, "domainid": str(domain)}
    if domain is not None or account is not None:
        raise HTTPException(
            HTTPStatus.BAD_REQUEST, "give 'domain' and 'account', or 'project'"
        )
    return {}


_Owner = Annotated[dict[str, str], Depends(_owner)]


@router.get(
    "/clusters/{cluster}/cloudstack/domains",
    response_model=DomainList,
    dependencies=_RESTORE,
)
async def list_cloudstack_domains(request: Request, cluster: str) -> Any:
    """The domains of a zone's CloudStack server, for a restore's `owner`."""
    found = await _cloudstack(request, cluster, lambda api, _: lookup.domains(api))
    return {"domains": found}


@router.get(
    "/clusters/{cluster}/cloudstack/owners",
    response_model=lookup.Owners,
    dependencies=_RESTORE,
)
async def list_cloudstack_owners(request: Request, cluster: str, domain: _CsId) -> Any:
    """The accounts and projects of one domain, for a restore's `owner`."""
    return await _cloudstack(
        request, cluster, lambda api, _: lookup.owners(api, str(domain))
    )


@router.get(
    "/clusters/{cluster}/cloudstack/networks",
    response_model=NetworkList,
    dependencies=_RESTORE,
)
async def list_cloudstack_networks(
    request: Request, cluster: str, owner: _Owner
) -> Any:
    """The zone's networks an owner can put a NIC on: `domain` and `account`,
    or `project`; without either, all the API key sees. These are the valid
    `network` choices of a restore's `nics`."""
    found = await _cloudstack(
        request, cluster, lambda api, zone: lookup.networks(api, zone, owner)
    )
    return {"networks": found}


@router.get(
    "/clusters/{cluster}/cloudstack/templates",
    response_model=TemplateList,
    dependencies=_RESTORE,
)
async def list_cloudstack_templates(
    request: Request, cluster: str, owner: _Owner
) -> Any:
    """The zone's KVM templates an owner can deploy a VM from (`domain` and
    `account`, or `project`): the valid `template` choices of a restore."""
    found = await _cloudstack(
        request, cluster, lambda api, zone: lookup.templates(api, zone, owner)
    )
    return {"templates": found}


@router.get(
    "/clusters/{cluster}/cloudstack/offerings",
    response_model=OfferingList,
    dependencies=_RESTORE,
)
async def list_cloudstack_offerings(request: Request, cluster: str) -> Any:
    """The compute offerings of a zone's CloudStack server, for a restore's
    `offering`."""
    found = await _cloudstack(request, cluster, lambda api, _: lookup.offerings(api))
    return {"offerings": found}


@router.get("/clusters/{cluster}/status", response_model=ClusterStatus)
async def cluster_status(request: Request, cluster: str) -> Any:
    """Cluster status: per-hypervisor libvirt reachability (up/down/unverified).

    Probed on demand and cached with a TTL, so a page view contacts each host at
    most once per window and nothing probes in the background. Untrusted SSH hosts
    are reported `unverified` without being contacted at all.
    """
    cluster_or_404(request.app.state, cluster)  # 404 for an unknown cluster
    return await request.app.state.discovery_cache.cluster_reachability(cluster)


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


@router.get(
    "/clusters/{cluster}/domains/{uuid}/engine",
    response_model=DomainEngine,
    dependencies=_INVENTORY,
)
def get_domain_engine(request: Request, cluster: str, uuid: VmUuid) -> Any:
    """Which engine would back up a domain on this cluster, configured or
    not, and why it would not be backed up (e.g. Ceph RBD and file disks)."""
    state = request.app.state
    c = reached_cluster_or_404(state, cluster)
    engine, problem = domain_engine(state, c, uuid)
    return {"engine": engine, "problem": problem}
