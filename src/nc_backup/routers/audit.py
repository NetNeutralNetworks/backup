"""The audit log: who performed which mutating action (RBAC accountability).

Rows are appended by mutating handlers via `common.audit`; this endpoint reads
them back. Gated on `audit.read` (the admin preset; grant it to an auditor role
to allow read-only oversight). Operational history only — losing it never
affects backups (SPEC §14).
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.sse import EventSourceResponse

from ..rbac import Permission
from ..security import require_perm

router = APIRouter(prefix="/api/v1")


@router.get("/audit", dependencies=[Depends(require_perm(Permission.AUDIT_READ))])
def list_audit(
    request: Request,
    actor: str | None = None,
    action: str | None = None,
    category: str | None = None,
    since: str | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    """Audit rows newest-first, filtered by actor/action/category/since.

    `category` matches the action's dotted prefix (`config` → `config.*`).
    """
    return request.app.state.jobs.list_audit(
        actor=actor, action=action, category=category, since=since, limit=limit
    )


@router.get(
    "/audit/stream",
    response_class=EventSourceResponse,
    dependencies=[Depends(require_perm(Permission.AUDIT_READ))],
)
async def stream_audit(request: Request) -> Any:
    """SSE of audit rows as they are appended (one `data:` event per new row)."""
    async for event in request.app.state.jobs.audit_events():
        yield event
