"""Backup catalog (filesystem-derived), retention cleanup, orphans, storage.

Everything here reads `{backup_dir}/{uuid}/...` and the YAML config — never
the job DB — so browsing/restore/delete keep working if `jobs.db` is lost.
"""

from __future__ import annotations

import datetime
import logging
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from fastapi import APIRouter, HTTPException, Request

from .. import catalog, storage
from ..config import AppConfig
from .common import all_vm_uuids, backup_dir_or_400, find_vm

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1")


@router.get("/vms/{uuid}/backups")
def list_backups(request: Request, uuid: str) -> list[Any]:
    """List a VM's backup chains (filesystem-derived; works without the DB)."""
    return catalog.list_chains(backup_dir_or_400(request.app.state), uuid)


@router.get("/vms/{uuid}/backups/{rotation}/{chain}")
def backup_detail(request: Request, uuid: str, rotation: str, chain: str) -> Any:
    """Detail for one chain: file listing + `virtnbdrestore -o dump`; 404 if absent."""
    state = request.app.state
    detail = catalog.chain_detail(
        backup_dir_or_400(state),
        uuid,
        rotation,
        chain,
        state.config.runner.restore_command,
    )
    if detail is None:
        raise HTTPException(404, f"no such backup chain {rotation}/{chain}")
    return detail


@router.delete("/vms/{uuid}/backups/{rotation}/{chain}", status_code=204)
def delete_backup(
    request: Request, uuid: str, rotation: str, chain: str, force: bool = False
) -> None:
    """Delete a whole chain. Requires `?force=true`; 409 if a job is running for the VM."""
    state = request.app.state
    if not force:
        raise HTTPException(409, "deleting a backup requires ?force=true")
    if state.jobs.is_active(uuid):
        raise HTTPException(409, f"a job is running for VM '{uuid}'")
    if not catalog.delete_chain(backup_dir_or_400(state), uuid, rotation, chain):
        raise HTTPException(404, f"no such backup chain {rotation}/{chain}")
    logger.info("deleted backup chain %s/%s of VM %s (forced)", rotation, chain, uuid)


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
def storage_usage(request: Request, vms: bool = False) -> Any:
    """Backup volume total/used/free bytes.

    With `?vms=true`, adds a per-configured-VM breakdown (used bytes, chains,
    points, newest) computed in one tree walk per VM. The walks run
    concurrently: on a high-latency backup volume (NFS/spinning disks) they are
    stat-bound, so overlapping them keeps the whole view from taking the serial
    sum of every VM's walk. This endpoint is sync (runs in the threadpool), so
    the blocking walks never touch the event loop.
    """
    state = request.app.state
    backup_dir = backup_dir_or_400(state)
    data: dict[str, Any] = storage.volume_usage(backup_dir)
    if vms:
        configured = [
            (cluster.name, vm)
            for cluster in state.config.clusters
            for vm in cluster.vms
        ]

        def report(item: Any) -> dict[str, Any]:
            cluster_name, vm = item
            return {
                "uuid": vm.uuid,
                "name": vm.name,
                "cluster": cluster_name,
                **catalog.vm_report(backup_dir, vm.uuid),
            }

        if configured:
            with ThreadPoolExecutor(max_workers=min(8, len(configured))) as pool:
                data["vms"] = list(pool.map(report, configured))
        else:
            data["vms"] = []
    return data


@router.get("/vms/{uuid}/storage")
def vm_storage_usage(request: Request, uuid: str) -> Any:
    """Bytes used by one VM's backups."""
    return storage.vm_storage(backup_dir_or_400(request.app.state), uuid)
