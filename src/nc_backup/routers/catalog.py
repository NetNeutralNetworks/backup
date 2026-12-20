"""Backup catalog (filesystem-derived), retention cleanup, orphans, storage.

Everything here reads `{backup_dir}/{uuid}/...` and the YAML config — never
the history DB — so browsing/restore/delete keep working if `history.db` is lost.
"""

from __future__ import annotations

import contextlib
import datetime
import logging
from http import HTTPStatus
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from ..auth.rbac import Permission
from ..auth.security import CallerIdentity, require_perm, resolve_identity
from ..config import RetentionPolicy
from ..repository import catalog, storage
from ..jobs.errors import JobConflict
from .errors import errors
from .common import (
    no_filter,
    ChainComponent,
    VmUuid,
    all_vm_uuids,
    audit,
    drop_chain_anchors,
    effective,
    find_vm,
    repositories_for_uuid,
    repositories_or_400,
    repository_or_404,
    resolve_chain_repo,
)

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/api/v1",
    tags=["catalog"],
    dependencies=[Depends(require_perm(Permission.ALL_READ))],
)


class ChainRow(BaseModel):
    """One backup chain on disk (catalog.list_chains, repository-tagged)."""

    rotation: str
    chain: str
    repository: str
    size_bytes: int
    points: int
    restore_points: list[str]  # `--until` checkpoint tokens, oldest → newest
    restore_point_times: dict[str, str]
    disks: list[str]
    engine: str = "virtnbd"  # what wrote the chain: virtnbd | rbd
    ceph_pools: list[str] = []  # an RBD chain: the Ceph pools of its images
    modified: str
    mtime: float


class BackupRow(ChainRow):
    uuid: str


class BackupList(BaseModel):
    backups: list[BackupRow]


class CleanupVictim(BaseModel):
    uuid: str
    name: str | None
    cluster: str
    policy: RetentionPolicy
    chains: list[ChainRow]


class CleanupReport(BaseModel):
    deleted: bool  # false = dry run
    vms: list[CleanupVictim]
    skipped_busy: list[str]


class OrphanRow(BaseModel):
    uuid: str
    repository: str | None
    name: str | None
    cluster: str | None
    deleted_at: str | None
    raw: bool
    chains: int
    points: int
    size_bytes: int
    newest: str | None
    oldest: str | None


class OrphanList(BaseModel):
    orphans: list[OrphanRow]


class ChainFile(BaseModel):
    name: str
    size_bytes: int


class ChainDetail(BaseModel):
    rotation: str
    chain: str
    repository: str
    files: list[ChainFile]
    restore_points: list[str]
    restore_point_times: dict[str, str]
    disks: list[str]
    engine: str = "virtnbd"
    # One record per data file: `virtnbdrestore -o dump` (None if the tool
    # failed), or the rbd diff headers of an RBD chain.
    dump: list[dict[str, Any]] | None


class RepositoryUsage(BaseModel):
    repository: str
    used_bytes: int


class VmStorage(BaseModel):
    uuid: str
    repository: str | None  # where new backups go (None for an orphan)
    total_used_bytes: int
    per_repository: list[RepositoryUsage]


@router.post("/cleanup", response_model=CleanupReport, responses=errors(400, 409))
def run_cleanup(
    request: Request,
    force: bool = False,
    ident: CallerIdentity = Depends(resolve_identity),
) -> Any:
    """Apply retention to every configured VM's chains.

    Dry run by default — the response lists what *would* go; `?force=true`
    actually deletes (and requires `catalog.delete`; same confirmation flag as
    the destructive DELETEs). Per VM the effective policy is its override else
    `backup.retention` (None = keep forever → skipped). The newest functional
    chain is never deleted. VMs with a running job are skipped (reported in
    `skipped_busy`). Orphans are untouched — prune those explicitly.
    """
    state = request.app.state
    delete = force
    if delete:
        ident.require(Permission.CATALOG_DELETE)
    cfg = effective(state)
    repos = [(r.name, r.dir) for r in repositories_or_400(state)]
    now = datetime.datetime.now(datetime.UTC)
    report: list[dict[str, Any]] = []
    skipped: list[str] = []
    for cluster in cfg.clusters:
        for vm in cluster.vms:
            policy = cfg.retention_for(vm)
            if policy is None:
                continue  # keep forever
            guard = (
                state.jobs.catalog_write(vm.uuid)
                if delete
                else contextlib.nullcontext()
            )
            try:
                with guard:
                    victims = catalog.apply_retention_all(
                        repos,
                        vm.uuid,
                        policy.count,
                        str(policy.unit),
                        now=now,
                        delete=delete,
                    )
            except JobConflict:
                skipped.append(vm.uuid)
                continue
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
        n_chains = sum(len(r["chains"]) for r in report)
        logger.info(
            "cleanup deleted %d chain(s) across %d VM(s) by %s",
            n_chains,
            len(report),
            ident.subject,
        )
        audit(
            state,
            ident,
            "catalog.cleanup",
            detail=f"{n_chains} chain(s) across {len(report)} VM(s)",
        )
    return {"deleted": delete, "vms": report, "skipped_busy": skipped}


