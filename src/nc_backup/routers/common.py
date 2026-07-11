"""Helpers shared by the API routers.

Routers reach app-wide state through `request.app.state` (set up by
`api.create_api_app`):

- `state.config` — the live AppConfig (a BackupServerConfig on a real server)
- `state.config_path` — YAML file to persist to (None = read-only app)
- `state.config_lock` — serializes every config read-modify-write
- `state.jobs` — the JobManager
- `state.scheduler` — BackupScheduler when enabled, else None
- `state.tls` — the shared server TlsConfig (client-cert issuance)
"""

from __future__ import annotations

import json
import logging
import pathlib
from typing import Any

from fastapi import HTTPException
from pydantic import ValidationError
from starlette.datastructures import State

from .. import catalog
from ..config import AppConfig, Cluster, Vm, save_service_section

logger = logging.getLogger(__name__)

# Top-level config sections (system, backup, runner, notifications, api,
# scheduler, clusters) — each viewable/replaceable on its own.
CONFIG_SECTIONS = tuple(AppConfig.model_fields)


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


def backup_dir_or_400(state: State) -> pathlib.Path:
    backup_dir = state.config.backup.dir
    if backup_dir is None:
        raise HTTPException(400, "backup.dir is not configured")
    return backup_dir


def validated_config(state: State, data: dict[str, Any]) -> AppConfig:
    """Validate a full config dump against the *runtime* config type.

    At runtime `state.config` is a `BackupServerConfig` (an `AppConfig` plus
    the service-level `enabled` flag), so validating against bare `AppConfig`
    (extra="forbid") would reject every mutation. `enabled` is not settable
    over the API: whatever the body says, it is pinned to its current value.
    Raises 422 on validation failure.
    """
    cls = type(state.config)
    data = dict(data)
    data.pop("enabled", None)
    if "enabled" in cls.model_fields:
        data["enabled"] = getattr(state.config, "enabled", True)
    try:
        return cls.model_validate(data)
    except ValidationError as exc:
        raise HTTPException(422, json.loads(exc.json()))


def persist_config(state: State, new_config: AppConfig) -> None:
    """Write the config to disk and swap it in. `state.config_lock` must be held."""
    path: pathlib.Path | None = state.config_path
    if path is None:
        raise HTTPException(400, "No config file path configured; cannot persist changes.")
    try:
        # Write only the backup_server section so the shared `tls` and the
        # `management` section (owned by the config file) are preserved.
        section = new_config.model_dump(mode="json")
        if "enabled" not in section:
            section["enabled"] = getattr(state.config, "enabled", True)
        save_service_section(path, "backup_server", section)
    except OSError as exc:
        raise HTTPException(500, f"Failed to write config to {path}: {exc}")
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


def cluster_or_404(state: State, name: str) -> tuple[int, Cluster]:
    idx = index_by(state.config.clusters, "name", name)
    if idx < 0:
        raise HTTPException(404, f"unknown cluster '{name}'")
    return idx, state.config.clusters[idx]


def child_or_404(
    items: list, attr: str, value: str, kind: str, cluster: str
) -> tuple[int, Any]:
    """Find a hypervisor/VM in a cluster by name/uuid, or 404."""
    j = index_by(items, attr, value)
    if j < 0:
        raise HTTPException(404, f"unknown {kind} '{value}' in '{cluster}'")
    return j, items[j]


def require_body_matches(body_value: str, url_value: str, what: str) -> None:
    if body_value != url_value:
        raise HTTPException(400, f"{what} in body must match the URL")


def replace_cluster(state: State, idx: int, cluster: Cluster) -> None:
    clusters = list(state.config.clusters)
    clusters[idx] = cluster
    save_clusters(state, clusters)


def orphan_vm_backups(state: State, cluster_name: str, vm: Vm) -> str | None:
    """Disk phase of a VM delete (see `catalog.orphan_vm`)."""
    backup_dir = state.config.backup.dir
    if backup_dir is None:
        return None  # no backup storage configured — config-only delete
    return catalog.orphan_vm(
        backup_dir, vm.uuid, name=vm.name, cluster=cluster_name, raw=vm.raw
    )
