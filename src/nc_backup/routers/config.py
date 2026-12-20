"""Read/replace the tunable settings block `backup_server.config` — whole
(`/config`) or one section (`/config/{section}`).

`repositories` and `clusters` are data resources with their own endpoints; they
are not part of `/config` and are never touched here.
"""

from __future__ import annotations

from collections.abc import Callable
from http import HTTPStatus
from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException, Request, Response
from pydantic import BaseModel

from ..auth.rbac import Permission
from ..auth.security import CallerIdentity, require_perm
from ..config import AppConfig, CoreConfig, redacted_dict, secret_field_paths
from .errors import errors
from .common import (
    RequestModel,
    audit,
    merge_patch,
    persist_config,
    require_config_path,
    validated_config,
)

router = APIRouter(
    prefix="/api/v1",
    tags=["config"],
    dependencies=[Depends(require_perm(Permission.ALL_READ))],
)

# The `/config` API manages `backup_server.config` — these sections
# (system, backup, runner, notifications, api), each viewable and replaceable on
# its own. `repositories` and `clusters` have their own resources and are edited
# outside `/config`.
CONFIG_SECTIONS = tuple(CoreConfig.model_fields)


def _changed_leaf_paths(old: Any, new: Any, prefix: str = "") -> list[str]:
    """Dotted paths of every leaf differing between two config dumps. Recurses into
    dicts; scalars and lists compare as whole leaves, so a changed `clusters` list
    yields just `clusters` while nested objects yield `backup.retention.count`."""
    if isinstance(old, dict) and isinstance(new, dict):
        changed: list[str] = []
        for key in old.keys() | new.keys():
            sub = f"{prefix}.{key}" if prefix else key
            changed.extend(_changed_leaf_paths(old.get(key), new.get(key), sub))
        return changed
    return [prefix] if old != new else []


def config_change_detail(old: AppConfig, new: AppConfig) -> str | None:
    """Audit detail for a config write: the changed dotted paths. Field names only,
    never values, so secrets can't leak into the audit log; capped so a sweeping
    edit doesn't balloon the row."""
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


# Every config write is admin-only; anyone with read access may view the
# redacted config.
_config_writer = Depends(require_perm(Permission.CONFIG_ADMIN))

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


def _write_config(
    request: Request,
    ident: CallerIdentity,
    target: str,
    mutate: Callable[[dict[str, Any]], None],
    *,
    dry_run: bool = False,
) -> Any:
    """Shared write path for every config mutation: under the config lock,
    apply `mutate` to a dump of the current config, re-validate the whole
    thing (so cross-field rules still hold), persist atomically; then audit.
    Returns the new validated config.

    `dry_run` stops after validation: nothing persisted, nothing audited, and
    no lock taken — `state.config` is read once (persist swaps the reference),
    so N concurrent preflights cannot block real writes."""
    state = request.app.state
    require_config_path(state)  # a read-only app fails the dry run too
    if dry_run:
        data = state.config.model_dump(mode="json")
        mutate(data)
        return validated_config(state, data)
    with state.config_lock:
        old = state.config
        data = old.model_dump(mode="json")
        mutate(data)
        new_config = validated_config(state, data)
        persist_config(state, new_config)
    audit(
        state,
        ident,
        "config.write",
        target=target,
        detail=config_change_detail(old, new_config),
    )
    return new_config


@router.get("/config", responses=_CONFIG_RESPONSE)
def get_config(request: Request) -> dict[str, Any]:
    """Return the config block (system/backup/runner/…), secrets redacted."""
    return redacted_dict(request.app.state.config)["config"]


@router.patch("/config", responses=_CONFIG_RESPONSE | errors(400, 409))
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

    def mutate(data: dict[str, Any]) -> None:
        data["config"] = merge_patch(data["config"], body)

    return redacted_dict(_write_config(request, ident, "config", mutate))["config"]


@router.put("/config", responses=_CONFIG_RESPONSE | errors(400, 409))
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

    def mutate(data: dict[str, Any]) -> None:
        data["config"] = body

    return redacted_dict(_write_config(request, ident, "config", mutate))["config"]


class ValidationErrorItem(BaseModel):
    loc: list[str | int]
    msg: str


class ValidationResult(BaseModel):
    ok: bool
    errors: list[ValidationErrorItem]


