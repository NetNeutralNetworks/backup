"""Read-only file-restore mounts: open a backup chain as a browsable mount,
list directories, download individual files, then close it.

The heavy lifting (mapping the chain, mounting, path-containment) lives in
`MountManager` (`app.state.mounts`); these endpoints are a thin HTTP surface.
`MountError` and its subclasses are translated to status codes by an exception
handler registered in `api.create_api_app`.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.sse import EventSourceResponse
from pydantic import BaseModel

from ..mount import MountNotFound, tar_gz_stream
from .common import backup_dir_or_400, find_vm

router = APIRouter(prefix="/api/v1")


class MountRequest(BaseModel):
    rotation: str  # the chain's rotation-period folder
    chain: str  # the chain folder
    point: str | None = None  # restore-point checkpoint; default = latest state
    disk: str | None = None  # target dev to map; default = the chain's first disk


def _vm_or_404(request: Request, uuid: str) -> None:
    if find_vm(request.app.state.config, uuid) is None:
        raise MountNotFound(f"unknown VM '{uuid}'")


def _owned_mount_or_404(request: Request, uuid: str, mount_id: str) -> Any:
    session = request.app.state.mounts._session_or_404(mount_id)
    if session.uuid != uuid:
        raise MountNotFound(f"mount '{mount_id}' is not for VM '{uuid}'")
    return session


@router.post("/vms/{uuid}/mounts", status_code=201)
async def open_mount(request: Request, uuid: str, body: MountRequest) -> Any:
    """Map a chain read-only and mount its filesystems; returns the mount summary."""
    state = request.app.state
    _vm_or_404(request, uuid)
    backup_dir = backup_dir_or_400(state)
    return await state.mounts.open(
        backup_dir, uuid, body.rotation, body.chain,
        point=body.point, disk=body.disk,
    )


@router.get("/vms/{uuid}/mounts")
def list_mounts(request: Request, uuid: str) -> list[Any]:
    """Open mounts for this VM."""
    return [m for m in request.app.state.mounts.list() if m["uuid"] == uuid]


@router.get("/mounts")
def list_all_mounts(request: Request) -> list[Any]:
    """Every open mount (so a forgotten session is discoverable)."""
    return request.app.state.mounts.list()


@router.get("/vms/{uuid}/mounts/{mount_id}")
def mount_detail(request: Request, uuid: str, mount_id: str) -> Any:
    """Full record for the mount page: status/error + commands + captured output."""
    _owned_mount_or_404(request, uuid, mount_id)
    return request.app.state.mounts.detail(mount_id)


@router.get(
    "/vms/{uuid}/mounts/{mount_id}/stream",
    response_class=EventSourceResponse,
    dependencies=[Depends(_owned_mount_or_404)],
)
async def stream_mount(request: Request, uuid: str, mount_id: str) -> Any:
    """SSE stream of a mount's live output — command/line/progress/status events,
    the same shape as a job's stream, so the UI renders mount progress like a backup.

    Each yielded dict is JSON-encoded by FastAPI into a `data:` line (wire payload
    unchanged); ownership/existence is checked by the dependency before streaming."""
    async for kind, data in request.app.state.mounts.stream(mount_id):
        yield {"type": kind, "data": data}


@router.get("/vms/{uuid}/mounts/{mount_id}/ls")
def ls_mount(request: Request, uuid: str, mount_id: str, path: str = "") -> Any:
    """List a directory within the mount (`path` relative to the mount root)."""
    _owned_mount_or_404(request, uuid, mount_id)
    return request.app.state.mounts.ls(mount_id, path)


@router.get("/vms/{uuid}/mounts/{mount_id}/download")
def download_from_mount(request: Request, uuid: str, mount_id: str, path: str) -> Any:
    """Stream a file as-is, or a directory as a .tar.gz attachment."""
    _owned_mount_or_404(request, uuid, mount_id)
    target = request.app.state.mounts.path_for_download(mount_id, path)
    if target.is_dir():
        name = (target.name or "mount") + ".tar.gz"
        return StreamingResponse(
            tar_gz_stream(target),
            media_type="application/gzip",
            headers={"Content-Disposition": f'attachment; filename="{name}"'},
        )
    return FileResponse(
        target, filename=target.name, media_type="application/octet-stream"
    )


@router.delete("/vms/{uuid}/mounts/{mount_id}", status_code=204)
async def close_mount(request: Request, uuid: str, mount_id: str) -> None:
    """Unmount, tear down the mapper, and free the device."""
    _owned_mount_or_404(request, uuid, mount_id)
    await request.app.state.mounts.close(mount_id)
