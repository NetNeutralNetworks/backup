"""Backup repositories — a first-class resource (list/get with usage + CRUD).

Repositories are the backup destinations (`backup_server.repositories`). Reads
report per-repository volume usage (and, with `?vms=true`, a per-VM breakdown
from the background storage cache). Mutations require `inventory.write`; every
write re-validates the whole config, so unique names, the default-repository
rule, and VM references are all enforced before anything is persisted.
"""

from __future__ import annotations

import asyncio
from http import HTTPStatus
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from starlette.datastructures import State

from ..auth.rbac import Permission
from ..auth.security import CallerIdentity, require_perm, resolve_identity
from ..config import BackupRepository
from ..repository import storage
from .errors import errors
from .common import (
    audit,
    dump,
    index_by,
    persist_config,
    require_body_matches,
    validated_config,
)

router = APIRouter(
    prefix="/api/v1",
    tags=["repositories"],
    dependencies=[Depends(require_perm(Permission.ALL_READ))],
)


def save_repositories(
    state: State, repositories: list[BackupRepository], default_repository: str | None
) -> None:
    """Rebuild + re-validate the whole config (enforces unique repo names, the
    default-repository rule, and VM references) then persist atomically.
    `state.config_lock` must be held."""
    data = state.config.model_dump(mode="json")
    data["repositories"] = {
        "repositories": [dump(r) for r in repositories],
        "default_repository": default_repository,
    }
    persist_config(state, validated_config(state, data))


# A repository is where every backup lands: changing one is an admin's.
_ADMIN = [Depends(require_perm(Permission.CONFIG_ADMIN))]


class RepoVmUsage(BaseModel):
    """Per-VM slice of a repository's usage (from the storage snapshot)."""

    uuid: str
    name: str | None = None
    cluster: str | None = None
    repository: str
    used_bytes: int
    chains: int | None = None
    points: int | None = None
    newest: str | None = None
    oldest: str | None = None
    orphan: bool = False  # backups on disk whose VM is in no cluster


class RepositoryBucket(BaseModel):
    """Repository + volume usage; `vms`/`vms_as_of` only with `?vms=true`."""

    name: str
    dir: str
    default: bool
    max_concurrent: int
    total_bytes: int
    used_bytes: int
    free_bytes: int
    vms: list[RepoVmUsage] | None = None
    vms_as_of: str | None = None


class RepositoryList(BaseModel):
    repositories: list[RepositoryBucket]


class DefaultRepository(BaseModel):
    default_repository: str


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
        snapshot = await state.repository_cache.get(refresh=refresh)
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


# exclude_unset on the usage reads: `vms`/`vms_as_of` appear only when asked for.
def _repo_index_or_404(current: Any, repository: str) -> int:
    """Index of `repository` in the configured list; 404 if absent."""
    idx = index_by(current.repositories, "name", repository)
    if idx < 0:
        raise HTTPException(HTTPStatus.NOT_FOUND, f"unknown repository '{repository}'")
    return idx


@router.get(
    "/repositories", response_model=RepositoryList, response_model_exclude_unset=True
)
async def list_repositories(
    request: Request, vms: bool = False, refresh: bool = False
) -> dict[str, Any]:
    """The configured repositories, each with its volume total/used/free.

    `?vms=true` adds a per-VM breakdown (used bytes, chains, points, newest) from a
    background-refreshed snapshot, plus its `vms_as_of` timestamp; `?refresh=true`
    forces a fresh walk.
    """
    return {"repositories": await _usage_buckets(request, None, vms, refresh)}


