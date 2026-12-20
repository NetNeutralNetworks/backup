"""Read-only file-restore mounts: open a backup chain as a browsable mount,
list directories, download a file or a selection of files/folders, then close it.

Mount ids are globally unique, so the family lives at `/mounts` — the owning VM
is a request-body field on open and a `?uuid=` filter on the listing, not a
path prefix. The heavy lifting (mapping the chain, mounting, path-containment)
lives in `MountManager` (`app.state.mounts`); these endpoints are a thin HTTP
surface. `MountError` and its subclasses are translated to status codes by an
exception handler registered in `api.create_api_app`.
"""

from __future__ import annotations

from typing import Any

import contextlib
import posixpath
import re
from http import HTTPStatus

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.sse import EventSourceResponse
from pydantic import BaseModel

from ..repository.mount import MountNotFound, tar_gz_stream
from ..auth.rbac import Permission
from ..auth.security import CallerIdentity, require_perm
from .errors import errors
from .common import (
    RequestModel,
    ChainComponent,
    JobCommand,
    VmUuidField,
    VmUuidFilter,
    audit,
    effective,
    find_vm,
    resolve_chain_repo,
    sse_events,
    strip_commands_unless_exposed,
)

router = APIRouter(
    prefix="/api/v1",
    tags=["mounts"],
    dependencies=[Depends(require_perm(Permission.ALL_READ))],
)

# Opening a mount and reading its files (ls/download) all need mount.run;
# listing/detail/stream are covered by the read baseline.
_MOUNT_RUN = [Depends(require_perm(Permission.MOUNT_RUN))]


class MountRequest(RequestModel):
    uuid: VmUuidField  # canonical UUID of the VM whose chain to mount
    rotation: ChainComponent  # the chain's rotation-period folder
    chain: ChainComponent  # the chain folder
    point: str | None = None  # restore-point checkpoint; default = latest state
    disk: str | None = None  # target dev to map; default = the chain's first disk
    repository: str | None = None  # disambiguates a chain present in several repos


class MountRoot(BaseModel):
    """A mounted filesystem under the mount root (one dir per partition)."""

    name: str
    fstype: str


class MountSummary(BaseModel):
    id: str
    uuid: str
    rotation: str
    chain: str
    disk: str
    point: str | None
    device: str
    status: str  # mapping | ready | failed | closed
    error: str | None
    created_at: str
    roots: list[MountRoot]


class MountList(BaseModel):
    mounts: list[MountSummary]


class MountDetail(MountSummary):
    commands: list[JobCommand] | None = None  # only when api.expose_commands allows
    log: list[str]


class LsEntry(BaseModel):
    name: str
    type: str  # dir | file | other (other = unreadable / out-of-root symlink)
    size: int | None
    modified: str | None = None
    fstype: str | None = None  # only on the mount-root listing


class LsResult(BaseModel):
    path: str
    entries: list[LsEntry]


def _vm_or_404(request: Request, uuid: str) -> None:
    if find_vm(effective(request.app.state), uuid) is None:
        raise MountNotFound(f"unknown VM '{uuid}'")


def _mount_or_404(request: Request, mount_id: str) -> Any:
    return request.app.state.mounts._session_or_404(mount_id)


def _safe_filename(name: str, fallback: str = "restore") -> str:
    """A conservative attachment filename: strips anything but word chars, dot
    and dash so it can't inject into the Content-Disposition header."""
    base = re.sub(r"[^A-Za-z0-9._-]", "_", name).strip("._")
    return (base or fallback)[:100]


@router.get("/mounts", response_model=MountList)
def list_mounts(request: Request, uuid: VmUuidFilter = None) -> dict[str, Any]:
    """Open mounts (so a forgotten session is discoverable); `?uuid=` narrows
    to one VM's."""
    mounts = request.app.state.mounts.list()
    if uuid is not None:
        mounts = [m for m in mounts if m["uuid"] == uuid]
    return {"mounts": mounts}


