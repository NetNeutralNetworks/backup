"""Backup/restore triggers, VM location, job history and SSE streaming."""

from __future__ import annotations

import asyncio
import dataclasses
import enum
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import PlainTextResponse
from fastapi.sse import EventSourceResponse
from pydantic import BaseModel

from .. import catalog, discovery
from ..discovery import DomainAmbiguous, DomainNotFound, HostKeyUnverified
from ..engine import BackupLevel
from ..config import Cluster, Vm
from ..rbac import Permission
from ..security import CallerIdentity, require_perm
from .common import audit, find_vm, index_by, repositories_for_uuid

router = APIRouter(
    prefix="/api/v1", dependencies=[Depends(require_perm(Permission.ALL_READ))]
)


class BackupRequest(BaseModel):
    level: BackupLevel | None = None  # overrides the VM's default type


class RestoreMode(str, enum.Enum):
    FILES_ONLY = "files_only"
    DEFINE = "define"


class RestoreRequest(BaseModel):
    pool: str  # a listed libvirt storage pool; images land in <pool>/<uuid>
    rotation: str | None = None  # chain to restore from; default = latest
    chain: str | None = None
    repository: str | None = None  # disambiguates a chain present in several repos
    until: str | None = None  # point-in-time: restore up to this checkpoint
    target_cluster: str | None = None  # default: the VM's own cluster
    target_hypervisor: str | None = (
        None  # default: current owner, else first in cluster
    )
    mode: RestoreMode = RestoreMode.DEFINE
    redefine: bool = False  # define over the original domain name (default: isolated)
    disks: list[str] = []  # files-only: restore just these target devs ([] = all)


@router.post("/vms/{uuid}/backup", status_code=202)
async def trigger_backup(
    request: Request,
    uuid: str,
    body: BackupRequest | None = None,
    ident: CallerIdentity = Depends(require_perm(Permission.BACKUP_RUN)),
) -> Any:
    """Start a backup of a VM (optional `level` overrides its type); 409 if busy."""
    state = request.app.state
    found = find_vm(state.config, uuid)
    if found is None:
        raise HTTPException(404, f"unknown VM '{uuid}'")
    cluster, vm = found
    level = body.level.value if body and body.level else None
    try:
        job = await state.jobs.submit_backup(
            cluster, vm, level, requested_by=ident.subject
        )
    except DomainNotFound as exc:
        raise HTTPException(404, str(exc))
    except (DomainAmbiguous, HostKeyUnverified) as exc:
        raise HTTPException(409, str(exc))
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    audit(
        state,
        ident,
        "job.backup.start",
        target=uuid,
        detail=f"job={job.id}" + (f" level={level}" if level else ""),
    )
    return job.summary()


@router.get("/vms/{uuid}/location")
async def vm_location(request: Request, uuid: str) -> Any:
    """Find which hypervisor currently defines the VM (via virsh discovery)."""
    state = request.app.state
    found = find_vm(state.config, uuid)
    if found is None:
        raise HTTPException(404, f"unknown VM '{uuid}'")
    cluster, _ = found
    runner_cfg = state.config.config.runner
    try:
        loc = await asyncio.to_thread(
            discovery.locate,
            cluster.hypervisors,
            uuid,
            runner_cfg.virsh_command,
            timeout=runner_cfg.discovery_timeout,
            ssh_dir=state.config.config.system.qemu_ssh,
            tls_dir=state.config.config.system.qemu_tls,
        )
    except DomainNotFound as exc:
        raise HTTPException(404, str(exc))
    except (DomainAmbiguous, HostKeyUnverified) as exc:
        raise HTTPException(409, str(exc))
    return {
        "cluster": cluster.name,
        "hypervisor": loc.hypervisor.name,
        "name": loc.name,
        "state": loc.state,
    }


def _orphan_vm(state: Any, uuid: str) -> Vm:
    """Build a Vm from an orphan's backup metadata (backups on disk, gone from
    config). Raises 404 if the uuid has no backups anywhere."""
    repos = repositories_for_uuid(state, uuid)  # every repo holding the orphan
    if not repos:
        raise HTTPException(404, f"unknown VM '{uuid}' and no backups on disk")
    meta = catalog.read_meta(repos[0][1], uuid) or {}  # first repo's meta.json
    last_name = meta.get("name")
    return Vm(
        uuid=uuid,
        name=last_name if isinstance(last_name, str) else None,
        raw=bool(meta.get("raw", False)),
    )


