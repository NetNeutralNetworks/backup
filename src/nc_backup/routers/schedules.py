"""Backup schedules: the recurring (cron) read-model and one-off backups.

`GET /schedules` is the read-model behind the UI's Scheduled jobs page: every
VM with a cron `schedule` (joined with the scheduler's next-run times) plus
the pending one-off requests.

A one-off is a backup asked for at a time: a durable request the scheduler
fires then (surviving restart/reload), which `DELETE /schedules/oneoff/{id}`
cancels while pending and `GET /schedules/oneoff/{id}` follows to its job.
`POST /schedules/oneoff` takes one VM and a future time; a backup that starts
now is `POST /vms/{uuid}/backup`. `POST /schedules/oneoff/batch` takes several
VMs, now or later, so the call does not wait for any backup to start.
"""

from __future__ import annotations

import datetime
import uuid as uuidlib
from http import HTTPStatus
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import AfterValidator, BaseModel, Field, field_validator

from ..auth.rbac import Permission
from ..auth.security import CallerIdentity, require_perm
from ..config import Cluster, Vm
from ..jobs.engine import BackupLevel
from .errors import errors
from .common import (
    RequestModel,
    UtcTime,
    VmUuidField,
    audit,
    effective,
    vm_or_404,
)

router = APIRouter(
    prefix="/api/v1",
    tags=["schedules"],
    dependencies=[Depends(require_perm(Permission.ALL_READ))],
)


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


def _future(value: datetime.datetime) -> datetime.datetime:
    if value <= _now():
        raise ValueError("must be in the future")
    return value


FutureTime = Annotated[UtcTime, AfterValidator(_future)]


class OneoffRequest(RequestModel):
    uuid: VmUuidField = Field(description="Canonical UUID of the VM to back up.")
    run_at: FutureTime = Field(description="ISO 8601 time to run at, in the future.")
    level: BackupLevel | None = Field(
        default=None, description="Backup level override; defaults to the VM's type."
    )


class OneoffBatchRequest(RequestModel):
    uuids: list[VmUuidField] = Field(
        min_length=1, max_length=500, description="The VMs to back up, each once."
    )
    # Not nullable: only a time left out means now.
    run_at: FutureTime = Field(
        default=None,
        description="ISO 8601 time to run at, in the future; omitted runs now.",
        json_schema_extra=lambda schema: schema.pop("default", None),
    )
    level: BackupLevel | None = Field(
        default=None, description="Backup level override; defaults to each VM's type."
    )

    @field_validator("uuids")
    @classmethod
    def _unique(cls, uuids: list[str]) -> list[str]:
        if len(set(uuids)) != len(uuids):
            raise ValueError("a VM is listed more than once")
        return uuids


class RecurringSchedule(BaseModel):
    cluster: str
    uuid: str
    name: str | None
    schedule: str  # cron expression
    type: str  # the VM's configured backup type
    next_run: str | None  # None while the scheduler hasn't started the job yet


class Oneoff(BaseModel):
    id: str
    uuid: str
    cluster: str
    name: str | None
    level: str | None
    run_at: str
    status: str = Field(
        description="`pending` until its time; `firing` while its backup is "
        "submitted; then `fired` (a job was queued), `skipped` (the VM was busy), "
        "`missed` (the VM is no longer backed up, or the submission failed) or "
        "`cancelled`."
    )
    requested_by: str | None
    created_at: str
    job_id: str | None = Field(
        description="Its job: reserved while `firing`, when the job may not exist "
        "yet; the queued job once `fired`, the skipped one once `skipped`; "
        "otherwise null."
    )


class ScheduleList(BaseModel):
    recurring: list[RecurringSchedule]
    oneoff: list[Oneoff] = Field(description="Pending one-off backups, soonest first.")


class OneoffBatch(BaseModel):
    oneoffs: list[Oneoff]


