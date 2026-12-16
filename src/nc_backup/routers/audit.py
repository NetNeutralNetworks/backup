"""The audit log: who performed which mutating action (RBAC accountability).

Rows are appended by mutating handlers via `common.audit`; this endpoint reads
them back. Gated on `audit.read` (the admin preset; grant it to an auditor role
to allow read-only oversight). Operational history only — losing it never
affects backups (SPEC §14).
"""

from __future__ import annotations

import contextlib
from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from fastapi.sse import EventSourceResponse
from pydantic import BaseModel

from ..auth.rbac import Permission
from ..auth.security import require_perm

router = APIRouter(prefix="/api/v1", tags=["audit"])


class AuditRow(BaseModel):
    id: int
    ts: str
    actor: str
    mechanism: str  # how the actor authenticated (cert CN / assertion / local)
    action: str  # dotted verb, e.g. config.update, job.restore.start
    target: str | None
    detail: str | None


class AuditList(BaseModel):
    audit: list[AuditRow]


@router.get(
    "/audit",
    response_model=AuditList,
    dependencies=[Depends(require_perm(Permission.AUDIT_READ))],
)
def list_audit(
    request: Request,
    actor: str | None = None,
    action: str | None = None,
    category: str | None = None,
    since: str | None = None,
    until: str | None = None,
    limit: int = Query(100, ge=1, le=500, description="Max rows (newest first)."),
) -> dict[str, Any]:
    """Audit rows newest-first, filtered by actor/action/category/since/until.

    `actor` is a case-insensitive substring match; `action` is exact;
    `category` matches the action's dotted prefix (`config` → `config.*`).
    """
    rows = request.app.state.jobs.list_audit(
        actor=actor,
        action=action,
        category=category,
        since=since,
        until=until,
        limit=limit,
    )
    return {"audit": rows}


@router.get(
    "/audit/stream",
    response_class=EventSourceResponse,
    dependencies=[Depends(require_perm(Permission.AUDIT_READ))],
)
async def stream_audit(request: Request) -> Any:
    """SSE of audit rows as they are appended (one `data:` event per new row)."""
    async with contextlib.aclosing(request.app.state.jobs.audit_events()) as events:
        async for event in events:
            yield event
