"""Helpers shared by the API routers.

Routers reach app-wide state through `request.app.state` (set up by
`api.create_api_app`):

- `state.config` — the live AppConfig (a BackupServerConfig on a real server)
- `state.config_path` — YAML file to persist to (None = read-only app)
- `state.config_lock` — serializes every config read-modify-write
- `state.jobs` — the JobManager
- `state.scheduler` — BackupScheduler when enabled, else None
"""

from __future__ import annotations

import json
import logging
import pathlib
import uuid as uuidlib

from http import HTTPStatus
from typing import Annotated, Any

from fastapi import HTTPException, Path, Query
from pydantic import AfterValidator, PlainSerializer, ValidationError
from starlette.datastructures import State

from .. import catalog
from ..config import (
    AppConfig,
    BackupRepository,
    Cluster,
    CoreConfig,
    Vm,
    masked_secret_fields,
    save_service_section,
)
from ..rbac import Permission
from ..security import CallerIdentity

logger = logging.getLogger(__name__)


# VM uuids are declared as `uuid.UUID`, so pydantic does the parsing (422 on
# junk; `format: uuid` in the schema) — then the AfterValidator hands handlers
# the canonical lowercase-hyphenated STRING, because downstream the uuid is a
# filesystem path component, argv token, SQL key and URL id, and config-side
# `Vm.uuid` is the same canonical string (`config.DomainUUID`). One conversion
# point; no UUID-vs-str comparisons anywhere past the boundary.

# Shared path parameter (`/vms/{uuid}/...` routes).
VmUuid = Annotated[
    uuidlib.UUID,
    AfterValidator(str),
    Path(description="Canonical UUID of the target VM (8-4-4-4-12 form)."),
]

# Same, as an optional collection filter (`?uuid=`).
VmUuidFilter = Annotated[
    uuidlib.UUID | None,
    AfterValidator(lambda u: None if u is None else str(u)),
    Query(description="Filter to a single VM by its canonical UUID."),
]

# Same, for request-body fields carrying a VM UUID (the serializer matches the
# runtime str, so echoing a request model back never warns).
VmUuidField = Annotated[
    uuidlib.UUID, AfterValidator(str), PlainSerializer(str, return_type=str)
]


def _chain_component(value: str) -> str:
    if not catalog._components_safe(value):
        raise ValueError("must be a single path segment (no separators, '.' or '..')")
    return value


# rotation/chain arrive from clients and become path components under a
# repository dir. Reject anything that isn't a single safe segment at the
# boundary (422); catalog re-checks before touching disk (defense in depth).
ChainComponent = Annotated[str, AfterValidator(_chain_component)]

# The `/config` API manages `backup_server.config` — these sections
# (system, backup, runner, notifications, api), each viewable and replaceable on
# its own. `repositories` and `clusters` have their own resources and are edited
# outside `/config`.
CONFIG_SECTIONS = tuple(CoreConfig.model_fields)

# Config paths a non-admin client may modify (everything else is admin-only).
# Paths are relative to the `config` block. Each entry matches that exact leaf
# OR any path beneath it (prefix match), so e.g. `backup.retention` also covers
# `backup.retention.count`, and the whole `notifications` subtree is editable.
NON_ADMIN_CONFIG_PATHS: tuple[str, ...] = (
    "system.max_workers",
    "system.max_concurrent_backups_per_hypervisor",
    "system.repository_refresh_seconds",
    "system.metrics_sample_seconds",
    "system.mount_idle_timeout_seconds",
    "system.mount_ready_timeout_seconds",
    "backup.retention",
    "backup.misfire_grace_time",
    "runner.discovery_timeout",
    "runner.job_timeout",
    "notifications",
)


def _changed_leaf_paths(old: Any, new: Any, prefix: str = "") -> list[str]:
    """Dotted paths of every leaf that differs between two config dumps.

    Recurses into dicts; anything else (scalars, lists) compares as a whole leaf.
    So `clusters` (a list) yields the single path `clusters` when it changes,
    while nested objects yield e.g. `backup.retention.count`.
    """
    if isinstance(old, dict) and isinstance(new, dict):
        changed: list[str] = []
        for key in old.keys() | new.keys():
            sub = f"{prefix}.{key}" if prefix else key
            changed.extend(_changed_leaf_paths(old.get(key), new.get(key), sub))
        return changed
    return [prefix] if old != new else []


def _non_admin_may_change(path: str) -> bool:
    return any(
        path == allowed or path.startswith(f"{allowed}.")
        for allowed in NON_ADMIN_CONFIG_PATHS
    )


