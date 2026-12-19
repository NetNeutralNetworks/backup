"""Gateway-local routes for managing the backup servers this gateway proxies.

The browser equivalent of `nbctl gateway servers add|list|rm`. Validating the
token, rejecting duplicates and writing the bundle is all `cli.enroll`; these
routes are the HTTP skin plus its access control.

Three gates on every mutation, in order: an authenticated session, the
`config.admin` permission (the only permission that grants any config write),
and a same-origin check — the session cookie's SameSite=lax is the only other
CSRF defence.

**Nothing here takes effect until `serve-gateway` restarts.** `create_app` builds
each server's mTLS client, signing key and ingest tasks once at startup, so a
server written here has no client until the process comes back. `restart_required`
reports that by diffing the config file against what this process loaded, which
catches CLI and hand edits too.
"""

from __future__ import annotations

import asyncio
import json
import logging
import pathlib
from http import HTTPStatus
from typing import Any
from collections.abc import Awaitable, Callable

from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from ..cli import enroll
from ..config import BackendServer, GatewayConfig, load_gateway_config
from ..auth.rbac import Permission, role_grants
from .responses import (
    admin_required,
    body_too_large,
    cross_origin_refused,
    error,
    read_body,
    unauthorized,
)

logger = logging.getLogger(__name__)

# What the token itself is called in an error the browser may see. `enroll.decode`
# wraps pydantic's ValidationError, which can echo the input it rejected — and the
# input is a private key, so decode failures never surface their cause.
_BAD_TOKEN = "not a valid enrollment string"
_MAX_BODY = 256 * 1024  # an enrollment string is a few KiB


def _entry_key(s: BackendServer) -> tuple:
    """Everything about an entry that `create_app` bakes in at startup."""
    return (s.id, s.label, str(s.url))


def restart_required(
    running: GatewayConfig, config_path: pathlib.Path | str | None
) -> bool:
    """True when the config file no longer matches what this process is serving.

    Compares the whole of each `servers[]` entry, so a changed URL counts as much
    as an added server. Bundle paths are derived from the id, so a re-enrollment
    that only rewrote the bundle files isn't visible here — the mutation routes
    report restart_required themselves. Unreadable or unset config → False: a
    banner nobody can act on is worse than none.
    """
    if config_path is None:
        return False
    try:
        on_disk = load_gateway_config(config_path).gateway
    except OSError, ValueError:
        return False
    return [_entry_key(s) for s in on_disk.servers] != [
        _entry_key(s) for s in running.servers
    ]