@router.get("/orphans", response_model=OrphanList, responses=errors(400))
def list_orphans(request: Request) -> dict[str, Any]:
    """On-disk backups whose VM is in no cluster (deleted VMs/clusters), across
    all repositories. Each row is tagged with its `repository`; the same uuid
    orphaned in several repositories appears once per repository.
    """
    state = request.app.state
    configured = all_vm_uuids(effective(state).clusters)
    repos = repositories_or_400(state)
    orphans: list[Any] = []
    for r in repos:
        orphans.extend(catalog.list_orphans(r.dir, configured, repository=r.name))
    orphans.sort(key=lambda o: o["newest"] or "", reverse=True)
    return {"orphans": orphans}


@router.delete(
    "/vms/{uuid}/backups", status_code=HTTPStatus.NO_CONTENT, responses=errors(400, 409)
)
def prune_vm_backups(
    request: Request,
    uuid: VmUuid,
    force: bool = False,
    repository: str | None = None,
    ident: CallerIdentity = Depends(require_perm(Permission.CATALOG_PURGE)),
) -> None:
    """Prune an orphan: delete ALL its backups including the `{uuid}` dir.

    Requires `?force=true`; refused for configured VMs (remove the VM first, or
    delete individual chains) and while a job is running. `?repository=` prunes
    only that repository's copy; omitted prunes the orphan from every repository.
    Deletes every backup (always including the last), so it needs `catalog.purge`.
    """
    state = request.app.state
    if not force:
        raise HTTPException(
            HTTPStatus.BAD_REQUEST, "pruning a VM's backups requires ?force=true"
        )
    if find_vm(effective(state), uuid) is not None:
        raise HTTPException(
            409,
            f"VM '{uuid}' is in the config; delete individual chains or "
            "remove the VM first",
        )
    with state.jobs.catalog_write(uuid):
        repos = repositories_or_400(state)
        if repository is not None:
            repository_or_404(state, repository)
        targets = [r for r in repos if repository is None or r.name == repository]
        for r in targets:
            for c in catalog.list_chains(r.dir, uuid):
                drop_chain_anchors(
                    state,
                    uuid,
                    r.dir,
                    catalog.chain_path(r.dir, uuid, c["rotation"], c["chain"]),
                )
        pruned = [r.name for r in targets if catalog.delete_vm_dir(r.dir, uuid)]
    if not pruned:
        raise HTTPException(HTTPStatus.NOT_FOUND, f"no backups on disk for '{uuid}'")
    logger.info(
        "pruned orphan %s in repositories %s (forced) by %s",
        uuid,
        ", ".join(pruned),
        ident.subject,
    )
    audit(state, ident, "catalog.purge", target=uuid, detail=", ".join(pruned))


@router.get(
    "/backups",
    response_model=BackupList,
    dependencies=[Depends(no_filter("uuid", "GET /vms/{uuid}/backups"))],
    responses=errors(400),
)
def list_backups(request: Request, repository: str | None = None) -> dict[str, Any]:
    """The whole catalog: the backup chains on disk (filesystem-derived; works
    without the DB) of every VM, configured or orphaned, in every repository,
    each row tagged `uuid` + `repository`. `?repository=` narrows to one
    repository. One VM's chains are `GET /vms/{uuid}/backups`."""
    state = request.app.state
    repos = repositories_or_400(state)
    targets = [r for r in repos if repository is None or r.name == repository]
    backups: list[dict[str, Any]] = []
    for r in targets:
        for u in catalog.vm_dirs(r.dir):
            rows = catalog.list_chains_all([(r.name, r.dir)], u)
            backups.extend({"uuid": u, **row} for row in rows)
    return {"backups": backups}