def authorize_config_change(
    identity: CallerIdentity, old_config: AppConfig, new_config: AppConfig
) -> None:
    """Reject a config edit touching an admin-only field without `config.admin`.

    A `config.admin` caller may change anything. For a caller with only
    `config.write`, every leaf that differs between the current and proposed
    `config` block must be covered by `NON_ADMIN_CONFIG_PATHS`; otherwise 403. A
    no-op write (nothing changed) is always allowed. Only the `config` block is
    diffed — `repositories` and `clusters` are edited through their own resources.
    """
    if identity.has(Permission.CONFIG_ADMIN):
        return
    changed = _changed_leaf_paths(
        old_config.config.model_dump(mode="json"),
        new_config.config.model_dump(mode="json"),
    )
    forbidden = sorted({p for p in changed if not _non_admin_may_change(p)})
    if forbidden:
        raise HTTPException(
            403,
            {
                "detail": "config.admin permission required to edit these fields",
                "fields": forbidden,
            },
        )


def audit(
    state: State,
    ident: CallerIdentity,
    action: str,
    target: str | None = None,
    detail: str | None = None,
) -> None:
    """Record one audit row for a mutating action (best-effort; never raises)."""
    state.jobs.record_audit(ident.subject, ident.mechanism, action, target, detail)


def config_change_detail(old: AppConfig, new: AppConfig) -> str | None:
    """Audit detail for a config write: the changed dotted paths.

    Field names only — never values, so secrets can't leak into the audit log.
    Capped so a sweeping edit doesn't balloon the row.
    """
    changed = sorted(
        _changed_leaf_paths(
            old.config.model_dump(mode="json"), new.config.model_dump(mode="json")
        )
    )
    if not changed:
        return None
    head, rest = changed[:8], len(changed) - 8
    return ", ".join(head) + (f", … +{rest} more" if rest > 0 else "")


def unknown_section(section: str) -> str:
    return f"unknown config section '{section}'; valid: {', '.join(CONFIG_SECTIONS)}"


def index_by(items: list, attr: str, value: str) -> int:
    for i, item in enumerate(items):
        if getattr(item, attr) == value:
            return i
    return -1


def all_vm_uuids(clusters: list[Cluster]) -> set[str]:
    return {vm.uuid for cluster in clusters for vm in cluster.vms}


def dump(model: Any) -> Any:
    return model.model_dump(mode="json")


def find_vm(config: AppConfig, uuid: str) -> tuple[Cluster, Vm] | None:
    for cluster in config.clusters:
        for vm in cluster.vms:
            if vm.uuid == uuid:
                return cluster, vm
    return None


def strip_commands_unless_exposed(state: State, record: dict) -> dict:
    """Drop the `commands` key unless `api.expose_commands` is on."""
    if not state.config.config.api.expose_commands:
        record.pop("commands", None)
    return record


async def sse_events(state: State, source: Any) -> Any:
    """SSE event dicts from a `(kind, data)` stream, `command` events dropped
    unless `api.expose_commands` is on."""
    expose_commands = state.config.config.api.expose_commands
    async for kind, data in source:
        if kind == "command" and not expose_commands:
            continue
        yield {"type": kind, "data": data}


def repositories_or_400(state: State) -> list:
    repos = state.config.repositories.repositories
    if not repos:
        raise HTTPException(
            HTTPStatus.BAD_REQUEST, "no backup repository is configured"
        )
    return repos


def repositories_for_uuid(state: State, uuid: str) -> list[tuple[str, pathlib.Path]]:
    """(name, dir) for every configured repository that holds a `{uuid}` dir.

    The aggregate view of a VM's backups: chains for a uuid may be spread across
    repositories (a VM's repository can change over time). Empty if the uuid has
    no chains anywhere; raises 400 if no repositories are configured at all.
    """
    repos = repositories_or_400(state)
    if not catalog._components_safe(uuid):
        return []
    return [(r.name, r.dir) for r in repos if (r.dir / uuid).is_dir()]


def resolve_chain_repo(
    state: State,
    uuid: str,
    rotation: str,
    chain: str,
    repository: str | None = None,
) -> tuple[str, pathlib.Path]:
    """The single repository (name, dir) holding a specific chain.

    With `repository`, use it (404 if unknown or the chain isn't there). Else
    find the unique repository that has the chain: 404 if none, 409 if more than
    one (the caller must disambiguate with `?repository=`).
    """
    repos = repositories_or_400(state)
    if not catalog._components_safe(uuid, rotation, chain):
        raise HTTPException(
            HTTPStatus.NOT_FOUND, f"no such backup chain {rotation}/{chain}"
        )
    if repository is not None:
        r = state.config.repositories.repository_by_name(repository)
        if r is None:
            raise HTTPException(
                HTTPStatus.NOT_FOUND, f"unknown repository '{repository}'"
            )
        if not catalog.chain_path(r.dir, uuid, rotation, chain).is_dir():
            raise HTTPException(
                404,
                f"no such backup chain {rotation}/{chain} in repository '{repository}'",
            )
        return r.name, r.dir
    matches = [
        (r.name, r.dir)
        for r in repos
        if catalog.chain_path(r.dir, uuid, rotation, chain).is_dir()
    ]
    if not matches:
        raise HTTPException(
            HTTPStatus.NOT_FOUND, f"no such backup chain {rotation}/{chain}"
        )
    if len(matches) > 1:
        names = ", ".join(n for n, _ in matches)
        raise HTTPException(
            409,
            f"chain {rotation}/{chain} exists in multiple repositories ({names}); "
            "specify ?repository=",
        )
    return matches[0]