def make_server_routes(
    *,
    gateway: GatewayConfig,
    authed_ok: Callable[[Request], Awaitable[bool]],
    session_identity: Callable[[Request], tuple[str | None, str | None]],
    same_origin: Callable[[Request], bool],
    config_path: pathlib.Path | str | None = None,
    store: Any = None,
    live_ids: frozenset[str] = frozenset(),
    fleet_cache: Any = None,
) -> list[Route]:
    """Routes for reading and editing `gateway.servers`.

    `live_ids` are the servers this process actually built a client for, so the UI
    can mark an entry as configured-but-not-yet-serving.
    """

    async def _deny(request: Request, *, mutating: bool) -> Response | None:
        """The shared gate. Returns a response to send, or None to proceed."""
        if not await authed_ok(request):
            return unauthorized()
        if not role_grants(session_identity(request)[1], Permission.CONFIG_ADMIN):
            return admin_required()
        if not mutating:
            return None
        if not same_origin(request):
            return cross_origin_refused()
        if config_path is None:
            return JSONResponse(
                {"detail": "the gateway config file location is unknown"},
                status_code=HTTPStatus.SERVICE_UNAVAILABLE,
            )
        return None

    def _enroll_failed(
        exc: Exception, action: str, server_id: str, *, missing: HTTPStatus
    ) -> Response:
        """The shared failure ladder for an enrollment mutation.

        `missing` is the status an EnrollmentError maps to — 400 for a bad token
        on add/update, 404 for removing a server that isn't enrolled.
        """
        if isinstance(exc, enroll.EnrollmentError):
            return error(str(exc), missing)
        # `add` fails before an id is known, so name the server only when we have one.
        target = f" '{server_id}'" if server_id else ""
        logger.error("gateway: could not %s server%s: %s", action, target, exc)
        verb = "remove" if action == "remove" else "write"
        return error(
            f"could not {verb} the server's files", HTTPStatus.INTERNAL_SERVER_ERROR
        )

    def _audit(request: Request, event: str, target: str, detail: str = "") -> None:
        if store is None:
            return
        store.record_auth(
            f"servers.{event}",
            actor=session_identity(request)[0],
            role=session_identity(request)[1],
            mechanism="gateway",
            detail=f"{target}{f' ({detail})' if detail else ''}",
        )

    def _public(entry: BackendServer) -> dict:
        """An entry as the browser may see it — never the certificate material."""
        return {
            "id": entry.id,
            "label": entry.label,
            "url": str(entry.url),
            "live": entry.id in live_ids,
        }

    async def _body(request: Request) -> dict | None:
        """The JSON object sent; None when it is too large to read."""
        raw = await read_body(request, _MAX_BODY)
        if raw is None:
            return None
        try:
            data = json.loads(raw)
        except ValueError:
            raise enroll.EnrollmentError("expected a JSON object")
        if not isinstance(data, dict):
            raise enroll.EnrollmentError("expected a JSON object")
        return data

    def _token(data: dict) -> enroll.EnrollmentPayload | None:
        """Decode the enrollment string, if one was sent."""
        raw = data.get("token")
        if raw is None or not str(raw).strip():
            return None
        try:
            return enroll.decode(str(raw))
        except enroll.EnrollmentError:
            # Deliberately not `from exc` in the message: it can quote the key.
            raise enroll.EnrollmentError(_BAD_TOKEN)

    def _current() -> GatewayConfig:
        """The config as it is on disk, which is what a mutation edits."""
        if config_path is None:
            return gateway
        return load_gateway_config(config_path).gateway

    async def list_servers(request: Request) -> Response:
        denied = await _deny(request, mutating=False)
        if denied is not None:
            return denied
        return JSONResponse(
            {
                "servers": [_public(s) for s in _current().servers],
                "restart_required": restart_required(gateway, config_path),
            }
        )

    async def add_server(request: Request) -> Response:
        denied = await _deny(request, mutating=True)
        if denied is not None:
            return denied
        try:
            data = await _body(request)
            if data is None:
                return body_too_large()
            payload = _token(data)
            if payload is None:
                raise enroll.EnrollmentError("an enrollment string is required")
            for field in ("id", "label", "url"):
                value = data.get(field)
                if value:
                    setattr(payload, field, str(value))
            payload.id = payload.id.lower()
            entry = enroll.install(payload, config_path, force=bool(data.get("force")))
        except (enroll.EnrollmentError, OSError) as exc:
            return _enroll_failed(exc, "add", "", missing=HTTPStatus.BAD_REQUEST)
        _audit(request, "add", entry.id, str(entry.url))
        return JSONResponse(
            {"server": _public(entry), "restart_required": True},
            status_code=HTTPStatus.CREATED,
        )

    async def update_server(request: Request) -> Response:
        denied = await _deny(request, mutating=True)
        if denied is not None:
            return denied
        server_id = request.path_params["server"]
        try:
            data = await _body(request)
            if data is None:
                return body_too_large()
            entry = enroll.update(
                server_id,
                config_path,
                label=data.get("label"),
                url=data.get("url"),
                payload=_token(data),
                force=bool(data.get("force")),
            )
        except (enroll.EnrollmentError, OSError) as exc:
            return _enroll_failed(
                exc, "update", server_id, missing=HTTPStatus.BAD_REQUEST
            )
        _audit(request, "update", entry.id, str(entry.url))
        return JSONResponse({"server": _public(entry), "restart_required": True})

    async def remove_server(request: Request) -> Response:
        denied = await _deny(request, mutating=True)
        if denied is not None:
            return denied
        server_id = request.path_params["server"]
        try:
            entry, _ = enroll.remove(server_id, config_path)
        except (enroll.EnrollmentError, OSError) as exc:
            return _enroll_failed(
                exc, "remove", server_id, missing=HTTPStatus.NOT_FOUND
            )
        if fleet_cache is not None:
            # Drop the server's mirrored rows now; nothing refreshes them once
            # the enrollment is gone. Best-effort — the removal itself is done.
            try:
                await asyncio.to_thread(fleet_cache.purge_server, entry.id)
            except Exception:  # pragma: no cover - defensive
                logger.exception(
                    "gateway: could not purge cached rows for '%s'", entry.id
                )
        _audit(request, "remove", entry.id)
        return JSONResponse({"server": _public(entry), "restart_required": True})

    return [
        Route("/gateway/servers", list_servers, methods=["GET"]),
        Route("/gateway/servers", add_server, methods=["POST"]),
        Route("/gateway/servers/{server}", update_server, methods=["PATCH"]),
        Route("/gateway/servers/{server}", remove_server, methods=["DELETE"]),
    ]