def _restore_target_vm(
    state: Any,
    uuid: str,
    target_cluster: str | None,
    target_hypervisor: str | None,
) -> tuple[Cluster, Vm]:
    """Resolve (target cluster, vm) for a restore or pool listing of `uuid`.

    An explicit `target_cluster` picks where the restore lands, so a VM can be
    restored onto a cluster other than its own; the vm's identity (name/raw)
    still comes from its config entry or, for an orphan, its backup metadata.

    Without `target_cluster`: a configured VM uses its own cluster; an orphan
    (gone from config) borrows one via an unambiguous `target_hypervisor`.
    Raises HTTPException per the API contract.
    """
    found = find_vm(state.config, uuid)
    home, vm = found if found is not None else (None, _orphan_vm(state, uuid))

    if target_cluster is not None:
        idx = index_by(state.config.clusters, "name", target_cluster)
        if idx < 0:
            raise HTTPException(400, f"unknown cluster '{target_cluster}'")
        return state.config.clusters[idx], vm
    if home is not None:
        return home, vm

    # Orphan without an explicit cluster: borrow one via the target hypervisor.
    if not target_hypervisor:
        raise HTTPException(
            400,
            "restoring an orphaned VM requires 'target_cluster' or 'target_hypervisor'",
        )
    matches = [
        (c, h)
        for c in state.config.clusters
        for h in c.hypervisors
        if h.name == target_hypervisor
    ]
    if not matches:
        raise HTTPException(400, f"unknown hypervisor '{target_hypervisor}'")
    if len(matches) > 1:
        raise HTTPException(
            409,
            f"hypervisor name '{target_hypervisor}' exists in multiple clusters: "
            f"{', '.join(c.name for c, _ in matches)}",
        )
    return matches[0][0], vm


@router.get(
    "/vms/{uuid}/restore-pools",
    dependencies=[Depends(require_perm(Permission.RESTORE_RUN))],
)
async def list_restore_pools(
    request: Request,
    uuid: str,
    target_cluster: str | None = None,
    target_hypervisor: str | None = None,
) -> list[Any]:
    """Filesystem storage pools on the VM's restore-target hypervisor.

    These are the valid choices for a restore's `pool`: only dir/fs/netfs pools
    (those with a writable target path) are returned. `?target_cluster=` picks
    the cluster (default: the VM's own) and `?target_hypervisor=` the host within
    it (required for an orphan without a cluster; else defaults to the restore
    target).
    """
    state = request.app.state
    cluster, vm = _restore_target_vm(state, uuid, target_cluster, target_hypervisor)
    try:
        pools = await state.jobs.list_restore_pools(cluster, vm, target_hypervisor)
    except discovery.PoolQueryError as exc:
        raise HTTPException(502, str(exc))
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return [dataclasses.asdict(p) for p in pools]


@router.post("/vms/{uuid}/restore", status_code=202)
async def trigger_restore(
    request: Request,
    uuid: str,
    body: RestoreRequest,
    ident: CallerIdentity = Depends(require_perm(Permission.RESTORE_RUN)),
) -> Any:
    """Restore a VM's backup chain into a libvirt storage pool; 409 if busy.

    Images are reconstructed under `<pool target path>/<uuid>` on the target
    hypervisor — never an arbitrary caller-supplied path. `pool` must be one of
    `GET /vms/{uuid}/restore-pools`. `target_cluster` restores onto a cluster
    other than the VM's own (default: its own). Also restores *orphans* (backups
    on disk whose VM was deleted from config), which require an explicit
    `target_cluster` or `target_hypervisor`. The restored domain is isolated by
    default: it is defined under a unique `<name>-restored-<timestamp>` name so
    repeated restores don't clash. `redefine` overwrites the original name.
    """
    state = request.app.state
    cluster, vm = _restore_target_vm(
        state, uuid, body.target_cluster, body.target_hypervisor
    )
    try:
        job = await state.jobs.submit_restore(
            cluster,
            vm,
            pool=body.pool,
            rotation=body.rotation,
            chain=body.chain,
            repository=body.repository,
            until=body.until,
            target_hypervisor=body.target_hypervisor,
            mode=body.mode.value,
            redefine=body.redefine,
            disks=body.disks,
            requested_by=ident.subject,
        )
    except discovery.PoolNotFound as exc:
        raise HTTPException(400, str(exc))
    except discovery.PoolQueryError as exc:
        raise HTTPException(502, str(exc))
    except HostKeyUnverified as exc:
        raise HTTPException(409, str(exc))
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    audit(
        state,
        ident,
        "job.restore.start",
        target=uuid,
        detail=(
            f"job={job.id} mode={body.mode.value} pool={body.pool} "
            f"target={cluster.name}/{body.target_hypervisor or '-'}"
        ),
    )
    return job.summary()


class VerifyRequest(BaseModel):
    rotation: str | None = None  # chain to verify; default = latest
    chain: str | None = None
    repository: str | None = None  # disambiguates a chain present in several repos