def validated_config(state: State, data: dict[str, Any]) -> AppConfig:
    """Validate a full config dump against the *runtime* config type.

    At runtime `state.config` is a `BackupServerConfig`; validating against that
    exact type keeps its `extra="forbid"` guarantees. Raises 422 on failure.
    """
    cls = type(state.config)
    data = dict(data)
    try:
        validated = cls.model_validate(data)
    except ValidationError as exc:
        raise HTTPException(HTTPStatus.UNPROCESSABLE_ENTITY, json.loads(exc.json()))
    # Never persist the redaction placeholder as a real secret. Clients keep a
    # stored secret by omitting it (PATCH merges over the current config); a
    # literal "***" is a client echoing a GET response back verbatim.
    masked = masked_secret_fields(validated)
    if masked:
        raise HTTPException(
            422,
            f"refusing to store the redaction placeholder for secret field(s): "
            f"{', '.join(masked)}; omit them to keep the current value (PATCH) "
            f"or send the real secret",
        )
    return validated


def merge_patch(target: Any, patch: Any) -> Any:
    """Apply an RFC 7386 JSON Merge Patch of `patch` onto `target`.

    Objects merge recursively; a null removes that member (which then takes its
    config default on re-validation); any other value — including a list —
    replaces wholesale. Secrets the client omits are left as they are in
    `target`, so they are never round-tripped.
    """
    if not isinstance(patch, dict):
        return patch
    if not isinstance(target, dict):
        target = {}
    for key, value in patch.items():
        if value is None:
            target.pop(key, None)
        else:
            target[key] = merge_patch(target.get(key), value)
    return target


def persist_config(state: State, new_config: AppConfig) -> None:
    """Write the config to disk and swap it in. `state.config_lock` must be held."""
    path: pathlib.Path | None = state.config_path
    if path is None:
        raise HTTPException(
            400, "No config file path configured; cannot persist changes."
        )
    try:
        # Write only the backup_server section so the co-resident `tls` section
        # in the API config file is preserved.
        save_service_section(path, "backup_server", new_config.model_dump(mode="json"))
    except OSError as exc:
        raise HTTPException(
            HTTPStatus.INTERNAL_SERVER_ERROR, f"Failed to write config to {path}: {exc}"
        )
    # Every config mutation over the API funnels through here — one audit line.
    logger.info("configuration updated via API; persisted to %s", path)
    state.config = new_config
    if state.scheduler is not None:  # pick up schedule changes
        state.scheduler.reload()


def save_clusters(state: State, clusters: list[Cluster]) -> None:
    """Rebuild + re-validate the whole config (enforces uniqueness invariants)
    then persist atomically. `state.config_lock` must be held."""
    data = state.config.model_dump(mode="json")
    data["clusters"] = [dump(c) for c in clusters]
    persist_config(state, validated_config(state, data))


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


def cluster_or_404(state: State, name: str) -> tuple[int, Cluster]:
    idx = index_by(state.config.clusters, "name", name)
    if idx < 0:
        raise HTTPException(HTTPStatus.NOT_FOUND, f"unknown cluster '{name}'")
    return idx, state.config.clusters[idx]


def child_or_404(
    items: list, attr: str, value: str, kind: str, cluster: str
) -> tuple[int, Any]:
    """Find a hypervisor/VM in a cluster by name/uuid, or 404."""
    j = index_by(items, attr, value)
    if j < 0:
        raise HTTPException(
            HTTPStatus.NOT_FOUND, f"unknown {kind} '{value}' in '{cluster}'"
        )
    return j, items[j]


def require_body_matches(body_value: str, url_value: str, what: str) -> None:
    if body_value != url_value:
        raise HTTPException(
            HTTPStatus.BAD_REQUEST, f"{what} in body must match the URL"
        )


def replace_cluster(state: State, idx: int, cluster: Cluster) -> None:
    clusters = list(state.config.clusters)
    clusters[idx] = cluster
    save_clusters(state, clusters)


def orphan_vm_backups(state: State, cluster_name: str, vm: Vm) -> str | None:
    """Disk phase of a VM delete (see `catalog.orphan_vm`)."""
    repo = state.config.repository_for(vm)
    if repo is None:
        return None  # no backup storage configured — config-only delete
    return catalog.orphan_vm(
        repo.dir, vm.uuid, name=vm.name, cluster=cluster_name, raw=vm.raw
    )
