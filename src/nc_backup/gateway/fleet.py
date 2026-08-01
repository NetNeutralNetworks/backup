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
import datetime
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from http import HTTPStatus
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route

from ..config import GatewayConfig
from ..rbac import BUILTIN_ROLES, Permission
from ..security import ASSERTION_HEADER

_MAX_LIMIT = 1000
_DEFAULT_LIMIT = 100
_SSE_KEEPALIVE = 15.0  # seconds between heartbeats when no event flows
_SSE_HEADERS = {"cache-control": "no-cache", "x-accel-buffering": "no"}
_FANOUT_CONCURRENCY = 12  # cap simultaneous upstream reads in a fan-out
_FANOUT_TTL = 10.0  # seconds a fan-out result is shared across viewers
_FANOUT_KEY_BUCKET = 10  # seconds; since/until quantized in the cache key


def _bucket_ts(value: str) -> object:
    """An ISO timestamp's _FANOUT_KEY_BUCKET-second bucket, for key equality.

    Charts quantize `since` per redraw tick, so exact values never repeat across
    polls or viewers; bucketing lets near-identical windows share one fan-out.
    Unparseable values key as themselves (fail safe: no sharing)."""
    try:
        dt = datetime.datetime.fromisoformat(str(value))
    except ValueError:
        return value
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.UTC)
    return int(dt.timestamp()) // _FANOUT_KEY_BUCKET


class SharedResults:
    """Single-flight + short-TTL sharing for identical upstream sweeps.

    Concurrent callers of the same key collapse onto one in-flight fetch and
    the result is reused for `ttl` seconds, so N viewers cost one sweep per
    window. `invalidate()` (called by the proxy after a mutating request)
    drops everything and generation-guards in-flight fetches so a sweep that
    started before the write can't re-cache pre-write data."""

    def __init__(self, ttl: float = _FANOUT_TTL) -> None:
        self._ttl = ttl
        self._cache: dict[tuple, tuple[float, Any]] = {}
        self._inflight: dict[tuple, asyncio.Task] = {}
        self._gen = 0

    def invalidate(self) -> None:
        self._gen += 1
        self._cache.clear()
        self._inflight.clear()  # running fetches finish but won't be cached

    async def get(self, key: tuple, fetch: Callable[[], Awaitable[Any]]) -> Any:
        now = asyncio.get_running_loop().time()
        hit = self._cache.get(key)
        if hit is not None and now - hit[0] < self._ttl:
            return hit[1]
        task = self._inflight.get(key)
        if task is None:
            gen = self._gen

            async def run() -> Any:
                res = await fetch()
                done = asyncio.get_running_loop().time()
                if gen == self._gen:
                    self._cache[key] = (done, res)
                    for k in [  # sweep expired entries while we're here
                        k
                        for k, (ts, _) in self._cache.items()
                        if done - ts >= self._ttl
                    ]:
                        del self._cache[k]
                return res

            task = asyncio.create_task(run())
            self._inflight[key] = task
            task.add_done_callback(
                lambda t: (
                    self._inflight.pop(key, None)
                    if self._inflight.get(key) is t
                    else None
                )
            )
        return await task


