"""Backup catalog (filesystem-derived), retention cleanup, orphans, storage.

Everything here reads `{backup_dir}/{uuid}/...` and the YAML config — never
the job DB — so browsing/restore/delete keep working if `jobs.db` is lost.
"""

from __future__ import annotations

import asyncio
import datetime
import logging
from typing import Any

from fastapi import APIRouter, HTTPException, Request

from .. import catalog, storage
from ..config import AppConfig
from ..security import is_admin
from .common import (
    all_vm_uuids,
    backup_dir_or_400,
    find_vm,
    repositories_for_uuid,
    resolve_chain_repo,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1")


@router.get("/vms/{uuid}/backups")
def list_backups(request: Request, uuid: str) -> list[Any]:
    """List a VM's backup chains across all repositories (filesystem-derived;
    works without the DB). Each entry carries its `repository`."""
    state = request.app.state
    return catalog.list_chains_all(repositories_for_uuid(state, uuid), uuid)


@router.get("/vms/{uuid}/backups/{rotation}/{chain}")
def backup_detail(
    request: Request, uuid: str, rotation: str, chain: str, repository: str | None = None
) -> Any:
    """Detail for one chain: file listing + `virtnbdrestore -o dump`; 404 if absent.

    `?repository=` disambiguates when the same rotation/chain exists in more than
    one repository (409 without it)."""
    state = request.app.state
    repo_name, backup_dir = resolve_chain_repo(state, uuid, rotation, chain, repository)
    detail = catalog.chain_detail(
        backup_dir, uuid, rotation, chain, state.config.runner.restore_command
    )
    if detail is None:  # resolve_chain_repo confirmed it exists; race → 404
        raise HTTPException(404, f"no such backup chain {rotation}/{chain}")
    return {**detail, "repository": repo_name}


@router.delete("/vms/{uuid}/backups/{rotation}/{chain}", status_code=204)
def delete_backup(
    request: Request,
    uuid: str,
    rotation: str,
    chain: str,
    force: bool = False,
    repository: str | None = None,
) -> None:
    """Delete a whole chain. Requires `?force=true`; 409 if a job is running for
    the VM. `?repository=` disambiguates a chain present in several repositories."""
    state = request.app.state
    if not force:
        raise HTTPException(409, "deleting a backup requires ?force=true")
    if state.jobs.is_active(uuid):
        raise HTTPException(409, f"a job is running for VM '{uuid}'")
    repo_name, backup_dir = resolve_chain_repo(state, uuid, rotation, chain, repository)
    # A non-admin must not leave a VM with zero backups — counted across repos.
    if not is_admin(request):
        total = len(catalog.list_chains_all(repositories_for_uuid(state, uuid), uuid))
        if total <= 1:
            raise HTTPException(403, "only the admin may delete a VM's last backup")
    if not catalog.delete_chain(backup_dir, uuid, rotation, chain):
        raise HTTPException(404, f"no such backup chain {rotation}/{chain}")
    logger.info(
        "deleted backup chain %s/%s of VM %s in repository %s (forced)",
        rotation, chain, uuid, repo_name,
    )


@router.post("/cleanup")
def run_cleanup(request: Request, delete: bool = False) -> Any:
    """Apply retention to every configured VM's chains.

    Dry run by default — the response lists what *would* go; `?delete=true`
    actually deletes. Per VM the effective policy is its override else
    `backup.retention` (None = keep forever → skipped). The newest functional
    chain is never deleted. VMs with a running job are skipped (reported in
    `skipped_busy`). Orphans are untouched — prune those explicitly.
    """
    state = request.app.state
    backup_dir = backup_dir_or_400(state)
    cfg: AppConfig = state.config
    now = datetime.datetime.now(datetime.UTC)
    report: list[dict[str, Any]] = []
    skipped: list[str] = []
    for cluster in cfg.clusters:
        for vm in cluster.vms:
            policy = cfg.retention_for(vm)
            if policy is None:
                continue  # keep forever
            if delete and state.jobs.is_active(vm.uuid):
                skipped.append(vm.uuid)
                continue
            victims = catalog.apply_retention(
                backup_dir,
                vm.uuid,
                policy.count,
                str(policy.unit),
                now=now,
                delete=delete,
            )
            if victims:
                report.append(
                    {
                        "uuid": vm.uuid,
                        "name": vm.name,
                        "cluster": cluster.name,
                        "policy": {"count": policy.count, "unit": str(policy.unit)},
                        "chains": victims,
                    }
                )
    if delete and report:
        logger.info(
            "cleanup deleted %d chain(s) across %d VM(s)",
            sum(len(r["chains"]) for r in report),
            len(report),
        )
    return {"deleted": delete, "vms": report, "skipped_busy": skipped}


@router.get("/orphans")
def list_orphans(request: Request) -> list[Any]:
    """On-disk backups whose VM is in no cluster (deleted VMs/clusters).

    Filesystem-derived, enriched from each orphan's `meta.json` (last-known
    name/cluster, written at delete time).
    """
    state = request.app.state
    return catalog.list_orphans(
        backup_dir_or_400(state), all_vm_uuids(state.config.clusters)
    )


@router.delete("/vms/{uuid}/backups", status_code=204)
def prune_vm_backups(request: Request, uuid: str, force: bool = False) -> None:
    """Prune an orphan: delete ALL its backups including the `{uuid}` dir.

    Requires `?force=true`; refused for configured VMs (remove the VM first,
    or delete individual chains) and while a job is running.
    """
    state = request.app.state
    if not force:
        raise HTTPException(409, "pruning a VM's backups requires ?force=true")
    # Pruning deletes every backup (always including the last), so it's admin-only.
    if not is_admin(request):
        raise HTTPException(403, "only the admin may prune all of a VM's backups")
    if find_vm(state.config, uuid) is not None:
        raise HTTPException(
            409,
            f"VM '{uuid}' is in the config; delete individual chains or "
            "remove the VM first",
        )
    if state.jobs.is_active(uuid):
        raise HTTPException(409, f"a job is running for VM '{uuid}'")
    if not catalog.delete_vm_dir(backup_dir_or_400(state), uuid):
        raise HTTPException(404, f"no backups on disk for '{uuid}'")
    logger.info("pruned orphan %s: all backups deleted (forced)", uuid)


@router.get("/storage")
async def storage_usage(
    request: Request, vms: bool = False, refresh: bool = False
) -> Any:
    """Backup volume total/used/free bytes.

    With `?vms=true`, adds a per-configured-VM breakdown (used bytes, chains,
    points, newest). That breakdown is served from a background-refreshed
    snapshot (see `StorageCache`) rather than walked in-band — walking the whole
    volume on every open is slow on NFS and starves the event loop and running
    backups. `data["vms_as_of"]` carries the snapshot time; `?refresh=true`
    forces a fresh walk before returning.
    """
    state = request.app.state
    backup_dir = backup_dir_or_400(state)
    data: dict[str, Any] = await asyncio.to_thread(storage.volume_usage, backup_dir)
    if vms:
        snapshot = await state.storage_cache.get(refresh=refresh)
        data["vms"] = snapshot["vms"]
        data["vms_as_of"] = snapshot["as_of"]
    return data


@router.get("/vms/{uuid}/storage")
def vm_storage_usage(request: Request, uuid: str) -> Any:
    """Bytes used by one VM's backups."""
    return storage.vm_storage(backup_dir_or_400(request.app.state), uuid)
