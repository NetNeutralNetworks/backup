"""Cluster CRUD, each cluster's protection rules and its reachability.

Every mutation splices into the current config, re-validates the whole
`AppConfig` (uniqueness invariants) and persists atomically, holding
`state.config_lock` across the read-modify-write.
"""

from __future__ import annotations

import contextlib
import logging
from http import HTTPStatus
from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException, Request
from pydantic import BaseModel, ValidationError

from ..auth.rbac import Permission
from ..auth.security import CallerIdentity, require_perm, resolve_identity
from ..config import (
    Cluster,
    Protection,
)
from .common import (
    catalog_write,
    audit,
    cluster_or_404,
    dump,
    index_by,
    merge_patch,
    orphan_vm_backups,
    reached_cluster_or_404,
    replace_cluster,
    require_body_matches,
    save_clusters,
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


class HypervisorReachability(BaseModel):
    status: str  # up | down | unverified
    error: str | None = None


class ClusterStatus(BaseModel):
    as_of: str
    hypervisors: dict[str, HypervisorReachability]


@router.get("/clusters", response_model=ClusterList)
def list_clusters(request: Request) -> dict[str, Any]:
    """List all clusters, as configured."""
    return {"clusters": [dump(c) for c in request.app.state.config.clusters]}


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


@router.get("/clusters/{cluster}/status", response_model=ClusterStatus)
async def cluster_status(request: Request, cluster: str) -> Any:
    """Cluster status: per-hypervisor libvirt reachability (up/down/unverified).

    Probed on demand and cached with a TTL, so a page view contacts each host at
    most once per window and nothing probes in the background. Untrusted SSH hosts
    are reported `unverified` without being contacted at all.
    """
    cluster_or_404(request.app.state, cluster)  # 404 for an unknown cluster
    return await request.app.state.discovery_cache.cluster_reachability(cluster)
