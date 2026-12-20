"""Virtual infrastructure: CloudStack management servers and their VMs.

A CloudStack VM's id is its libvirt domain UUID, so each VM is matched to the
domain a cluster's hypervisor runs and to the configured VM of that UUID.
"""

from __future__ import annotations

from http import HTTPStatus
from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException, Request
from pydantic import BaseModel

from ..auth.rbac import Permission
from ..auth.security import CallerIdentity, require_perm, resolve_identity
from ..config import VirtualInfrastructure, redacted_dict
from ..virtual_infrastructure.cloudstack import CloudStackVm
from .errors import errors
from .common import (
    audit,
    dump,
    effective,
    index_by,
    merge_patch,
    persist_config,
    require_body_matches,
    validated_config,
)

router = APIRouter(
    prefix="/api/v1",
    tags=["virtual infrastructure"],
    dependencies=[Depends(require_perm(Permission.ALL_READ))],
)

_INVENTORY = [Depends(require_perm(Permission.INVENTORY_WRITE))]


class VirtualInfrastructureList(BaseModel):
    virtual_infrastructure: list[VirtualInfrastructure]  # secrets redacted


class VirtualInfrastructureVm(CloudStackVm):
    cluster: str | None  # the cluster that backs it up or runs it
    hypervisor: str | None  # where its libvirt domain was last found
    configured: bool  # backed up: picked by hand or by a rule


class VirtualInfrastructureZone(BaseModel):
    name: str
    hosts: int  # KVM hosts
    vms: int
    cluster: str | None  # the cluster that takes its hosts and VMs from it


class VirtualInfrastructureZoneList(BaseModel):
    zones: list[VirtualInfrastructureZone]
    as_of: str | None
    errors: list[str]


class VirtualInfrastructureVmList(BaseModel):
    vms: list[VirtualInfrastructureVm]
    as_of: str | None
    errors: list[str]


def _server_or_404(state: Any, name: str) -> tuple[int, VirtualInfrastructure]:
    servers = state.config.virtual_infrastructure
    idx = index_by(servers, "name", name)
    if idx < 0:
        raise HTTPException(
            HTTPStatus.NOT_FOUND, f"unknown virtual infrastructure '{name}'"
        )
    return idx, servers[idx]


def _save(state: Any, servers: list[dict[str, Any]]) -> None:
    """Re-validate the whole config and persist. Hold `state.config_lock`."""
    data = state.config.model_dump(mode="json")
    data["virtual_infrastructure"] = servers
    persist_config(state, validated_config(state, data))


@router.get("/virtual-infrastructure", response_model=VirtualInfrastructureList)
def list_servers(request: Request) -> Any:
    """All virtual infrastructure, secrets redacted."""
    return {
        "virtual_infrastructure": [
            redacted_dict(s) for s in request.app.state.config.virtual_infrastructure
        ]
    }


@router.post(
    "/virtual-infrastructure",
    response_model=VirtualInfrastructure,
    status_code=HTTPStatus.CREATED,
    dependencies=_INVENTORY,
    responses=errors(400, 409),
)
def add_server(
    request: Request,
    server: VirtualInfrastructure,
    ident: CallerIdentity = Depends(resolve_identity),
) -> Any:
    """Add a virtual infrastructure; 409 if the name exists."""
    state = request.app.state
    with state.config_lock:
        if index_by(state.config.virtual_infrastructure, "name", server.name) >= 0:
            raise HTTPException(
                HTTPStatus.CONFLICT,
                f"virtual infrastructure '{server.name}' already exists",
            )
        _save(state, [*map(dump, state.config.virtual_infrastructure), dump(server)])
    audit(state, ident, "inventory.virtual_infrastructure.add", target=server.name)
    return redacted_dict(server)


@router.get("/virtual-infrastructure/{name}", response_model=VirtualInfrastructure)
def get_server(request: Request, name: str) -> Any:
    """One virtual infrastructure, secrets redacted."""
    return redacted_dict(_server_or_404(request.app.state, name)[1])


