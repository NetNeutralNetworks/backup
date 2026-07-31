"""Gateway-local fleet endpoints: cross-server views served from `FleetCache`.

Unlike `/s/{server}/api/...` (which reverse-proxies one backend), these read the
local aggregation cache directly, so an "all servers" list is one SQLite query —
fast, correctly keyset-paginated, and still renderable when a backend is down
(each payload carries per-server `as_of` freshness). The ingest loop keeps the
cache near-real-time; the SPA polls these for the fleet views.

Permission model: the browser session's role is resolved against the built-in
role presets (`rbac.BUILTIN_ROLES`), fail-closed — a custom (non-built-in) role
is denied the aggregate views and falls back to the per-server proxy, which the
backend still authorizes. Audit is strictly `audit.read` so a viewer can't read
it here.

`/fleet/jobs/stream` and `/fleet/audit/stream` are the aggregate SSE endpoints:
they subscribe to the in-process `EventBroker` (fed by the ingest loops as live
events land) and fan job/audit events across servers to the browser, honoring the
same permission gate and `?servers=` scoping as their polled counterparts.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Awaitable, Callable

from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route

from ..config import ManagementConfig
from ..rbac import BUILTIN_ROLES, Permission

_MAX_LIMIT = 1000
_DEFAULT_LIMIT = 100
_SSE_KEEPALIVE = 15.0  # seconds between heartbeats when no event flows
_SSE_HEADERS = {"cache-control": "no-cache", "x-accel-buffering": "no"}


def make_fleet_routes(
    *,
    cache,
    mgmt: ManagementConfig,
    authed_ok: Callable[[Request], Awaitable[bool]],
    session_role: Callable[[Request], str | None],
    ingest,
    broker=None,
) -> list[Route]:
    server_ids = [s.id for s in mgmt.servers]
    servers_meta = [{"id": s.id, "label": s.label, "url": s.url} for s in mgmt.servers]
    known = set(server_ids)

    def _perm(request: Request, perm: Permission) -> bool:
        """Whether the session role grants `perm` per the built-in presets."""
        role = session_role(request)
        return perm in BUILTIN_ROLES.get(role or "", frozenset())

    def _requested_servers(
        request: Request,
    ) -> tuple[list[str] | None, Response | None]:
        """Parse `?servers=` (repeated or comma-joined) into a scope.

        Returns (scope, error): scope=None means all configured servers; an
        unknown id fails closed with a 400 rather than silently widening.
        """
        raw: list[str] = []
        for v in request.query_params.getlist("servers"):
            raw += [p for p in v.split(",") if p]
        if not raw:
            return None, None
        unknown = sorted({s for s in raw if s not in known})
        if unknown:
            return None, JSONResponse(
                {"detail": f"unknown server(s): {', '.join(unknown)}"}, status_code=400
            )
        scope: list[str] = []
        for s in raw:  # dedup, preserve order
            if s not in scope:
                scope.append(s)
        return scope, None

    def _as_of(scope: list[str] | None) -> dict[str, str | None]:
        ids = scope if scope is not None else server_ids
        return {sid: cache.reconciled_at(sid) for sid in ids}

    def _limit(request: Request) -> int:
        try:
            v = int(request.query_params.get("limit", _DEFAULT_LIMIT))
        except (TypeError, ValueError):
            v = _DEFAULT_LIMIT
        return max(1, min(v, _MAX_LIMIT))

    async def fleet_servers(request: Request) -> Response:
        """Per-server freshness + ingest liveness for the connected/cached badge."""
        if not await authed_ok(request):
            return JSONResponse({"detail": "authentication required"}, status_code=401)
        st = ingest.status() if ingest is not None else {}
        out = []
        for s in servers_meta:
            istat = st.get(s["id"], {})
            out.append(
                {
                    **s,
                    "reconciled_at": cache.reconciled_at(s["id"]),
                    "streams": cache.stream_reconciled(s["id"]),
                    "reconcile_ok": istat.get("reconcile_ok"),
                    "reconcile_error": istat.get("reconcile_error"),
                    "jobs_stream": istat.get("jobs_stream", False),
                    "audit_stream": istat.get("audit_stream", False),
                    "ingest": ingest is not None,
                }
            )
        return JSONResponse({"servers": out})

    async def fleet_jobs(request: Request) -> Response:
        """Newest-first jobs across servers, keyset-paginated."""
        if not await authed_ok(request):
            return JSONResponse({"detail": "authentication required"}, status_code=401)
        if not _perm(request, Permission.ALL_READ):
            return JSONResponse({"detail": "insufficient permissions"}, status_code=403)
        scope, err = _requested_servers(request)
        if err is not None:
            return err
        limit = _limit(request)
        try:
            jobs = cache.list_jobs(
                servers=scope,
                kind=request.query_params.get("kind") or None,
                status=request.query_params.get("status") or None,
                limit=limit,
                cursor=request.query_params.get("cursor") or None,
            )
        except ValueError:
            return JSONResponse({"detail": "bad cursor"}, status_code=400)
        next_cursor = None
        if len(jobs) == limit:  # a full page — there may be more
            last = jobs[-1]
            next_cursor = f"{last['created_at']}|{last['server_id']}|{last['id']}"
        return JSONResponse(
            {"jobs": jobs, "next_cursor": next_cursor, "as_of": _as_of(scope)}
        )

    async def fleet_vms(request: Request) -> Response:
        """Current per-VM state across servers (protection status overview)."""
        if not await authed_ok(request):
            return JSONResponse({"detail": "authentication required"}, status_code=401)
        if not _perm(request, Permission.ALL_READ):
            return JSONResponse({"detail": "insufficient permissions"}, status_code=403)
        scope, err = _requested_servers(request)
        if err is not None:
            return err
        return JSONResponse(
            {"vms": cache.vm_states(servers=scope), "as_of": _as_of(scope)}
        )

    async def fleet_audit(request: Request) -> Response:
        """Audit rows across servers, newest-first (audit.read only)."""
        if not await authed_ok(request):
            return JSONResponse({"detail": "authentication required"}, status_code=401)
        if not _perm(request, Permission.AUDIT_READ):
            return JSONResponse({"detail": "insufficient permissions"}, status_code=403)
        scope, err = _requested_servers(request)
        if err is not None:
            return err
        actions: list[str] = []
        for v in request.query_params.getlist("actions"):
            actions += [p for p in v.split(",") if p]
        rows = cache.recent_audit(
            servers=scope, actions=actions or None, limit=_limit(request)
        )
        return JSONResponse({"audit": rows, "as_of": _as_of(scope)})

    async def fleet_metrics_backups(request: Request) -> Response:
        """Backup-performance samples across servers (duration/throughput/sizes).

        Backup-level metrics only — host/resource series aren't mirrored into the
        fleet cache, so those stay per-server."""
        if not await authed_ok(request):
            return JSONResponse({"detail": "authentication required"}, status_code=401)
        if not _perm(request, Permission.METRICS_READ):
            return JSONResponse({"detail": "insufficient permissions"}, status_code=403)
        scope, err = _requested_servers(request)
        if err is not None:
            return err
        samples = cache.backup_summaries(
            servers=scope,
            kind=request.query_params.get("kind") or None,
            since=request.query_params.get("since") or None,
            limit=_limit(request),
        )
        return JSONResponse({"samples": samples, "as_of": _as_of(scope)})

    async def fleet_metrics_success(request: Request) -> Response:
        """Per-server backup success counts bucketed over time (success-rate trend)."""
        if not await authed_ok(request):
            return JSONResponse({"detail": "authentication required"}, status_code=401)
        if not _perm(request, Permission.METRICS_READ):
            return JSONResponse({"detail": "insufficient permissions"}, status_code=403)
        scope, err = _requested_servers(request)
        if err is not None:
            return err
        try:
            bucket = int(request.query_params.get("bucket", 86400))
        except (TypeError, ValueError):
            bucket = 86400
        samples = cache.backup_success_series(
            servers=scope,
            since=request.query_params.get("since") or None,
            bucket=bucket,
        )
        return JSONResponse(
            {"bucket": bucket, "samples": samples, "as_of": _as_of(scope)}
        )

    async def _sse(
        request: Request, channel: str, key: str, scope: list[str] | None
    ) -> AsyncIterator[bytes]:
        """Yield SSE frames for one broker channel, filtered to `scope`.

        A `wait_for` timeout doubles as a keepalive and a disconnect check, so a
        client that goes away is dropped within one keepalive interval even when
        no events are flowing."""
        q = broker.subscribe(channel)
        try:
            yield b": connected\n\n"
            while True:
                if await request.is_disconnected():
                    break
                try:
                    server_id, payload = await asyncio.wait_for(
                        q.get(), timeout=_SSE_KEEPALIVE
                    )
                except asyncio.TimeoutError:
                    yield b": keepalive\n\n"
                    continue
                if scope is not None and server_id not in scope:
                    continue
                frame = json.dumps({"server_id": server_id, key: payload})
                yield f"data: {frame}\n\n".encode()
        finally:
            broker.unsubscribe(channel, q)

    def _stream_response(
        request: Request, channel: str, key: str, scope: list[str] | None
    ) -> Response:
        return StreamingResponse(
            _sse(request, channel, key, scope),
            media_type="text/event-stream",
            headers=_SSE_HEADERS,
        )

    async def fleet_jobs_stream(request: Request) -> Response:
        """Live SSE of job lifecycle events across servers (aggregate push)."""
        if not await authed_ok(request):
            return JSONResponse({"detail": "authentication required"}, status_code=401)
        if not _perm(request, Permission.ALL_READ):
            return JSONResponse({"detail": "insufficient permissions"}, status_code=403)
        if broker is None:
            return JSONResponse(
                {"detail": "live fleet stream unavailable"}, status_code=503
            )
        scope, err = _requested_servers(request)
        if err is not None:
            return err
        return _stream_response(request, "jobs", "job", scope)

    async def fleet_audit_stream(request: Request) -> Response:
        """Live SSE of audit rows across servers (audit.read only)."""
        if not await authed_ok(request):
            return JSONResponse({"detail": "authentication required"}, status_code=401)
        if not _perm(request, Permission.AUDIT_READ):
            return JSONResponse({"detail": "insufficient permissions"}, status_code=403)
        if broker is None:
            return JSONResponse(
                {"detail": "live fleet stream unavailable"}, status_code=503
            )
        scope, err = _requested_servers(request)
        if err is not None:
            return err
        return _stream_response(request, "audit", "row", scope)

    return [
        Route("/fleet/servers", fleet_servers, methods=["GET"]),
        Route("/fleet/jobs/stream", fleet_jobs_stream, methods=["GET"]),
        Route("/fleet/jobs", fleet_jobs, methods=["GET"]),
        Route("/fleet/vms", fleet_vms, methods=["GET"]),
        Route("/fleet/audit/stream", fleet_audit_stream, methods=["GET"]),
        Route("/fleet/audit", fleet_audit, methods=["GET"]),
        Route("/fleet/metrics/backups", fleet_metrics_backups, methods=["GET"]),
        Route("/fleet/metrics/success", fleet_metrics_success, methods=["GET"]),
    ]