@router.post(
    "/repositories",
    response_model=BackupRepository,
    status_code=HTTPStatus.CREATED,
    dependencies=_ADMIN,
    responses=errors(400, 409),
)
def add_repository(
    request: Request,
    repository: BackupRepository,
    ident: CallerIdentity = Depends(resolve_identity),
) -> Any:
    """Add a repository. 409 if the name already exists."""
    state = request.app.state
    with state.config_lock:
        current = state.config.repositories
        if index_by(current.repositories, "name", repository.name) >= 0:
            raise HTTPException(
                HTTPStatus.CONFLICT, f"repository '{repository.name}' already exists"
            )
        save_repositories(
            state,
            [*current.repositories, repository],
            current.default_repository,
        )
    audit(state, ident, "inventory.repository.add", target=repository.name)
    return dump(repository)


@router.delete(
    "/repositories/{repository}",
    status_code=HTTPStatus.NO_CONTENT,
    dependencies=_ADMIN,
    responses=errors(400, 409),
)
def delete_repository(
    request: Request,
    repository: str,
    ident: CallerIdentity = Depends(resolve_identity),
) -> None:
    """Remove a repository.

    Refused (409) while a VM still names it (reassign those VMs first) or while
    it is the default and other repositories remain (set another default first).
    On-disk backups are not touched; dropping the config entry leaves that data
    unmanaged.
    """
    state = request.app.state
    with state.config_lock:
        current = state.config.repositories
        _repo_index_or_404(current, repository)
        using = [
            v.uuid
            for c in state.config.clusters
            for v in c.vms
            if v.repository == repository
        ]
        if using:
            raise HTTPException(
                409,
                f"repository '{repository}' is still used by VMs "
                f"({', '.join(using)}); reassign them first",
            )
        remaining = [r for r in current.repositories if r.name != repository]
        default = current.default_repository
        if default == repository:
            if remaining:
                raise HTTPException(
                    409,
                    f"repository '{repository}' is the default; "
                    "set another default first",
                )
            default = None  # removing the last repository clears the default
        save_repositories(state, remaining, default)
    audit(state, ident, "inventory.repository.delete", target=repository)


@router.get(
    "/repositories/{repository}",
    response_model=RepositoryBucket,
    response_model_exclude_unset=True,
)
async def get_repository(
    request: Request, repository: str, vms: bool = False, refresh: bool = False
) -> dict[str, Any]:
    """One repository with its usage (and per-VM breakdown with `?vms=true`)."""
    buckets = await _usage_buckets(request, repository, vms, refresh)
    if not buckets:
        raise HTTPException(HTTPStatus.NOT_FOUND, f"unknown repository '{repository}'")
    return buckets[0]


@router.put(
    "/repositories/{repository}",
    response_model=BackupRepository,
    dependencies=_ADMIN,
    responses=errors(400, 409),
)
def put_repository(
    request: Request,
    repository: str,
    body: BackupRepository,
    ident: CallerIdentity = Depends(resolve_identity),
) -> Any:
    """Replace a repository's settings. The name is the URL key and must match
    the body; edit `dir`/`max_concurrent`. 404 if absent."""
    require_body_matches(body.name, repository, "repository name")
    state = request.app.state
    with state.config_lock:
        current = state.config.repositories
        idx = _repo_index_or_404(current, repository)
        repos = list(current.repositories)
        repos[idx] = body
        save_repositories(state, repos, current.default_repository)
    audit(state, ident, "inventory.repository.update", target=repository)
    return dump(body)


@router.put(
    "/repositories/{repository}/default",
    response_model=DefaultRepository,
    dependencies=_ADMIN,
    responses=errors(400, 409),
)
def set_default_repository(
    request: Request,
    repository: str,
    ident: CallerIdentity = Depends(resolve_identity),
) -> Any:
    """Make `repository` the default (where VMs with no explicit repository
    write new backups). 404 if unknown.

    The target is in the URL, not a body: a body-based `PUT /repositories/default`
    would collide with editing the repository literally named `default` (the
    shipped default), silently swallowing its edits.
    """
    state = request.app.state
    with state.config_lock:
        current = state.config.repositories
        _repo_index_or_404(current, repository)
        save_repositories(state, list(current.repositories), repository)
    audit(state, ident, "inventory.repository.set-default", target=repository)
    return {"default_repository": repository}
