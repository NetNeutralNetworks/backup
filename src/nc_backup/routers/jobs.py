"""Job history, logs and SSE streaming, and the backup and verify triggers."""

from __future__ import annotations

import contextlib
from http import HTTPStatus
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import PlainTextResponse
from fastapi.sse import EventSourceResponse
from pydantic import BaseModel, Field

from ..auth.rbac import Permission
from ..auth.security import CallerIdentity, require_perm
from ..config import Cluster
from ..jobs.engine import BackupLevel
from .errors import errors
from .common import (
    Cursor,
    RequestModel,
    Since,
    Until,
    ChainComponent,
    JobCommand,
    VmUuid,
    VmUuidFilter,
    audit,
    effective,
    find_vm,
    orphan_vm,
    sse_events,
    strip_commands_unless_exposed,
    vm_or_404,
)

router = APIRouter(
    prefix="/api/v1",
    tags=["jobs"],
    dependencies=[Depends(require_perm(Permission.ALL_READ))],
)


JobKind = Literal["backup", "restore", "verify", "mount"]
# A mount is a job too: `mapping` while it opens, `ready` while browsable,
# `closed` once unmapped.
JobStatus = Literal[
    "queued",
    "running",
    "cancelling",
    "succeeded",
    "failed",
    "cancelled",
    "skipped",
    "interrupted",
    "mapping",
    "ready",
    "closed",
]


class JobRecord(BaseModel):
    """One job, live or from history. History rows carry no `name` (the UI maps
    uuid → name itself); `commands` appears only in per-job detail, and only
    when `api.expose_commands` allows."""

    id: str
    uuid: str | None = None
    name: str | None = None
    cluster: str | None = None
    hypervisor: str | None = None
    kind: JobKind | None = None
    level: str | None = None
    engine: str | None = None  # virtnbd | rbd; None when the job never got to it
    status: JobStatus | None = None
    created_at: str | None = None
    started_at: str | None = None
    ended_at: str | None = None
    exit_code: int | None = None
    error: str | None = None
    requested_by: str | None = None
    chain_intact: bool | None = None
    commands: list[JobCommand] | None = None


class JobPage(BaseModel):
    jobs: list[JobRecord]
    next_cursor: str | None  # set on a full page; pass back for the next one


class CancelAck(BaseModel):
    status: str  # "cancelling"
    id: str


class BackupRequest(RequestModel):
    level: BackupLevel | None = Field(
        default=None, description="Backup level override; defaults to the VM's type."
    )


class VerifyRequest(RequestModel):
    rotation: ChainComponent | None = None  # chain to verify; default = latest
    chain: ChainComponent | None = None
    repository: str | None = None  # disambiguates a chain present in several repos


def _require_job(request: Request, job_id: str) -> None:
    """404 if a job is neither live nor in history. Runs as a dependency (before the
    SSE stream starts) so the 404 is a real response, not an error mid-stream."""
    jobs = request.app.state.jobs
    if jobs.get(job_id) is None and jobs.record(job_id) is None:
        raise HTTPException(HTTPStatus.NOT_FOUND, f"unknown job '{job_id}'")


@router.get("/jobs", response_model=JobPage, response_model_exclude_unset=True)
def list_jobs(
    request: Request,
    status: JobStatus | None = Query(None, description="Filter by job status."),
    kind: JobKind | None = Query(None, description="Filter by job kind."),
    uuid: VmUuidFilter = None,
    since: Since = None,
    until: Until = None,
    limit: int = Query(50, ge=1, le=500, description="Max rows (newest first)."),
    cursor: Cursor = None,
) -> dict[str, Any]:
    """Global job history, newest first; filter + keyset-paginate via query params.

    Filter by VM with `?uuid=<vm-uuid>`. A full page carries `next_cursor` —
    pass it back to fetch the next (older) page."""
    rows = request.app.state.jobs.history(
        status=status,
        kind=kind,
        uuid=uuid,
        since=since,
        until=until,
        limit=limit,
        cursor=cursor,
    )
    next_cursor = None
    if len(rows) == limit:  # a full page — there may be more
        last = rows[-1]
        next_cursor = f"{last['created_at']}|{last['id']}"
    return {"jobs": rows, "next_cursor": next_cursor}


@router.get("/jobs/stream", response_class=EventSourceResponse)
async def stream_jobs(request: Request) -> Any:
    """SSE of global job lifecycle events (queued/started/finished)."""
    # Registered before `/jobs/{job_id}` so the static path isn't read as a job id.
    async with contextlib.aclosing(request.app.state.jobs.events()) as events:
        async for event in events:
            yield event


