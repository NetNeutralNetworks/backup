"""Read-only file-restore mounts: open a backup chain as a browsable mount,
list directories, download a file or a selection of files/folders, then close it.

The heavy lifting (mapping the chain, mounting, path-containment) lives in
`MountManager` (`app.state.mounts`); these endpoints are a thin HTTP surface.
`MountError` and its subclasses are translated to status codes by an exception
handler registered in `api.create_api_app`.
"""

from __future__ import annotations

from typing import Any

import re

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.sse import EventSourceResponse
from pydantic import BaseModel

from ..mount import MountNotFound, tar_gz_stream
from ..rbac import Permission
from ..security import CallerIdentity, require_perm
from .common import VmUuid, audit, find_vm, resolve_chain_repo

router = APIRouter(
    prefix="/api/v1", dependencies=[Depends(require_perm(Permission.ALL_READ))]
)

# Opening a mount and reading its files (ls/download) all need mount.run;
# listing/detail/stream are covered by the read baseline.
_MOUNT_RUN = [Depends(require_perm(Permission.MOUNT_RUN))]


class MountRequest(BaseModel):
    rotation: str  # the chain's rotation-period folder
    chain: str  # the chain folder
    point: str | None = None  # restore-point checkpoint; default = latest state
    disk: str | None = None  # target dev to map; default = the chain's first disk
    repository: str | None = None  # disambiguates a chain present in several repos


def _vm_or_404(request: Request, uuid: str) -> None:
    if find_vm(request.app.state.config, uuid) is None:
        raise MountNotFound(f"unknown VM '{uuid}'")


def _owned_mount_or_404(request: Request, uuid: VmUuid, mount_id: str) -> Any:
    session = request.app.state.mounts._session_or_404(mount_id)
    if session.uuid != uuid:
        raise MountNotFound(f"mount '{mount_id}' is not for VM '{uuid}'")
    return session


def _safe_filename(name: str, fallback: str = "restore") -> str:
    """A conservative attachment filename: strips anything but word chars, dot
    and dash so it can't inject into the Content-Disposition header."""
    base = re.sub(r"[^A-Za-z0-9._-]", "_", name).strip("._")
    return (base or fallback)[:100]


@router.get("/mounts")
def list_all_mounts(request: Request) -> list[Any]:
    """Every open mount (so a forgotten session is discoverable)."""
    return request.app.state.mounts.list()


@router.get("/vms/{uuid}/mounts")
def list_mounts(request: Request, uuid: VmUuid) -> list[Any]:
    """Open mounts for this VM."""
    return [m for m in request.app.state.mounts.list() if m["uuid"] == uuid]


@router.post("/vms/{uuid}/mounts", status_code=201)
async def open_mount(
    request: Request,
    uuid: VmUuid,
    body: MountRequest,
    ident: CallerIdentity = Depends(require_perm(Permission.MOUNT_RUN)),
) -> Any:
    """Map a chain read-only and mount its filesystems; returns the mount summary."""
    state = request.app.state
    _vm_or_404(request, uuid)
    _, backup_dir = resolve_chain_repo(
        state, uuid, body.rotation, body.chain, body.repository
    )
    result = await state.mounts.open(
        backup_dir,
        uuid,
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
        target=uuid,
        detail=f"mount={result.get('id')} chain={body.rotation}/{body.chain}",
    )
    return result


@router.delete("/vms/{uuid}/mounts/{mount_id}", status_code=204)
async def close_mount(
    request: Request,
    uuid: VmUuid,
    mount_id: str,
    ident: CallerIdentity = Depends(require_perm(Permission.MOUNT_RUN)),
) -> None:
    """Unmount, tear down the mapper, and free the device."""
    _owned_mount_or_404(request, uuid, mount_id)
    await request.app.state.mounts.close(mount_id)
    audit(
        request.app.state,
        ident,
        "mount.close",
        target=uuid,
        detail=f"mount={mount_id}",
    )


@router.get("/vms/{uuid}/mounts/{mount_id}")
def mount_detail(request: Request, uuid: VmUuid, mount_id: str) -> Any:
    """Full record for the mount page: status/error + captured output, plus the
    executed commands when `api.expose_commands` is set."""
    _owned_mount_or_404(request, uuid, mount_id)
    state = request.app.state
    record = state.mounts.detail(mount_id)
    if not state.config.config.api.expose_commands:
        record.pop("commands", None)
    return record


@router.get("/vms/{uuid}/mounts/{mount_id}/download")
def download_from_mount(
    request: Request,
    uuid: VmUuid,
    mount_id: str,
    path: list[str] = Query(default=[]),
    ident: CallerIdentity = Depends(require_perm(Permission.MOUNT_RUN)),
) -> Any:
    """Download from the mount. A single regular file streams as-is; anything
    else — one directory, or several selected files/folders — streams as one
    .tar.gz attachment (each item kept at its path relative to the mount root)."""
    _owned_mount_or_404(request, uuid, mount_id)
    mounts = request.app.state.mounts
    # Egress of backup contents — always audited (who took what).
    audit(
        request.app.state,
        ident,
        "mount.download",
        target=uuid,
        detail=f"mount={mount_id} paths={', '.join(path) or '(root)'}",
    )
    if len(path) == 1:
        target = mounts.path_for_download(mount_id, path[0])
        if target.is_file():
            return FileResponse(
                target, filename=target.name, media_type="application/octet-stream"
            )
    root, names = mounts.archive_targets(mount_id, path)
    stem = names[0].rsplit("/", 1)[-1] if len(names) == 1 else "restore"
    filename = _safe_filename(stem) + ".tar.gz"
    return StreamingResponse(
        tar_gz_stream(root, names),
        media_type="application/gzip",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/vms/{uuid}/mounts/{mount_id}/ls", dependencies=_MOUNT_RUN)
def ls_mount(request: Request, uuid: VmUuid, mount_id: str, path: str = "") -> Any:
    """List a directory within the mount (`path` relative to the mount root)."""
    _owned_mount_or_404(request, uuid, mount_id)
    return request.app.state.mounts.ls(mount_id, path)


@router.get(
    "/vms/{uuid}/mounts/{mount_id}/stream",
    response_class=EventSourceResponse,
    dependencies=[Depends(_owned_mount_or_404)],
)
async def stream_mount(request: Request, uuid: VmUuid, mount_id: str) -> Any:
    """SSE stream of a mount's live output — command/line/progress/status events,
    the same shape as a job's stream, so the UI renders mount progress like a backup.

    Each yielded dict is JSON-encoded by FastAPI into a `data:` line;
    ownership/existence is checked by the dependency before streaming."""
    state = request.app.state
    expose_commands = state.config.config.api.expose_commands
    async for kind, data in state.mounts.stream(mount_id):
        if kind == "command" and not expose_commands:
            continue
        yield {"type": kind, "data": data}