@router.get("/vms/{uuid}/backups", response_model=BackupList, responses=errors(400))
def list_vm_backups(
    request: Request, uuid: VmUuid, repository: str | None = None
) -> dict[str, Any]:
    """One VM's backup chains in every repository holding it, configured or
    orphaned; `?repository=` narrows to one. A VM with none lists none."""
    pairs = repositories_for_uuid(request.app.state, uuid)
    if repository is not None:
        pairs = [(n, d) for n, d in pairs if n == repository]
    rows = catalog.list_chains_all(pairs, uuid)
    return {"backups": [{"uuid": uuid, **r} for r in rows]}


@router.delete(
    "/vms/{uuid}/backups/{rotation}/{chain}",
    status_code=HTTPStatus.NO_CONTENT,
    responses=errors(400, 409),
)
def delete_backup(
    request: Request,
    uuid: VmUuid,
    rotation: ChainComponent,
    chain: ChainComponent,
    force: bool = False,
    repository: str | None = None,
    ident: CallerIdentity = Depends(require_perm(Permission.CATALOG_DELETE)),
) -> None:
    """Delete a whole chain. Requires `?force=true`; 409 if a job is running for
    the VM. `?repository=` disambiguates a chain present in several repositories."""
    state = request.app.state
    if not force:
        raise HTTPException(
            HTTPStatus.BAD_REQUEST, "deleting a backup requires ?force=true"
        )
    with state.jobs.catalog_write(uuid):
        repo_name, backup_dir = resolve_chain_repo(
            state, uuid, rotation, chain, repository
        )
        # Deleting a VM's LAST remaining chain is a purge — counted across repos.
        if not ident.has(Permission.CATALOG_PURGE):
            total = len(
                catalog.list_chains_all(repositories_for_uuid(state, uuid), uuid)
            )
            if total <= 1:
                raise HTTPException(
                    403, "catalog.purge required to delete a VM's last backup"
                )
        drop_chain_anchors(
            state,
            uuid,
            backup_dir,
            catalog.chain_path(backup_dir, uuid, rotation, chain),
        )
        if not catalog.delete_chain(backup_dir, uuid, rotation, chain):
            raise HTTPException(
                HTTPStatus.NOT_FOUND, f"no such backup chain {rotation}/{chain}"
            )
    logger.info(
        "deleted backup chain %s/%s of VM %s in repository %s (forced) by %s",
        rotation,
        chain,
        uuid,
        repo_name,
        ident.subject,
    )
    audit(
        state,
        ident,
        "catalog.delete",
        target=uuid,
        detail=f"{rotation}/{chain} @ {repo_name}",
    )


@router.get(
    "/vms/{uuid}/backups/{rotation}/{chain}",
    response_model=ChainDetail,
    responses=errors(400, 409),
)
def backup_detail(
    request: Request,
    uuid: VmUuid,
    rotation: ChainComponent,
    chain: ChainComponent,
    repository: str | None = None,
) -> Any:
    """Detail for one chain: file listing + its dump records; 404 if absent.

    `?repository=` disambiguates when the same rotation/chain exists in more than
    one repository (409 without it)."""
    state = request.app.state
    repo_name, backup_dir = resolve_chain_repo(state, uuid, rotation, chain, repository)
    detail = catalog.chain_detail(
        backup_dir, uuid, rotation, chain, state.config.config.runner.restore_command
    )
    if detail is None:  # resolve_chain_repo confirmed it exists; race → 404
        raise HTTPException(
            HTTPStatus.NOT_FOUND, f"no such backup chain {rotation}/{chain}"
        )
    return {**detail, "repository": repo_name}


@router.get("/vms/{uuid}/storage", response_model=VmStorage, responses=errors(400))
def vm_storage_usage(request: Request, uuid: VmUuid) -> Any:
    """A VM's backup usage: total across repositories + a per-repository breakdown."""
    state = request.app.state
    repos = repositories_or_400(state)
    per_repo: list[dict[str, Any]] = []
    total = 0
    for r in repos:
        used = storage.vm_usage(r.dir, uuid)
        if used:
            per_repo.append({"repository": r.name, "used_bytes": used})
            total += used
    found = find_vm(effective(state), uuid)
    write_repo = state.config.repository_for(found[1]).name if found else None
    return {
        "uuid": uuid,
        "repository": write_repo,  # where new backups go (None for an orphan)
        "total_used_bytes": total,
        "per_repository": per_repo,
    }