# exclude_unset: history rows carry no `name`, and `commands` is stripped when
# `api.expose_commands` is off — absent keys must stay absent, not become null.
@router.get(
    "/jobs/{job_id}", response_model=JobRecord, response_model_exclude_unset=True
)
def get_job(request: Request, job_id: str) -> Any:
    """Get one job (live or from history), incl. executed commands; 404 if unknown."""
    state = request.app.state
    record = state.jobs.record(job_id)
    if record is None:
        raise HTTPException(HTTPStatus.NOT_FOUND, f"unknown job '{job_id}'")
    return strip_commands_unless_exposed(state, record)


@router.post(
    "/jobs/{job_id}/cancel",
    response_model=CancelAck,
    status_code=HTTPStatus.ACCEPTED,
    responses=errors(409),
)
async def cancel_job(
    request: Request,
    job_id: str,
    ident: CallerIdentity = Depends(require_perm(Permission.JOB_CANCEL)),
) -> Any:
    """Cancel a queued or running job; 404 unknown, 409 already finished."""
    result = await request.app.state.jobs.cancel(job_id)
    if result is None:
        raise HTTPException(HTTPStatus.NOT_FOUND, f"unknown job '{job_id}'")
    if result is False:
        raise HTTPException(HTTPStatus.CONFLICT, f"job '{job_id}' has already finished")
    job = request.app.state.jobs.get(job_id)
    audit(
        request.app.state,
        ident,
        "job.cancel",
        target=job_id,
        detail=f"{job.kind} of {job.uuid}" if job is not None else None,
    )
    return {"status": "cancelling", "id": job_id}


@router.get("/jobs/{job_id}/log", response_class=PlainTextResponse)
def get_job_log(request: Request, job_id: str, offset: int = Query(0, ge=0)) -> str:
    """Stored log text for a job; `?offset=` returns from that char (poll fallback)."""
    text = request.app.state.jobs.read_log(job_id)
    if text is None:
        raise HTTPException(HTTPStatus.NOT_FOUND, f"unknown job '{job_id}'")
    return text[offset:]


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
    source = (
        state.jobs.event_stream(job) if job is not None else state.jobs.replay(job_id)
    )
    async with contextlib.aclosing(sse_events(state, source)) as events:
        async for event in events:
            yield event


@router.post(
    "/vms/{uuid}/backup",
    response_model=JobRecord,
    response_model_exclude_unset=True,
    status_code=HTTPStatus.ACCEPTED,
    responses=errors(409),
)
async def trigger_backup(
    request: Request,
    uuid: VmUuid,
    body: BackupRequest | None = None,
    ident: CallerIdentity = Depends(require_perm(Permission.BACKUP_RUN)),
) -> Any:
    """Back a VM up now and answer with its queued job. 409 if busy. The job
    finds its VM itself: a backup that can't start shows as a failed job."""
    state = request.app.state
    cluster, vm = vm_or_404(state, uuid)
    level = body.level.value if body and body.level else None
    job = await state.jobs.submit_backup(
        cluster,
        vm,
        level,
        requested_by=ident.subject,
        accepted=lambda job: audit(
            state,
            ident,
            "job.backup.start",
            target=uuid,
            detail=f"job={job.id}" + (f" level={level}" if level else ""),
        ),
    )
    return strip_commands_unless_exposed(state, job.summary())


@router.post(
    "/vms/{uuid}/verify",
    response_model=JobRecord,
    response_model_exclude_unset=True,
    status_code=HTTPStatus.ACCEPTED,
    responses=errors(400, 409),
)
async def trigger_verify(
    request: Request,
    uuid: VmUuid,
    body: VerifyRequest | None = None,
    ident: CallerIdentity = Depends(require_perm(Permission.BACKUP_RUN)),
) -> Any:
    """Verify a VM's backup chain against its checksums; default = latest. 409 if busy.

    Works for orphaned backups too (VM removed from config but data on disk).
    """
    state = request.app.state
    body = body or VerifyRequest()
    found = find_vm(effective(state), uuid)
    if found is not None:
        cluster, vm = found
    else:
        cluster, vm = Cluster(name="(orphan)"), orphan_vm(state, uuid)
    try:
        job = await state.jobs.submit_verify(
            cluster,
            vm,
            rotation=body.rotation,
            chain=body.chain,
            repository=body.repository,
            requested_by=ident.subject,
            accepted=lambda job: audit(
                state, ident, "job.verify.start", target=uuid, detail=f"job={job.id}"
            ),
        )
    except ValueError as exc:
        raise HTTPException(HTTPStatus.BAD_REQUEST, str(exc))
    return strip_commands_unless_exposed(state, job.summary())