def _schedule(
    state: Any,
    ident: CallerIdentity,
    targets: list[tuple[Cluster, Vm]],
    level: str | None,
    run_at: datetime.datetime,
) -> list[dict[str, Any]]:
    """Persist a pending one-off per VM, all or none, and register its trigger."""
    created = _now().isoformat()
    rows = [
        {
            "id": uuidlib.uuid4().hex[:12],
            "uuid": vm.uuid,
            "cluster": cluster.name,
            "name": vm.name,
            "level": level,
            "run_at": run_at.isoformat(),
            "status": "pending",
            "requested_by": ident.subject,
            "created_at": created,
            "job_id": None,
        }
        for cluster, vm in targets
    ]
    try:
        state.jobs.add_oneoff(*rows)
    except RuntimeError as exc:  # history store unavailable
        raise HTTPException(HTTPStatus.SERVICE_UNAVAILABLE, str(exc))
    for row in rows:
        if state.scheduler is not None:
            state.scheduler.schedule_oneoff(row["id"], row["run_at"])
        audit(
            state,
            ident,
            "schedule.oneoff.create",
            target=row["uuid"],
            detail=f"id={row['id']} run_at={row['run_at']}"
            + (f" level={level}" if level else ""),
        )
    return rows


@router.get("/schedules", response_model=ScheduleList)
def list_schedules(request: Request) -> dict[str, Any]:
    """Recurring cron schedules (with next-run times) + pending one-offs."""
    state = request.app.state
    next_runs = state.scheduler.next_runs() if state.scheduler is not None else {}
    recurring = [
        {
            "cluster": cluster.name,
            "uuid": vm.uuid,
            "name": vm.name,
            "schedule": vm.schedule,
            "type": vm.type.value,
            "next_run": next_runs.get(vm.uuid),
        }
        for cluster in effective(state).clusters
        for vm in cluster.vms
        if vm.schedule
    ]
    pending = state.jobs.list_oneoff(status="pending", limit=None)
    return {"recurring": recurring, "oneoff": pending}


@router.post(
    "/schedules/oneoff",
    response_model=Oneoff,
    status_code=HTTPStatus.ACCEPTED,
    responses=errors(404, 503),
)
def create_oneoff(
    request: Request,
    body: OneoffRequest,
    ident: CallerIdentity = Depends(require_perm(Permission.BACKUP_RUN)),
) -> Any:
    """Schedule a backup of one VM for a future time: a pending one-off. A
    backup that starts now is `POST /vms/{uuid}/backup`."""
    state = request.app.state
    target = vm_or_404(state, body.uuid)
    level = body.level.value if body.level else None
    return _schedule(state, ident, [target], level, body.run_at)[0]


@router.post(
    "/schedules/oneoff/batch",
    response_model=OneoffBatch,
    status_code=HTTPStatus.ACCEPTED,
    responses=errors(404, 503),
)
def create_oneoff_batch(
    request: Request,
    body: OneoffBatchRequest,
    ident: CallerIdentity = Depends(require_perm(Permission.BACKUP_RUN)),
) -> Any:
    """Back up several VMs, now or at a future `run_at`: one pending one-off
    each, which the scheduler fires. An unknown VM refuses the whole request
    (404). A VM that is busy or can't start when its turn comes shows as a
    skipped or failed job."""
    state = request.app.state
    targets = [vm_or_404(state, uuid) for uuid in body.uuids]
    level = body.level.value if body.level else None
    return {"oneoffs": _schedule(state, ident, targets, level, body.run_at or _now())}


@router.get("/schedules/oneoff/{oneoff_id}", response_model=Oneoff)
def get_oneoff(request: Request, oneoff_id: str) -> Any:
    """One one-off, whatever its status, with the job it led to; 404 unknown."""
    row = request.app.state.jobs.get_oneoff(oneoff_id)
    if row is None:
        raise HTTPException(HTTPStatus.NOT_FOUND, f"unknown one-off '{oneoff_id}'")
    return row


@router.delete(
    "/schedules/oneoff/{oneoff_id}",
    status_code=HTTPStatus.NO_CONTENT,
    responses=errors(409),
)
async def cancel_oneoff(
    request: Request,
    oneoff_id: str,
    ident: CallerIdentity = Depends(require_perm(Permission.BACKUP_RUN)),
) -> None:
    """Cancel a still-pending one-off; 404 unknown, 409 if already run/cancelled."""
    state = request.app.state
    if not state.jobs.cancel_oneoff(oneoff_id):
        existing = state.jobs.get_oneoff(oneoff_id)
        if existing is None:
            raise HTTPException(HTTPStatus.NOT_FOUND, f"unknown one-off '{oneoff_id}'")
        raise HTTPException(
            HTTPStatus.CONFLICT, f"one-off '{oneoff_id}' is {existing['status']}"
        )
    if state.scheduler is not None:
        state.scheduler.unschedule_oneoff(oneoff_id)
    audit(state, ident, "schedule.oneoff.cancel", target=oneoff_id)
