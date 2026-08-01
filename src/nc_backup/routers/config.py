"""Read/replace the tunable settings block `backup_server.config` — whole
(`/config`) or one section (`/config/{section}`).

`repositories` and `clusters` are data resources with their own endpoints; they
are not part of `/config` and are never touched here.
"""

from __future__ import annotations

from http import HTTPStatus
from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException, Request

from ..config import CoreConfig, redacted_dict
from ..rbac import Permission
from ..security import CallerIdentity, require_perm
from .common import (
    CONFIG_SECTIONS,
    audit,
    authorize_config_change,
    config_change_detail,
    merge_patch,
    persist_config,
    unknown_section,
    validated_config,
)

router = APIRouter(
    prefix="/api/v1",
    tags=["config"],
    dependencies=[Depends(require_perm(Permission.ALL_READ))],
)

# A config edit needs config.write; whether it may touch admin-only fields is
# decided per-field by authorize_config_change (config.admin bypasses the limit).
_config_writer = Depends(require_perm(Permission.CONFIG_WRITE))

# Docs-only response schemas: payloads are built by redacted_dict (secrets
# masked), so they are documented as CoreConfig rather than validated against
# it — a masked secret must never fail a field validator on the way out.
_CONFIG_RESPONSE: dict[int | str, dict[str, Any]] = {
    200: {"model": CoreConfig, "description": "The config block, secrets redacted."}
}
_SECTION_RESPONSE: dict[int | str, dict[str, Any]] = {
    200: {
        "description": "One config section, secrets redacted.",
        "content": {
            "application/json": {
                "schema": {
                    "type": "object",
                    "description": "The CoreConfig subschema named by `section`.",
                }
            }
        },
    }
}


@router.get("/config", responses=_CONFIG_RESPONSE)
def get_config(request: Request) -> dict[str, Any]:
    """Return the config block (system/backup/runner/…), secrets redacted."""
    return redacted_dict(request.app.state.config)["config"]


@router.patch("/config", responses=_CONFIG_RESPONSE)
def patch_config(
    request: Request,
    body: dict[str, Any] = Body(...),
    ident: CallerIdentity = _config_writer,
) -> dict[str, Any]:
    """Partially update the config block via JSON Merge Patch (RFC 7386).

    The body carries only the fields to change, merged over the current config;
    omitted fields (including secrets) keep their stored values, so no secret is
    ever round-tripped. A null removes a field (it then takes its default).
    """
    state = request.app.state
    with state.config_lock:
        old = state.config
        data = old.model_dump(mode="json")
        data["config"] = merge_patch(data["config"], body)
        new_config = validated_config(state, data)
        authorize_config_change(ident, old, new_config)
        persist_config(state, new_config)
    audit(
        state,
        ident,
        "config.write",
        target="config",
        detail=config_change_detail(old, new_config),
    )
    return redacted_dict(new_config)["config"]


@router.put("/config", responses=_CONFIG_RESPONSE)
def put_config(
    request: Request,
    body: dict[str, Any] = Body(...),
    ident: CallerIdentity = _config_writer,
) -> dict[str, Any]:
    """Replace the whole config block (validated, atomic write).

    A full replacement: the body must carry real secrets, not the redaction
    mask from `GET /config` (that is rejected with 422). To edit part of the
    config without resupplying secrets, use `PATCH /config`.
    """
    state = request.app.state
    with state.config_lock:
        old = state.config
        data = old.model_dump(mode="json")
        data["config"] = body
        new_config = validated_config(state, data)
        authorize_config_change(ident, old, new_config)
        persist_config(state, new_config)
    audit(
        state,
        ident,
        "config.write",
        target="config",
        detail=config_change_detail(old, new_config),
    )
    return redacted_dict(new_config)["config"]


@router.get("/config/{section}", responses=_SECTION_RESPONSE)
def get_config_section(request: Request, section: str) -> Any:
    """Return one config section (redacted); 404 if unknown."""
    if section not in CONFIG_SECTIONS:
        raise HTTPException(HTTPStatus.NOT_FOUND, unknown_section(section))
    return redacted_dict(request.app.state.config)["config"][section]


@router.patch("/config/{section}", responses=_SECTION_RESPONSE)
def patch_config_section(
    request: Request,
    section: str,
    body: Any = Body(...),
    ident: CallerIdentity = _config_writer,
) -> Any:
    """Merge-patch (RFC 7386) one config section; omitted fields keep their value."""
    if section not in CONFIG_SECTIONS:
        raise HTTPException(HTTPStatus.NOT_FOUND, unknown_section(section))
    state = request.app.state
    with state.config_lock:
        old = state.config
        data = old.model_dump(mode="json")
        data["config"][section] = merge_patch(data["config"].get(section), body)
        new_config = validated_config(state, data)
        authorize_config_change(ident, old, new_config)
        persist_config(state, new_config)
    audit(
        state,
        ident,
        "config.write",
        target=section,
        detail=config_change_detail(old, new_config),
    )
    return redacted_dict(new_config)["config"][section]


@router.put("/config/{section}", responses=_SECTION_RESPONSE)
def put_config_section(
    request: Request,
    section: str,
    value: Any = Body(...),
    ident: CallerIdentity = _config_writer,
) -> Any:
    """Replace one config section (full write); other sections preserved."""
    if section not in CONFIG_SECTIONS:
        raise HTTPException(HTTPStatus.NOT_FOUND, unknown_section(section))
    # Full write of the section: splice into the current config and
    # re-validate the whole thing (so cross-field rules still hold).
    state = request.app.state
    with state.config_lock:
        old = state.config
        data = old.model_dump(mode="json")
        data["config"][section] = value
        new_config = validated_config(state, data)
        authorize_config_change(ident, old, new_config)
        persist_config(state, new_config)
    audit(
        state,
        ident,
        "config.write",
        target=section,
        detail=config_change_detail(old, new_config),
    )
    return redacted_dict(new_config)["config"][section]