@router.post(
    "/mounts",
    response_model=MountSummary,
    status_code=HTTPStatus.CREATED,
    responses=errors(400, 404, 409),
)
async def open_mount(
    request: Request,
    body: MountRequest,
    ident: CallerIdentity = Depends(require_perm(Permission.MOUNT_RUN)),
) -> Any:
    """Map a chain read-only and mount its filesystems; returns the mount summary."""
    state = request.app.state
    _vm_or_404(request, body.uuid)
    _, backup_dir = resolve_chain_repo(
        state, body.uuid, body.rotation, body.chain, body.repository
    )
    result = await state.mounts.open(
        backup_dir,
        body.uuid,
        body.rotation,
        body.chain,
        point=body.point,
        disk=body.disk,
    )
    # Opening a chain grants read access to backup contents (browse + download) —
    # audit it; per-directory ls within the session is not separately audited.
    audit(
        state,
        ident,
        "mount.open",
        target=body.uuid,
        detail=f"mount={result.get('id')} chain={body.rotation}/{body.chain}",
    )
    return result


@router.delete(
    "/mounts/{mount_id}", status_code=HTTPStatus.NO_CONTENT, responses=errors(400, 409)
)
async def close_mount(
    request: Request,
    mount_id: str,
    ident: CallerIdentity = Depends(require_perm(Permission.MOUNT_RUN)),
) -> None:
    """Unmount, tear down the mapper, and free the device."""
    session = _mount_or_404(request, mount_id)
    await request.app.state.mounts.close(mount_id)
    audit(
        request.app.state,
        ident,
        "mount.close",
        target=session.uuid,
        detail=f"mount={mount_id}",
    )


# exclude_unset: `commands` is stripped when `api.expose_commands` is off —
# the key must stay absent, not become null.
@router.get(
    "/mounts/{mount_id}",
    response_model=MountDetail,
    response_model_exclude_unset=True,
    responses=errors(400, 409),
)
def mount_detail(request: Request, mount_id: str) -> Any:
    """Full record for the mount page: status/error + captured output, plus the
    executed commands when `api.expose_commands` is set."""
    state = request.app.state
    return strip_commands_unless_exposed(state, state.mounts.detail(mount_id))


@router.get(
    "/mounts/{mount_id}/download",
    response_class=StreamingResponse,
    response_model=None,
    responses={
        200: {
            "description": "A single file as-is, or a .tar.gz of the selection.",
            "content": {"application/octet-stream": {}, "application/gzip": {}},
        },
        **errors(400, 409),
    },
)
def download_from_mount(
    request: Request,
    mount_id: str,
    path: list[str] = Query(default=[]),
    ident: CallerIdentity = Depends(require_perm(Permission.MOUNT_RUN)),
) -> FileResponse | StreamingResponse:
    """Download from the mount. A single regular file streams as-is; anything
    else — one directory, or several selected files/folders — streams as one
    .tar.gz attachment (each item kept at its path relative to the mount root)."""
    session = _mount_or_404(request, mount_id)
    mounts = request.app.state.mounts
    # Egress of backup contents — always audited (who took what).
    audit(
        request.app.state,
        ident,
        "mount.download",
        target=session.uuid,
        detail=f"mount={mount_id} paths={', '.join(path) or '(root)'}",
    )
    if len(path) == 1:
        target = mounts.path_for_download(mount_id, path[0])
        if target.is_file():
            return FileResponse(
                target, filename=target.name, media_type="application/octet-stream"
            )
    root, names = mounts.archive_targets(mount_id, path)
    stem = posixpath.basename(names[0]) if len(names) == 1 else "restore"
    filename = _safe_filename(stem) + ".tar.gz"
    return StreamingResponse(
        tar_gz_stream(root, names),
        media_type="application/gzip",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get(
    "/mounts/{mount_id}/ls",
    response_model=LsResult,
    dependencies=_MOUNT_RUN,
    responses=errors(400, 409),
)
def ls_mount(request: Request, mount_id: str, path: str = "") -> Any:
    """List a directory within the mount (`path` relative to the mount root)."""
    return request.app.state.mounts.ls(mount_id, path)


@router.get(
    "/mounts/{mount_id}/stream",
    response_class=EventSourceResponse,
    dependencies=[Depends(_mount_or_404)],
    responses=errors(400, 409),
)
async def stream_mount(request: Request, mount_id: str) -> Any:
    """SSE stream of a mount's live output — command/line/progress/status events,
    the same shape as a job's stream. Existence is checked by the dependency before
    streaming, so an unknown mount 404s rather than erroring mid-stream."""
    state = request.app.state
    stream = sse_events(state, state.mounts.stream(mount_id))
    async with contextlib.aclosing(stream) as events:
        async for event in events:
            yield event