@router.post(
    "/config/validate", response_model=ValidationResult, responses=errors(400, 409)
)
def validate_config(
    request: Request,
    body: dict[str, Any] = Body(...),
    ident: CallerIdentity = _config_writer,
) -> dict[str, Any]:
    """Dry-run a `PATCH /config` body: merge it over the current config and
    validate, writing and auditing nothing.

    A distinct path on purpose — never a `?dry_run=` flag on the mutating verb,
    which an un-upgraded backend would silently apply. The fleet write
    preflights through here; a 404/405 from an old backend correctly aborts it.
    Returns `{ok, errors:[{loc,msg}]}` only — never the validated config, which
    would echo a submitted secret back through the gateway.
    """

    def mutate(data: dict[str, Any]) -> None:
        data["config"] = merge_patch(data["config"], body)

    try:
        _write_config(request, ident, "config", mutate, dry_run=True)
    except HTTPException as exc:
        if exc.status_code != HTTPStatus.UNPROCESSABLE_ENTITY:
            raise
        detail = exc.detail
        if isinstance(detail, list):
            errors = [
                {"loc": e.get("loc", []), "msg": e.get("msg", "invalid")}
                for e in detail
            ]
        else:
            errors = [{"loc": [], "msg": str(detail)}]
        return {"ok": False, "errors": errors}
    return {"ok": True, "errors": []}


class SecretRevealRequest(RequestModel):
    path: str  # dotted path relative to the config block


class SecretRevealResponse(BaseModel):
    path: str
    value: str


@router.post(
    "/config/secret", response_model=SecretRevealResponse, responses=errors(400, 404)
)
def reveal_config_secret(
    request: Request,
    response: Response,
    body: SecretRevealRequest,
    ident: CallerIdentity = _config_writer,
) -> dict[str, str]:
    """Return the real value of one declared secret config field.

    The only endpoint that ever emits a stored secret: admin-only, audited per
    read (path, never value), and refusing any path outside the declared secret
    set — it can never read a non-secret field. POST (not GET) so the response
    is neither cacheable nor prefetchable; `Cache-Control: no-store` besides.
    """
    state = request.app.state
    if body.path not in secret_field_paths(type(state.config.config)):
        raise HTTPException(400, "not a declared secret config field")
    node: Any = state.config.config
    for part in body.path.split("."):
        node = getattr(node, part, None)
        if node is None:
            raise HTTPException(404, f"secret field '{body.path}' is not set")
    audit(state, ident, "config.secret.reveal", target=body.path)
    response.headers["Cache-Control"] = "no-store"
    # Never compressed: the body holds a secret next to text the request chose.
    response.headers["Content-Encoding"] = "identity"
    return {"path": body.path, "value": node}


@router.get("/config/{section}", responses=_SECTION_RESPONSE)
def get_config_section(request: Request, section: str) -> Any:
    """Return one config section (redacted); 404 if unknown."""
    if section not in CONFIG_SECTIONS:
        raise HTTPException(HTTPStatus.NOT_FOUND, unknown_section(section))
    return redacted_dict(request.app.state.config)["config"][section]


@router.patch("/config/{section}", responses=_SECTION_RESPONSE | errors(400, 409))
def patch_config_section(
    request: Request,
    section: str,
    body: Any = Body(...),
    ident: CallerIdentity = _config_writer,
) -> Any:
    """Merge-patch (RFC 7386) one config section; omitted fields keep their value."""
    if section not in CONFIG_SECTIONS:
        raise HTTPException(HTTPStatus.NOT_FOUND, unknown_section(section))

    def mutate(data: dict[str, Any]) -> None:
        data["config"][section] = merge_patch(data["config"].get(section), body)

    return redacted_dict(_write_config(request, ident, section, mutate))["config"][
        section
    ]


@router.put("/config/{section}", responses=_SECTION_RESPONSE | errors(400, 409))
def put_config_section(
    request: Request,
    section: str,
    value: Any = Body(...),
    ident: CallerIdentity = _config_writer,
) -> Any:
    """Replace one config section (full write); other sections preserved."""
    if section not in CONFIG_SECTIONS:
        raise HTTPException(HTTPStatus.NOT_FOUND, unknown_section(section))

    def mutate(data: dict[str, Any]) -> None:
        data["config"][section] = value

    return redacted_dict(_write_config(request, ident, section, mutate))["config"][
        section
    ]
