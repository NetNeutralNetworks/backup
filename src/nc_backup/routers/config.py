"""Config read/replace — whole (`/config`) or a single section (`/config/{section}`)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, HTTPException, Request

from ..config import redacted_dict
from .common import (
    CONFIG_SECTIONS,
    authorize_config_change,
    persist_config,
    unknown_section,
    validated_config,
)

router = APIRouter(prefix="/api/v1")


@router.get("/config")
def get_config(request: Request) -> dict[str, Any]:
    """Return the whole config, secrets redacted."""
    return redacted_dict(request.app.state.config)


@router.put("/config")
def put_config(request: Request, body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """Replace the whole config (validated, atomic write).

    Validated manually against the runtime config type so a `GET /config` →
    `PUT /config` round-trip works on a real server (whose config carries the
    service-level `enabled` flag).
    """
    state = request.app.state
    with state.config_lock:
        new_config = validated_config(state, body)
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