@router.patch(
    "/virtual-infrastructure/{name}",
    response_model=VirtualInfrastructure,
    dependencies=_INVENTORY,
    responses=errors(400, 409),
)
def patch_server(
    request: Request,
    name: str,
    body: dict[str, Any] = Body(...),
    ident: CallerIdentity = Depends(resolve_identity),
) -> Any:
    """Merge-patch a virtual infrastructure; omitted keys keep their value.

    A new `url` needs both keys in the same request, so stored keys are never
    sent to a server they were not issued for.
    """
    if "name" in body:
        require_body_matches(body["name"], name, "name")
    state = request.app.state
    with state.config_lock:
        idx, old = _server_or_404(state, name)
        data = merge_patch(dump(old), body)
        if data.get("url") != old.url and not {"api_key", "secret_key"} <= body.keys():
            raise HTTPException(
                HTTPStatus.UNPROCESSABLE_ENTITY,
                "changing url requires api_key and secret_key",
            )
        servers = [*map(dump, state.config.virtual_infrastructure)]
        servers[idx] = data
        _save(state, servers)
        new = state.config.virtual_infrastructure[idx]
    audit(state, ident, "inventory.virtual_infrastructure.update", target=name)
    return redacted_dict(new)


@router.delete(
    "/virtual-infrastructure/{name}",
    status_code=HTTPStatus.NO_CONTENT,
    dependencies=_INVENTORY,
    responses=errors(400, 409),
)
def delete_server(
    request: Request,
    name: str,
    ident: CallerIdentity = Depends(resolve_identity),
) -> None:
    """Remove a virtual infrastructure; 409 while a cluster takes a zone from
    it. VMs picked by hand in other clusters stay backed up."""
    state = request.app.state
    with state.config_lock:
        idx, _ = _server_or_404(state, name)
        used = [
            c.name
            for c in state.config.clusters
            if c.cloudstack is not None and c.cloudstack.server == name
        ]
        if used:
            raise HTTPException(
                HTTPStatus.CONFLICT,
                f"'{name}' is used by cluster(s): {', '.join(used)}",
            )
        servers = [dump(s) for i, s in enumerate(state.config.virtual_infrastructure)]
        del servers[idx]
        _save(state, servers)
    audit(state, ident, "inventory.virtual_infrastructure.delete", target=name)


@router.get(
    "/virtual-infrastructure/{name}/zones", response_model=VirtualInfrastructureZoneList
)
async def list_server_zones(request: Request, name: str, refresh: bool = False) -> Any:
    """Its zones, each with the cluster that backs it up, if any. Served from
    the last read; `?refresh=true` reads the server again."""
    state = request.app.state
    _, server = _server_or_404(state, name)
    snap = await state.virtual_infrastructure.get(server, refresh=refresh)
    clusters = {
        c.cloudstack.zone: c.name
        for c in state.config.clusters
        if c.cloudstack is not None and c.cloudstack.server == name
    }
    zones = [
        {
            "name": zone,
            "hosts": sum(h.zone == zone for h in snap.hosts),
            "vms": sum(vm.zone == zone for vm in snap.vms),
            "cluster": clusters.get(zone),
        }
        for zone in sorted(set(snap.zones) | clusters.keys())
    ]
    return {
        "zones": zones,
        "as_of": snap.as_of,
        "errors": [snap.error] if snap.error else [],
    }


@router.get(
    "/virtual-infrastructure/{name}/vms", response_model=VirtualInfrastructureVmList
)
async def list_server_vms(request: Request, name: str, refresh: bool = False) -> Any:
    """Its VMs, each matched by UUID to a libvirt domain and a
    backed-up VM. Served from the last read; `?refresh=true` reads the server
    and the clusters' hypervisors again."""
    state = request.app.state
    _, server = _server_or_404(state, name)
    snap = await state.virtual_infrastructure.get(server, refresh=refresh)
    errors = [snap.error] if snap.error else []
    clusters = effective(state).clusters
    where: dict[str, tuple[str, str | None]] = {}
    for c in clusters:
        if refresh:
            errors += await state.discovery_cache.refresh_cluster(c.name)
        for row in (await state.discovery_cache.get(c.name))["domains"]:
            if row.get("hypervisor"):
                where[row["uuid"]] = (c.name, row["hypervisor"])
    configured = {v.uuid: c.name for c in clusters for v in c.vms}
    vms = []
    for vm in snap.vms:
        cluster, hypervisor = where.get(vm.id, (None, None))
        vms.append(
            {
                **vm.model_dump(),
                "cluster": configured.get(vm.id, cluster),
                "hypervisor": hypervisor,
                "configured": vm.id in configured,
            }
        )
    return {"vms": vms, "as_of": snap.as_of, "errors": errors}