@router.post("/vms/{uuid}/verify", status_code=202)
async def trigger_verify(
    request: Request,
    uuid: str,
    body: VerifyRequest | None = None,
    ident: CallerIdentity = Depends(require_perm(Permission.BACKUP_RUN)),
) -> Any:
    """Verify a VM's backup chain (`virtnbdrestore -o verify`); default = latest. 409 if busy.

    Works for orphaned backups too (VM removed from config but data on disk).
    """
    state = request.app.state
    body = body or VerifyRequest()
    found = find_vm(state.config, uuid)
    if found is not None:
        cluster, vm = found
    else:
        repos = repositories_for_uuid(state, uuid)
        if not repos:
            raise HTTPException(404, f"unknown VM '{uuid}' and no backups on disk")
        meta = catalog.read_meta(repos[0][1], uuid) or {}
        last_name = meta.get("name")
        cluster = Cluster(name="(orphan)")
        vm = Vm(uuid=uuid, name=last_name if isinstance(last_name, str) else None)
    try:
        job = await state.jobs.submit_verify(
            cluster,
            vm,
            rotation=body.rotation,
            chain=body.chain,
            repository=body.repository,
            requested_by=ident.subject,
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    audit(state, ident, "job.verify.start", target=uuid, detail=f"job={job.id}")
    return job.summary()


@router.get("/jobs")
def list_jobs(
    request: Request,
    status: str | None = None,
    type: str | None = None,
    uuid: str | None = None,
    since: str | None = None,
    until: str | None = None,
    limit: int = Query(50, ge=1, le=500),
    cursor: str | None = None,
) -> list[Any]:
    """Global job history, newest first; filter + keyset-paginate via query params."""
    return request.app.state.jobs.history(
        status=status,
        kind=type,
        uuid=uuid,
        since=since,
        until=until,
        limit=limit,
        cursor=cursor,
    )


@router.get("/vms/{uuid}/jobs")
def list_vm_jobs(
    request: Request,
    uuid: str,
    status: str | None = None,
    type: str | None = None,
    limit: int = Query(50, ge=1, le=500),
    cursor: str | None = None,
) -> list[Any]:
    """Job history for one VM (same filters/pagination as /jobs)."""
    return request.app.state.jobs.history(
        uuid=uuid, status=status, kind=type, limit=limit, cursor=cursor
    )


@router.get("/jobs/{job_id}")
def get_job(request: Request, job_id: str) -> Any:
    """Get one job (live or from history), incl. executed commands; 404 if unknown."""
    state = request.app.state
    record = state.jobs.record(job_id)
    if record is None:
        raise HTTPException(404, f"unknown job '{job_id}'")
    if not state.config.config.api.expose_commands:
        record.pop("commands", None)
    return record


@router.get("/jobs/{job_id}/log", response_class=PlainTextResponse)
def get_job_log(request: Request, job_id: str, offset: int = Query(0, ge=0)) -> str:
    """Stored log text for a job; `?offset=` returns from that char (poll fallback)."""
    text = request.app.state.jobs.read_log(job_id)
    if text is None:
        raise HTTPException(404, f"unknown job '{job_id}'")
    return text[offset:]


def _require_job(request: Request, job_id: str) -> None:
    """404 if a job is neither live nor in history. Runs as a dependency (before the
    SSE stream starts) so the 404 is a real response, not an error mid-stream."""
    jobs = request.app.state.jobs
    if jobs.get(job_id) is None and jobs.record(job_id) is None:
        raise HTTPException(404, f"unknown job '{job_id}'")


@router.get(
    "/jobs/{job_id}/stream",
    response_class=EventSourceResponse,
    dependencies=[Depends(_require_job)],
)
async def stream_job(request: Request, job_id: str) -> Any:
    """SSE of a job's output + status: live if running, else replay from disk.

    Each yielded dict is JSON-encoded by FastAPI into a `data:` line, so the wire
    payload is `data: {"type": ..., "data": ...}`.
    """
    state = request.app.state
    job = state.jobs.get(job_id)
    expose_commands = state.config.config.api.expose_commands
    source = (
        state.jobs.event_stream(job) if job is not None else state.jobs.replay(job_id)
    )
    async for kind, data in source:
        if kind == "command" and not expose_commands:
            continue
        yield {"type": kind, "data": data}


@router.get("/jobs/stream", response_class=EventSourceResponse)
async def stream_jobs(request: Request) -> Any:
    """SSE of global job lifecycle events (queued/started/finished)."""
    async for event in request.app.state.jobs.events():
        yield event


@router.post("/jobs/{job_id}/cancel", status_code=202)
async def cancel_job(
    request: Request,
    job_id: str,
    ident: CallerIdentity = Depends(require_perm(Permission.JOB_CANCEL)),
) -> Any:
    """Request cancellation of a running job; 404 unknown, 409 already finished."""
    result = await request.app.state.jobs.cancel(job_id)
    if result is None:
        raise HTTPException(404, f"unknown job '{job_id}'")
    if result is False:
        raise HTTPException(409, f"job '{job_id}' has already finished")
    job = request.app.state.jobs.get(job_id)
    audit(
        request.app.state,
        ident,
        "job.cancel",
        target=job_id,
        detail=f"{job.kind} of {job.uuid}" if job is not None else None,
    )
    return {"status": "cancelling", "id": job_id}
