"""Backup schedules: recurring (cron) read-model + one-off (future) backups.

`GET /schedules` is the read-model behind the UI's Scheduled jobs page: every
VM with a cron `schedule` (joined with the scheduler's next-run times) plus the
pending/recent one-off requests.

A one-off unifies "run now" and "run later" behind one endpoint: `POST
/schedules/oneoff` with no (or a past) `run_at` submits the backup immediately as
a normal tracked job, while a future `run_at` persists a durable pending request
the scheduler fires at that time (surviving restart/reload) and that
`DELETE /schedules/oneoff/{id}` can cancel while still pending.

`POST /schedules/oneoff/batch` takes several VMs. Each becomes a pending
request whatever its `run_at`, so the call does not wait for any backup to start.
"""

from __future__ import annotations

import datetime
import uuid as uuidlib
from http import HTTPStatus
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field, field_validator

from ..auth.rbac import Permission
from ..auth.security import CallerIdentity, require_perm
from ..config import Cluster, Vm
from ..jobs.engine import BackupLevel
from .common import (
    VmUuidField,
    audit,
    effective,
    strip_commands_unless_exposed,
    vm_or_404,
)
from .jobs import JobRecord

router = APIRouter(
    prefix="/api/v1",
    tags=["schedules"],
    dependencies=[Depends(require_perm(Permission.ALL_READ))],
)


class OneoffRequest(BaseModel):
    uuid: VmUuidField = Field(description="Canonical UUID of the VM to back up.")
    run_at: str | None = Field(
        default=None,
        description="ISO 8601 time to run at; omitted or in the past runs immediately.",
    )
    level: BackupLevel | None = Field(
        default=None, description="Backup level override; defaults to the VM's type."
    )


class OneoffBatchRequest(BaseModel):
    uuids: list[VmUuidField] = Field(
        min_length=1, max_length=500, description="The VMs to back up, each once."
    )
    run_at: str | None = Field(
        default=None,
        description="ISO 8601 time to run at; omitted or in the past runs now.",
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
    status: str  # pending | fired | missed | skipped | cancelled
    requested_by: str | None
    created_at: str
    job_id: str | None = Field(
        description="Reserved while firing. The job may not exist until submission completes."
    )


class ScheduleList(BaseModel):
    recurring: list[RecurringSchedule]
    oneoff: list[Oneoff] = Field(description="Pending one-off backups, soonest first.")


class OneoffBatch(BaseModel):
    oneoffs: list[Oneoff]


class OneoffOutcome(BaseModel):
    """Immediate runs carry the started job; future ones the persisted one-off."""

    mode: str  # started | scheduled
    job: JobRecord | None = None
    oneoff: Oneoff | None = None


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


def _parse_run_at(run_at: str) -> datetime.datetime:
    """ISO run_at → tz-aware UTC datetime; raises 400 on an unparseable value."""
    try:
        dt = datetime.datetime.fromisoformat(run_at)
    except ValueError:
        raise HTTPException(
            HTTPStatus.BAD_REQUEST, f"invalid run_at (expected ISO 8601): {run_at!r}"
        )
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.UTC)
    return dt.astimezone(datetime.UTC)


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
    pending = state.jobs.list_oneoff(status="pending", limit=1000)
    return {"recurring": recurring, "oneoff": pending}


# exclude_unset: the outcome carries `job` or `oneoff`, never a null other half.
@router.post(
    "/schedules/oneoff",
    response_model=OneoffOutcome,
    status_code=HTTPStatus.ACCEPTED,
    response_model_exclude_unset=True,
)
async def create_oneoff(
    request: Request,
    body: OneoffRequest,
    ident: CallerIdentity = Depends(require_perm(Permission.BACKUP_RUN)),
) -> Any:
    """Run a backup now (no/past `run_at`) or schedule one for a future time.

    An immediate run returns its queued job, which finds its VM itself: one
    that can't start shows as a failed job. A future run persists a pending
    one-off (409 if the VM is busy only applies to the immediate path)."""
    state = request.app.state
    cluster, vm = vm_or_404(state, body.uuid)
    level = body.level.value if body.level else None

    run_at = _parse_run_at(body.run_at) if body.run_at else None
    if run_at is None or run_at <= _now():
        # Immediate: a normal tracked backup (JobConflict → 409 via app handler).
        job = await state.jobs.submit_backup(
            cluster, vm, level, requested_by=ident.subject
        )
        audit(
            state,
            ident,
            "job.backup.start",
            target=body.uuid,
            detail=f"job={job.id}" + (f" level={level}" if level else ""),
        )
        return {
            "mode": "started",
            "job": strip_commands_unless_exposed(state, job.summary()),
        }

    # Future: persist a durable pending request and register its trigger.
    (row,) = _schedule(state, ident, [(cluster, vm)], level, run_at)
    return {"mode": "scheduled", "oneoff": row}


@router.post(
    "/schedules/oneoff/batch",
    response_model=OneoffBatch,
    status_code=HTTPStatus.ACCEPTED,
)
def create_oneoff_batch(
    request: Request,
    body: OneoffBatchRequest,
    ident: CallerIdentity = Depends(require_perm(Permission.BACKUP_RUN)),
) -> Any:
    """Back up several VMs, now or at `run_at`: one pending one-off each, which
    the scheduler fires. An unknown VM refuses the whole request (404). A VM
    that is busy or can't start when its turn comes shows as a skipped or
    failed job."""
    state = request.app.state
    targets = [vm_or_404(state, uuid) for uuid in body.uuids]
    run_at = _parse_run_at(body.run_at) if body.run_at else _now()
    level = body.level.value if body.level else None
    return {"oneoffs": _schedule(state, ident, targets, level, max(run_at, _now()))}


@router.delete("/schedules/oneoff/{oneoff_id}", status_code=HTTPStatus.NO_CONTENT)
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