def make_fleet_routes(
    *,
    cache,
    gateway: GatewayConfig,
    authed_ok: Callable[[Request], Awaitable[bool]],
    session_role: Callable[[Request], str | None],
    ingest,
    broker=None,
    clients: dict | None = None,
    mint_assertion: Callable[[str, str, str], str | None] | None = None,
    session_identity: Callable[[Request], tuple[str | None, str | None]] | None = None,
    relay=None,
    shared: SharedResults | None = None,
) -> list[Route]:
    shared = shared or SharedResults()
    server_ids = [s.id for s in gateway.servers]
    servers_meta = [
        {"id": s.id, "label": s.label, "url": s.url} for s in gateway.servers
    ]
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
                {"detail": f"unknown server(s): {', '.join(unknown)}"},
                status_code=HTTPStatus.BAD_REQUEST,
            )
        return list(dict.fromkeys(raw)), None  # dedup, preserve order

    def _as_of(scope: list[str] | None) -> dict[str, str | None]:
        ids = scope if scope is not None else server_ids
        return {sid: cache.reconciled_at(sid) for sid in ids}

    def _limit(request: Request) -> int:
        try:
            v = int(request.query_params.get("limit", _DEFAULT_LIMIT))
        except (TypeError, ValueError):
            v = _DEFAULT_LIMIT
        return max(1, min(v, _MAX_LIMIT))

    async def _fanout(
        request: Request, scope: list[str] | None, path: str, params: dict
    ) -> tuple[dict[str, dict], dict[str, str]]:
        """GET `/api/v1{path}` from each scoped server concurrently, as the
        session user. Returns (results, errors) keyed by server_id — a mint
        failure or unreachable backend becomes that server's error, never a
        whole-request failure (fail soft per server)."""
        ids = scope if scope is not None else server_ids
        user, role = session_identity(request) if session_identity else (None, None)
        results: dict[str, dict] = {}
        errors: dict[str, str] = {}
        sem = asyncio.Semaphore(_FANOUT_CONCURRENCY)

        async def one(sid: str) -> None:
            client = (clients or {}).get(sid)
            token = (
                mint_assertion(sid, user, role) if (mint_assertion and user) else None
            )
            if client is None or token is None:
                errors[sid] = "no signing key or client for server"
                return
            try:
                async with sem:
                    resp = await client.get(
                        "/api/v1" + path,
                        params=params,
                        headers={ASSERTION_HEADER: token},
                    )
                resp.raise_for_status()
                results[sid] = resp.json()
            except Exception as exc:  # noqa: BLE001 — one bad backend must not fail all
                errors[sid] = str(exc)

        await asyncio.gather(*(one(sid) for sid in ids))
        return results, errors

    def _fanout_key(scope: list[str] | None, path: str, params: dict) -> tuple:
        parts = tuple(
            (k, _bucket_ts(params[k]) if k in ("since", "until") else params[k])
            for k in sorted(params)
        )
        return (path, tuple(scope or ()), parts)

    async def _shared_fanout(
        request: Request, scope: list[str] | None, path: str, params: dict
    ) -> tuple[dict[str, dict], dict[str, str]]:
        """`_fanout` through `SharedResults`: one upstream sweep per identical
        window per TTL, whatever the viewer count.

        The window edge can be off by a few seconds versus the exact `since`
        asked for (see `_bucket_ts`); charts trim to their domain client-side.
        Upstream reads run as the first requester's identity — every sharer has
        already passed the same permission gate here."""
        key = _fanout_key(scope, path, params)
        return await shared.get(key, lambda: _fanout(request, scope, path, params))

    async def fleet_servers(request: Request) -> Response:
        """Per-server freshness + ingest liveness for the connected/cached badge."""
        if not await authed_ok(request):
            return JSONResponse(
                {"detail": "authentication required"},
                status_code=HTTPStatus.UNAUTHORIZED,
            )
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
            return JSONResponse(
                {"detail": "authentication required"},
                status_code=HTTPStatus.UNAUTHORIZED,
            )
        if not _perm(request, Permission.ALL_READ):
            return JSONResponse(
                {"detail": "insufficient permissions"}, status_code=HTTPStatus.FORBIDDEN
            )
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
            return JSONResponse(
                {"detail": "bad cursor"}, status_code=HTTPStatus.BAD_REQUEST
            )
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
            return JSONResponse(
                {"detail": "authentication required"},
                status_code=HTTPStatus.UNAUTHORIZED,
            )
        if not _perm(request, Permission.ALL_READ):
            return JSONResponse(
                {"detail": "insufficient permissions"}, status_code=HTTPStatus.FORBIDDEN
            )
        scope, err = _requested_servers(request)
        if err is not None:
            return err
        return JSONResponse(
            {"vms": cache.vm_states(servers=scope), "as_of": _as_of(scope)}
        )

    def _per_server_fanout_payload(
        scope: list[str] | None,
        results: dict[str, dict],
        errors: dict[str, str],
        key: str,
    ) -> list[dict]:
        """[{server_id, <key>: [...]} | {server_id, error}] in configured order.

        Backend collections are enveloped (`{"<key>": [...]}`); unwrap here."""
        out: list[dict] = []
        for sid in scope if scope is not None else server_ids:
            if sid in errors:
                out.append({"server_id": sid, "error": errors[sid]})
            else:
                data = results.get(sid)
                rows = data.get(key) if isinstance(data, dict) else None
                out.append(
                    {"server_id": sid, key: rows if isinstance(rows, list) else []}
                )
        return out

    async def fleet_clusters(request: Request) -> Response:
        """Cluster inventory across servers — live shared fan-out.

        Config-derived, so not mirrored into the cache (a post-edit read must
        not be stale); instead identical sweeps are shared briefly and the
        proxy invalidates on mutating requests."""
        if not await authed_ok(request):
            return JSONResponse(
                {"detail": "authentication required"},
                status_code=HTTPStatus.UNAUTHORIZED,
            )
        if not _perm(request, Permission.ALL_READ):
            return JSONResponse(
                {"detail": "insufficient permissions"}, status_code=HTTPStatus.FORBIDDEN
            )
        scope, err = _requested_servers(request)
        if err is not None:
            return err
        results, errors = await _shared_fanout(request, scope, "/clusters", {})
        return JSONResponse(
            {"servers": _per_server_fanout_payload(scope, results, errors, "clusters")}
        )

    async def fleet_repositories(request: Request) -> Response:
        """Repository list + usage across servers — live shared fan-out (same
        freshness contract as `fleet_clusters`)."""
        if not await authed_ok(request):
            return JSONResponse(
                {"detail": "authentication required"},
                status_code=HTTPStatus.UNAUTHORIZED,
            )
        if not _perm(request, Permission.ALL_READ):
            return JSONResponse(
                {"detail": "insufficient permissions"}, status_code=HTTPStatus.FORBIDDEN
            )
        scope, err = _requested_servers(request)
        if err is not None:
            return err
        results, errors = await _shared_fanout(request, scope, "/repositories", {})
        return JSONResponse(
            {
                "servers": _per_server_fanout_payload(
                    scope, results, errors, "repositories"
                )
            }
        )

    async def fleet_orphans(request: Request) -> Response:
        """Orphaned backups across servers — live shared fan-out (same
        freshness contract as `fleet_clusters`)."""
        if not await authed_ok(request):
            return JSONResponse(
                {"detail": "authentication required"},
                status_code=HTTPStatus.UNAUTHORIZED,
            )
        if not _perm(request, Permission.ALL_READ):
            return JSONResponse(
                {"detail": "insufficient permissions"}, status_code=HTTPStatus.FORBIDDEN
            )
        scope, err = _requested_servers(request)
        if err is not None:
            return err
        results, errors = await _shared_fanout(request, scope, "/orphans", {})
        return JSONResponse(
            {"servers": _per_server_fanout_payload(scope, results, errors, "orphans")}
        )

    async def fleet_mounts(request: Request) -> Response:
        """Open file-restore mounts across servers — live shared fan-out (a
        mount is a live device on its own server, so it is never cached)."""
        if not await authed_ok(request):
            return JSONResponse(
                {"detail": "authentication required"},
                status_code=HTTPStatus.UNAUTHORIZED,
            )
        if not _perm(request, Permission.ALL_READ):
            return JSONResponse(
                {"detail": "insufficient permissions"}, status_code=HTTPStatus.FORBIDDEN
            )
        scope, err = _requested_servers(request)
        if err is not None:
            return err
        results, errors = await _shared_fanout(request, scope, "/mounts", {})
        return JSONResponse(
            {"servers": _per_server_fanout_payload(scope, results, errors, "mounts")}
        )

    async def fleet_schedules(request: Request) -> Response:
        """Recurring + one-off schedules across servers (cache-backed; the
        ingest loop re-pulls a server's snapshot on its job events, so a one-off
        firing lands here before the browser's event-driven refresh)."""
        if not await authed_ok(request):
            return JSONResponse(
                {"detail": "authentication required"},
                status_code=HTTPStatus.UNAUTHORIZED,
            )
        if not _perm(request, Permission.ALL_READ):
            return JSONResponse(
                {"detail": "insufficient permissions"}, status_code=HTTPStatus.FORBIDDEN
            )
        scope, err = _requested_servers(request)
        if err is not None:
            return err
        data = cache.schedules(servers=scope)
        return JSONResponse({**data, "as_of": _as_of(scope)})

    async def fleet_audit(request: Request) -> Response:
        """Audit rows across servers, newest-first (audit.read only)."""
        if not await authed_ok(request):
            return JSONResponse(
                {"detail": "authentication required"},
                status_code=HTTPStatus.UNAUTHORIZED,
            )
        if not _perm(request, Permission.AUDIT_READ):
            return JSONResponse(
                {"detail": "insufficient permissions"}, status_code=HTTPStatus.FORBIDDEN
            )
        scope, err = _requested_servers(request)
        if err is not None:
            return err
        actions: list[str] = []
        for v in request.query_params.getlist("actions"):
            actions += [p for p in v.split(",") if p]
        q = request.query_params
        rows = cache.recent_audit(
            servers=scope,
            actions=actions or None,
            actor=q.get("actor") or None,
            category=q.get("category") or None,
            since=q.get("since") or None,
            limit=_limit(request),
        )
        return JSONResponse({"audit": rows, "as_of": _as_of(scope)})

    async def fleet_metrics_backups(request: Request) -> Response:
        """Backup-performance samples across servers (duration/throughput/sizes).

        Cache-backed (backup-level). Host/repository series aren't mirrored —
        those are fanned out live, shared briefly across viewers (see
        `fleet_metrics_host` / `fleet_metrics_repositories`)."""
        if not await authed_ok(request):
            return JSONResponse(
                {"detail": "authentication required"},
                status_code=HTTPStatus.UNAUTHORIZED,
            )
        if not _perm(request, Permission.METRICS_READ):
            return JSONResponse(
                {"detail": "insufficient permissions"}, status_code=HTTPStatus.FORBIDDEN
            )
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
            return JSONResponse(
                {"detail": "authentication required"},
                status_code=HTTPStatus.UNAUTHORIZED,
            )
        if not _perm(request, Permission.METRICS_READ):
            return JSONResponse(
                {"detail": "insufficient permissions"}, status_code=HTTPStatus.FORBIDDEN
            )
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

    # ---- live fan-out (host + repository) served from each backend on demand ----

    async def fleet_metrics_host(request: Request) -> Response:
        """Host + service resource samples across servers, fanned out live.

        The api servers own and expose these; the gateway seeds the charts here
        (one shared fan-out per TTL window across all viewers) and the SSE relay
        keeps them live. Each sample is tagged with `server_id` so the UI splits
        them into per-server overlays."""
        if not await authed_ok(request):
            return JSONResponse(
                {"detail": "authentication required"},
                status_code=HTTPStatus.UNAUTHORIZED,
            )
        if not _perm(request, Permission.METRICS_READ):
            return JSONResponse(
                {"detail": "insufficient permissions"}, status_code=HTTPStatus.FORBIDDEN
            )
        scope, err = _requested_servers(request)
        if err is not None:
            return err
        params: dict = {}
        for p in ("since", "until", "cores"):
            v = request.query_params.get(p)
            if v is not None:
                params[p] = v
        results, errors = await _shared_fanout(request, scope, "/metrics/host", params)
        samples: list[dict] = []
        as_of: dict[str, str | None] = {}
        for sid, data in results.items():
            rows = data.get("samples", []) if isinstance(data, dict) else []
            for row in rows:
                samples.append({"server_id": sid, **row})
            as_of[sid] = rows[-1]["ts"] if rows else None
        return JSONResponse({"samples": samples, "errors": errors, "as_of": as_of})

    async def fleet_metrics_repositories(request: Request) -> Response:
        """Every repository's usage-over-time + latest + forecast across servers,
        fanned out live (one batched call per server). Tagged with `server_id`."""
        if not await authed_ok(request):
            return JSONResponse(
                {"detail": "authentication required"},
                status_code=HTTPStatus.UNAUTHORIZED,
            )
        if not _perm(request, Permission.METRICS_READ):
            return JSONResponse(
                {"detail": "insufficient permissions"}, status_code=HTTPStatus.FORBIDDEN
            )
        scope, err = _requested_servers(request)
        if err is not None:
            return err
        params: dict = {}
        for p in ("since", "until"):
            v = request.query_params.get(p)
            if v is not None:
                params[p] = v
        results, errors = await _shared_fanout(
            request, scope, "/metrics/repositories/series", params
        )
        repos: list[dict] = []
        as_of: dict[str, str | None] = {}
        for sid, data in results.items():
            rows = data.get("repositories", []) if isinstance(data, dict) else []
            for repo in rows:
                repos.append({"server_id": sid, **repo})
            times = [r["latest"]["ts"] for r in rows if r.get("latest")]
            as_of[sid] = max(times) if times else None
        return JSONResponse({"repos": repos, "errors": errors, "as_of": as_of})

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
            return JSONResponse(
                {"detail": "authentication required"},
                status_code=HTTPStatus.UNAUTHORIZED,
            )
        if not _perm(request, Permission.ALL_READ):
            return JSONResponse(
                {"detail": "insufficient permissions"}, status_code=HTTPStatus.FORBIDDEN
            )
        if broker is None:
            return JSONResponse(
                {"detail": "live fleet stream unavailable"},
                status_code=HTTPStatus.SERVICE_UNAVAILABLE,
            )
        scope, err = _requested_servers(request)
        if err is not None:
            return err
        return _stream_response(request, "jobs", "job", scope)

    async def fleet_audit_stream(request: Request) -> Response:
        """Live SSE of audit rows across servers (audit.read only)."""
        if not await authed_ok(request):
            return JSONResponse(
                {"detail": "authentication required"},
                status_code=HTTPStatus.UNAUTHORIZED,
            )
        if not _perm(request, Permission.AUDIT_READ):
            return JSONResponse(
                {"detail": "insufficient permissions"}, status_code=HTTPStatus.FORBIDDEN
            )
        if broker is None:
            return JSONResponse(
                {"detail": "live fleet stream unavailable"},
                status_code=HTTPStatus.SERVICE_UNAVAILABLE,
            )
        scope, err = _requested_servers(request)
        if err is not None:
            return err
        return _stream_response(request, "audit", "row", scope)

    async def _metrics_sse(
        request: Request, scope: list[str] | None
    ) -> AsyncIterator[bytes]:
        """Forward relayed metric events for `scope`; keepalive doubles as the
        disconnect check (same shape as `_sse`)."""
        q = relay.subscribe(scope)
        try:
            yield b": connected\n\n"
            while True:
                if await request.is_disconnected():
                    break
                try:
                    event = await asyncio.wait_for(q.get(), timeout=_SSE_KEEPALIVE)
                except asyncio.TimeoutError:
                    yield b": keepalive\n\n"
                    continue
                yield f"data: {json.dumps(event)}\n\n".encode()
        finally:
            relay.unsubscribe(q)

    async def fleet_metrics_stream(request: Request) -> Response:
        """Live SSE of host/repository samples across servers, relayed on demand
        from each backend's /metrics/stream (metrics.read only)."""
        if not await authed_ok(request):
            return JSONResponse(
                {"detail": "authentication required"},
                status_code=HTTPStatus.UNAUTHORIZED,
            )
        if not _perm(request, Permission.METRICS_READ):
            return JSONResponse(
                {"detail": "insufficient permissions"}, status_code=HTTPStatus.FORBIDDEN
            )
        if relay is None:
            return JSONResponse(
                {"detail": "live metrics stream unavailable"},
                status_code=HTTPStatus.SERVICE_UNAVAILABLE,
            )
        scope, err = _requested_servers(request)
        if err is not None:
            return err
        return StreamingResponse(
            _metrics_sse(request, scope),
            media_type="text/event-stream",
            headers=_SSE_HEADERS,
        )

    return [
        Route("/fleet/servers", fleet_servers, methods=["GET"]),
        Route("/fleet/jobs/stream", fleet_jobs_stream, methods=["GET"]),
        Route("/fleet/jobs", fleet_jobs, methods=["GET"]),
        Route("/fleet/vms", fleet_vms, methods=["GET"]),
        Route("/fleet/clusters", fleet_clusters, methods=["GET"]),
        Route("/fleet/repositories", fleet_repositories, methods=["GET"]),
        Route("/fleet/orphans", fleet_orphans, methods=["GET"]),
        Route("/fleet/mounts", fleet_mounts, methods=["GET"]),
        Route("/fleet/schedules", fleet_schedules, methods=["GET"]),
        Route("/fleet/audit/stream", fleet_audit_stream, methods=["GET"]),
        Route("/fleet/audit", fleet_audit, methods=["GET"]),
        Route("/fleet/metrics/backups", fleet_metrics_backups, methods=["GET"]),
        Route("/fleet/metrics/success", fleet_metrics_success, methods=["GET"]),
        Route("/fleet/metrics/host", fleet_metrics_host, methods=["GET"]),
        Route(
            "/fleet/metrics/repositories", fleet_metrics_repositories, methods=["GET"]
        ),
        Route("/fleet/metrics/stream", fleet_metrics_stream, methods=["GET"]),
    ]
