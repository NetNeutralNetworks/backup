"""Backup repositories — a first-class resource (list/get with usage + CRUD).

Repositories are the backup destinations (`config.repositories`). Reads report
per-repository volume usage (and, with `?vms=true`, a per-VM breakdown from the
background storage cache). Mutations are admin-only and re-validate the whole
config, so unique names, the default-repository rule, and VM references are all
enforced before anything is persisted.
"""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, Body, HTTPException, Request

from .. import storage
from ..config import BackupRepository
from ..security import is_admin
from .common import (
    dump,
    index_by,
    require_body_matches,
    save_repositories,
)

router = APIRouter(prefix="/api/v1")


def _require_admin(request: Request) -> None:
    if not is_admin(request):
        raise HTTPException(403, "only the admin may change backup repositories")


async def _usage_buckets(
    request: Request, only: str | None, vms: bool, refresh: bool
) -> list[dict[str, Any]]:
    """Enriched repository dicts (name, dir, default, max_concurrent + volume
    usage), optionally with a per-VM breakdown. `only` limits to one repo."""
    state = request.app.state
    repos = state.config.repositories.repositories
    if only is not None:
        repos = [r for r in repos if r.name == only]
    vms_by_repo: dict[str, Any] = {}
    as_of = None
    if vms:
        snapshot = await state.storage_cache.get(refresh=refresh)
        as_of = snapshot["as_of"]
        vms_by_repo = {b["name"]: b["vms"] for b in snapshot["repositories"]}
    default = state.config.repositories.default_repo()
    default_name = default.name if default is not None else None
    buckets: list[dict[str, Any]] = []
    for r in repos:
        usage = await asyncio.to_thread(storage.volume_usage, r.dir)
        bucket = {
            "name": r.name,
            "dir": str(r.dir),
            "default": r.name == default_name,
            "max_concurrent": r.max_concurrent,
            **usage,
        }
        if vms:
            bucket["vms"] = vms_by_repo.get(r.name, [])
            bucket["vms_as_of"] = as_of
        buckets.append(bucket)
    return buckets


@router.get("/repositories")
async def list_repositories(
    request: Request, vms: bool = False, refresh: bool = False
) -> list[dict[str, Any]]:
    """The configured repositories, each with its volume total/used/free.

    With `?vms=true`, each repository carries a per-VM breakdown (used bytes,
    chains, points, newest) served from a background-refreshed snapshot (see
    `StorageCache`) plus its `vms_as_of` timestamp; `?refresh=true` forces a
    fresh walk. Read-only; edit with the POST/PUT/DELETE endpoints (admin only).
    """
    return await _usage_buckets(request, None, vms, refresh)


@router.get("/repositories/{name}")
async def get_repository(
    request: Request, name: str, vms: bool = False, refresh: bool = False
) -> dict[str, Any]:
    """One repository with its usage (and per-VM breakdown with `?vms=true`)."""
    buckets = await _usage_buckets(request, name, vms, refresh)
    if not buckets:
        raise HTTPException(404, f"unknown repository '{name}'")
    return buckets[0]


@router.post("/repositories", status_code=201)
def add_repository(request: Request, repository: BackupRepository) -> Any:
    """Add a repository (admin only). 409 if the name already exists."""
    _require_admin(request)
    state = request.app.state
    with state.config_lock:
        current = state.config.repositories
        if index_by(current.repositories, "name", repository.name) >= 0:
            raise HTTPException(409, f"repository '{repository.name}' already exists")
        save_repositories(
            state,
            [*current.repositories, repository],
            current.default_repository,
        )
    return dump(repository)


@router.put("/repositories/default")
def set_default_repository(request: Request, body: dict[str, Any] = Body(...)) -> Any:
    """Set the default repository by name (admin only)."""
    _require_admin(request)
    name = body.get("name")
    if not name:
        raise HTTPException(422, "body must be {\"name\": <repository>}")
    state = request.app.state
    with state.config_lock:
        current = state.config.repositories
        if index_by(current.repositories, "name", name) < 0:
            raise HTTPException(404, f"unknown repository '{name}'")
        save_repositories(state, list(current.repositories), name)
    return {"default_repository": name}


@router.put("/repositories/{name}")
def put_repository(
    request: Request, name: str, body: BackupRepository
) -> Any:
    """Replace a repository's settings (admin only). The name is the URL key and
    must match the body; edit `dir`/`max_concurrent`. 404 if absent."""
    _require_admin(request)
    require_body_matches(body.name, name, "repository name")
    state = request.app.state
    with state.config_lock:
        current = state.config.repositories
        idx = index_by(current.repositories, "name", name)
        if idx < 0:
            raise HTTPException(404, f"unknown repository '{name}'")
        repos = list(current.repositories)
        repos[idx] = body
        save_repositories(state, repos, current.default_repository)
    return dump(body)


@router.delete("/repositories/{name}", status_code=204)
def delete_repository(request: Request, name: str) -> None:
    """Remove a repository (admin only).

    Refused (409) while a VM still names it (reassign those VMs first) or while
    it is the default and other repositories remain (set another default first).
    On-disk backups are not touched; dropping the config entry leaves that data
    unmanaged.
    """
    _require_admin(request)
    state = request.app.state
    with state.config_lock:
        current = state.config.repositories
        idx = index_by(current.repositories, "name", name)
        if idx < 0:
            raise HTTPException(404, f"unknown repository '{name}'")
        using = [
            v.uuid
            for c in state.config.clusters
            for v in c.vms
            if v.repository == name
        ]
        if using:
            raise HTTPException(
                409,
                f"repository '{name}' is still used by VMs ({', '.join(using)}); "
                "reassign them first",
            )
        remaining = [r for r in current.repositories if r.name != name]
        default = current.default_repository
        if default == name:
            if remaining:
                raise HTTPException(
                    409,
                    f"repository '{name}' is the default; set another default first",
                )
            default = None  # removing the last repository clears the default
        save_repositories(state, remaining, default)
