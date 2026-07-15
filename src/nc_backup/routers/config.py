"""Config read/replace — whole (`/config`) or a single section (`/config/{section}`)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, HTTPException, Request

from ..config import redacted_dict
from .common import (
    CONFIG_SECTIONS,
    authorize_config_change,
    merge_patch,
    persist_config,
    unknown_section,
    validated_config,
)

router = APIRouter(prefix="/api/v1")


@router.get("/config")
def get_config(request: Request) -> dict[str, Any]:
    """Return the whole config, secrets redacted."""
    return redacted_dict(request.app.state.config)


@router.get("/repositories")
def list_repositories(request: Request) -> list[dict[str, Any]]:
    """The configured backup repositories (name, dir, default, max_concurrent) —
    the valid choices for a VM's `repository`. Read-only; edit via config PUT.

    `default` is a computed convenience flag (which repo is `backup.default_repository`,
    or the sole repo); the config itself stores the default by name, not per-item."""
    backup = request.app.state.config.backup
    default = backup.default_repo()
    default_name = default.name if default is not None else None
    return [
        {"name": r.name, "dir": str(r.dir), "default": r.name == default_name,
         "max_concurrent": r.max_concurrent}
        for r in backup.repositories
    ]


@router.put("/config")
def put_config(request: Request, body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """Replace the whole config (validated, atomic write).

    A full replacement: the body must carry real secrets, not the redaction
    mask from `GET /config` (that is rejected with 422). To edit part of the
    config without resupplying secrets, use `PATCH /config`.
    """
    state = request.app.state
    with state.config_lock:
        new_config = validated_config(state, body)
        authorize_config_change(request, state.config, new_config)
        persist_config(state, new_config)
    return redacted_dict(new_config)


@router.patch("/config")
def patch_config(request: Request, body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """Partially update the config via JSON Merge Patch (RFC 7386).

    The body carries only the fields to change, merged over the current config;
    omitted fields (including secrets) keep their stored values, so no secret is
    ever round-tripped. A null removes a field (it then takes its default).
    """
    state = request.app.state
    with state.config_lock:
        merged = merge_patch(state.config.model_dump(mode="json"), body)
        new_config = validated_config(state, merged)
        authorize_config_change(request, state.config, new_config)
        persist_config(state, new_config)
    return redacted_dict(new_config)


@router.get("/config/{section}")
def get_config_section(request: Request, section: str) -> Any:
    """Return one top-level config section (redacted); 404 if unknown."""
    if section not in CONFIG_SECTIONS:
        raise HTTPException(404, unknown_section(section))
    return redacted_dict(request.app.state.config)[section]


@router.put("/config/{section}")
def put_config_section(request: Request, section: str, value: Any = Body(...)) -> Any:
    """Replace one config section (full write); other sections preserved."""
    if section not in CONFIG_SECTIONS:
        raise HTTPException(404, unknown_section(section))
    # Full write of the section: splice into the current config and
    # re-validate the whole thing (so cross-field rules still hold).
    state = request.app.state
    with state.config_lock:
        data = state.config.model_dump(mode="json")
        data[section] = value
        new_config = validated_config(state, data)
        authorize_config_change(request, state.config, new_config)
        persist_config(state, new_config)
    return redacted_dict(new_config)[section]


@router.patch("/config/{section}")
def patch_config_section(
    request: Request, section: str, body: Any = Body(...)
) -> Any:
    """Merge-patch (RFC 7386) one config section; omitted fields keep their value."""
    if section not in CONFIG_SECTIONS:
        raise HTTPException(404, unknown_section(section))
    state = request.app.state
    with state.config_lock:
        data = state.config.model_dump(mode="json")
        data[section] = merge_patch(data.get(section), body)
        new_config = validated_config(state, data)
        authorize_config_change(request, state.config, new_config)
        persist_config(state, new_config)
    return redacted_dict(new_config)[section]
