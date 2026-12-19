"""Gateway-local fleet endpoints: cross-server views served from `FleetCache`.

These read the local aggregation cache directly rather than proxying, so an "all
servers" list is one SQLite query — keyset-paginated and still renderable when a
backend is down (each payload carries per-server `as_of` freshness). The
`/fleet/*/stream` endpoints subscribe to the in-process `EventBroker` for the
same views live.

Permission model: the session's role is resolved against `rbac.BUILTIN_ROLES`,
fail-closed — a custom role is denied the aggregate views and falls back to the
per-server proxy, which the backend still authorizes. Audit needs `audit.read`.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from http import HTTPStatus
from typing import Any

import httpx2 as httpx
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route

from pydantic import ValidationError

from ..config import AuthMode, GatewayConfig
from ..util import iso_to_epoch
from ..auth.rbac import Permission, role_grants
from ..auth.security import ASSERTION_HEADER
from . import fleet_config
from .responses import (
    body_too_large,
    cross_origin_refused,
    error,
    read_body,
    unauthorized,
)

_MAX_LIMIT = 1000
_DEFAULT_LIMIT = 100
_SSE_KEEPALIVE = 15.0  # seconds between heartbeats when no event flows
_SSE_HEADERS = {"cache-control": "no-cache", "x-accel-buffering": "no"}
_MAX_VM_ROWS = 5000  # as far as `GET /fleet/vms/page` pages: a server's own limit
_FANOUT_CONCURRENCY = 12  # cap simultaneous upstream reads in a fan-out
_FANOUT_TTL = 10.0  # seconds a fan-out result is shared across viewers
_FANOUT_KEY_BUCKET = 10  # seconds; since/until quantized in the cache key
# Fleet config writes: bounded input (merge_patch recurses; one request
# amplifies into N validations + N fsync'd YAML rewrites) and a finite
# per-request timeout — the shared clients have no read timeout, and a hung
# backend must not hang a fleet write forever.
_MAX_CONFIG_BODY = 64 * 1024
_MAX_CONFIG_DEPTH = 8
_CONFIG_WRITE_TIMEOUT = httpx.Timeout(30.0)


def _depth(value: Any, level: int = 1) -> int:
    if isinstance(value, dict):
        return max([level, *(_depth(v, level + 1) for v in value.values())])
    if isinstance(value, list):
        return max([level, *(_depth(v, level + 1) for v in value)])
    return level


def _bucket_ts(value: str) -> object:
    """An ISO timestamp's _FANOUT_KEY_BUCKET-second bucket, for key equality.

    Charts quantize `since` per redraw tick, so exact values never repeat across
    polls or viewers; bucketing lets near-identical windows share one fan-out.
    Unparseable values key as themselves (fail safe: no sharing)."""
    epoch = iso_to_epoch(value)
    if epoch is None:
        return value
    return int(epoch) // _FANOUT_KEY_BUCKET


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
    stream_alive: Callable[[Request], bool],
    ingest,
    broker=None,
    clients: dict | None = None,
    mint_assertion: Callable[[str, str, str], str | None] | None = None,
    session_identity: Callable[[Request], tuple[str | None, str | None]] | None = None,
    relay=None,
    shared: SharedResults | None = None,
    same_origin: Callable[[Request], bool] | None = None,
    store=None,
) -> list[Route]:
    shared = shared or SharedResults()
    # One fleet config write in flight per gateway: interleaved writes would
    # produce a mixed state neither response describes.
    config_write_lock = asyncio.Lock()
    server_ids = [s.id for s in gateway.servers]
    servers_meta = [
        {"id": s.id, "label": s.label, "url": s.url} for s in gateway.servers
    ]
    known = set(server_ids)

    def _perm(request: Request, perm: Permission) -> bool:
        """Whether the session role grants `perm` per the built-in presets."""
        return role_grants(session_role(request), perm)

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

    async def _gate(
        request: Request, perm: Permission | None
    ) -> tuple[list[str] | None, Response | None]:
        """Shared entry gate for every fleet endpoint: session auth (401), role
        permission (403), then `?servers=` scope parse (400 on unknown ids).
        Returns (scope, error-response); scope=None means all servers."""
        if not await authed_ok(request):
            return None, unauthorized()
        if perm is not None and not _perm(request, perm):
            return None, JSONResponse(
                {"detail": "insufficient permissions"},
                status_code=HTTPStatus.FORBIDDEN,
            )
        return _requested_servers(request)

    def _as_of(scope: list[str] | None) -> dict[str, str | None]:
        ids = scope if scope is not None else server_ids
        return {sid: cache.reconciled_at(sid) for sid in ids}

    def _limit(request: Request) -> int:
        try:
            v = int(request.query_params.get("limit", _DEFAULT_LIMIT))
        except TypeError, ValueError:
            v = _DEFAULT_LIMIT
        return max(1, min(v, _MAX_LIMIT))

    async def _call_one(
        request: Request,
        sid: str,
        path: str,
        *,
        method: str = "GET",
        params: dict | None = None,
        json: dict | None = None,
        timeout: Any = None,
    ) -> tuple[int | None, Any]:
        """One upstream call to `/api/v1{path}` as the session user — never
        raises. Returns (status, payload): the decoded JSON body when a
        response arrived (None if undecodable), else status None with
        `{"error": str, "sent": bool}` — `sent` distinguishes a request that
        may have reached the backend (timeout after sending) from one that
        never left. The upstream request carries only the user assertion (and
        content headers httpx derives); zero browser headers are forwarded."""
        client = (clients or {}).get(sid)
        user, role = session_identity(request) if session_identity else (None, None)
        token = mint_assertion(sid, user, role) if (mint_assertion and user) else None
        if client is None or token is None:
            return None, {
                "error": "no signing key or client for server",
                "sent": False,
            }
        kwargs: dict[str, Any] = {
            "params": params,
            "headers": {ASSERTION_HEADER: token},
        }
        if json is not None:
            kwargs["json"] = json
        if timeout is not None:
            kwargs["timeout"] = timeout
        try:
            resp = await client.request(method, "/api/v1" + path, **kwargs)
        except Exception as exc:  # noqa: BLE001 — one bad backend must not fail all
            sent = not isinstance(
                exc, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)
            )
            return None, {"error": str(exc) or type(exc).__name__, "sent": sent}
        try:
            payload = resp.json()
        except Exception:  # noqa: BLE001 — undecodable body, keep the status
            payload = None
        return resp.status_code, payload

    async def _fanout(
        request: Request, scope: list[str] | None, path: str, params: dict
    ) -> tuple[dict[str, dict], dict[str, str]]:
        """GET `/api/v1{path}` from each scoped server concurrently, as the
        session user. Returns (results, errors) keyed by server_id — a mint
        failure or unreachable backend becomes that server's error, never a
        whole-request failure (fail soft per server)."""
        ids = scope if scope is not None else server_ids
        results: dict[str, dict] = {}
        errors: dict[str, str] = {}
        sem = asyncio.Semaphore(_FANOUT_CONCURRENCY)

        async def one(sid: str) -> None:
            async with sem:
                status, payload = await _call_one(request, sid, path, params=params)
            if status is None:
                errors[sid] = payload["error"]
            elif status >= 400:
                errors[sid] = f"HTTP {status}"
            else:
                results[sid] = payload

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
        _, err = await _gate(request, None)
        if err is not None:
            return err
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
        scope, err = await _gate(request, Permission.ALL_READ)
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
        scope, err = await _gate(request, Permission.ALL_READ)
        if err is not None:
            return err
        return JSONResponse(
            {"vms": cache.vm_states(servers=scope), "as_of": _as_of(scope)}
        )

    async def fleet_vm_page(request: Request) -> Response:
        """The protected VMs across servers by name, a page at a time: each
        server's `GET /vms` rows up to the page's end, merged. A live fan-out,
        shared as the others are. `errors` names the servers that gave none."""
        scope, err = await _gate(request, Permission.ALL_READ)
        if err is not None:
            return err
        q = request.query_params
        try:
            offset = max(0, int(q.get("offset", 0)))
            limit = max(1, min(int(q.get("limit", 100)), _MAX_LIMIT))
        except ValueError:
            return JSONResponse(
                {"detail": "offset and limit are numbers"},
                status_code=HTTPStatus.BAD_REQUEST,
            )
        end = offset + limit
        if end > _MAX_VM_ROWS:
            return JSONResponse(
                {"detail": f"only the first {_MAX_VM_ROWS} VMs are paged: search"},
                status_code=HTTPStatus.BAD_REQUEST,
            )
        params = {"q": q.get("q", "")[:200], "limit": end}
        results, errors = await _shared_fanout(request, scope, "/vms", params)
        rows = [
            {**vm, "server_id": sid}
            for sid, page in results.items()
            for vm in page.get("vms") or []
        ]
        rows.sort(
            key=lambda v: (
                (v.get("name") or v["uuid"]).casefold(),
                v["uuid"],
                v["server_id"],
            )
        )
        return JSONResponse(
            {
                "total": sum(page.get("total") or 0 for page in results.values()),
                "vms": rows[offset:end],
                "errors": errors,
            }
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

    def _live_fanout(
        path: str, key: str | None = None, params: dict | None = None
    ) -> Callable[[Request], Awaitable[Response]]:
        """Handler for a live shared fan-out of `GET /api/v1/{path}`, whose
        reply holds its rows under `key` (default: the path): not
        mirrored into the cache (a post-edit read must not be stale, and a
        mount is a live device on its own server); instead identical sweeps
        are shared briefly and the proxy invalidates on mutating requests."""
        key = key or path

        async def handler(request: Request) -> Response:
            scope, err = await _gate(request, Permission.ALL_READ)
            if err is not None:
                return err
            results, errors = await _shared_fanout(
                request, scope, f"/{path}", params or {}
            )
            return JSONResponse(
                {"servers": _per_server_fanout_payload(scope, results, errors, key)}
            )

        return handler

    fleet_clusters = _live_fanout("clusters")
    # The VMs are paged: /fleet/vms/page.
    fleet_inventory = _live_fanout("inventory", "clusters", {"vms": "false"})
    fleet_repositories = _live_fanout("repositories")
    fleet_orphans = _live_fanout("orphans")
    fleet_mounts = _live_fanout("mounts")

    async def fleet_schedules(request: Request) -> Response:
        """Recurring + one-off schedules across servers (cache-backed; the
        ingest loop re-pulls a server's snapshot on its job events, so a one-off
        firing lands here before the browser's event-driven refresh)."""
        scope, err = await _gate(request, Permission.ALL_READ)
        if err is not None:
            return err
        data = cache.schedules(servers=scope)
        return JSONResponse({**data, "as_of": _as_of(scope)})

    async def fleet_audit(request: Request) -> Response:
        """Audit rows across servers, newest-first (audit.read only)."""
        scope, err = await _gate(request, Permission.AUDIT_READ)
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
        scope, err = await _gate(request, Permission.METRICS_READ)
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
        scope, err = await _gate(request, Permission.METRICS_READ)
        if err is not None:
            return err
        try:
            bucket = int(request.query_params.get("bucket", 86400))
        except TypeError, ValueError:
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
        scope, err = await _gate(request, Permission.METRICS_READ)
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
        scope, err = await _gate(request, Permission.METRICS_READ)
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

    async def _sse_frames(
        request: Request,
        q: asyncio.Queue,
        unsubscribe: Callable[[asyncio.Queue], None],
        frame: Callable[[Any], str | None],
    ) -> AsyncIterator[bytes]:
        """Yield SSE frames from a subscriber queue; `frame` renders one event
        (None = skip). A `wait_for` timeout doubles as a keepalive, a disconnect
        check and a session check, so a client that goes away or whose session
        ends is dropped within one keepalive interval even when no events flow."""
        try:
            yield b": connected\n\n"
            while True:
                if await request.is_disconnected() or not stream_alive(request):
                    break
                try:
                    event = await asyncio.wait_for(q.get(), timeout=_SSE_KEEPALIVE)
                except asyncio.TimeoutError:
                    yield b": keepalive\n\n"
                    continue
                data = frame(event)
                if data is None:
                    continue
                yield f"data: {data}\n\n".encode()
        finally:
            unsubscribe(q)

    def _stream_response(
        request: Request, channel: str, key: str, scope: list[str] | None
    ) -> Response:
        """SSE response for one broker channel, filtered to `scope`."""

        def frame(event: Any) -> str | None:
            server_id, payload = event
            if scope is not None and server_id not in scope:
                return None
            return json.dumps({"server_id": server_id, key: payload})

        q = broker.subscribe(channel)
        return StreamingResponse(
            _sse_frames(request, q, lambda q: broker.unsubscribe(channel, q), frame),
            media_type="text/event-stream",
            headers=_SSE_HEADERS,
        )

    async def fleet_jobs_stream(request: Request) -> Response:
        """Live SSE of job lifecycle events across servers (aggregate push)."""
        scope, err = await _gate(request, Permission.ALL_READ)
        if err is not None:
            return err
        if broker is None:
            return JSONResponse(
                {"detail": "live fleet stream unavailable"},
                status_code=HTTPStatus.SERVICE_UNAVAILABLE,
            )
        return _stream_response(request, "jobs", "job", scope)

    async def fleet_audit_stream(request: Request) -> Response:
        """Live SSE of audit rows across servers (audit.read only)."""
        scope, err = await _gate(request, Permission.AUDIT_READ)
        if err is not None:
            return err
        if broker is None:
            return JSONResponse(
                {"detail": "live fleet stream unavailable"},
                status_code=HTTPStatus.SERVICE_UNAVAILABLE,
            )
        return _stream_response(request, "audit", "row", scope)

    # ---- fleet config: drift view + write fan-out (config.admin only) --------

    async def fleet_config_get(request: Request) -> Response:
        """Drift view: one row per allowlisted path across the scoped servers.

        Projects the redacted `GET /config` fan-out — never whole config
        blocks (which would ship `api.rbac.roles`, `runner.*_command` and
        `system.mount_dir` to the browser), and never the reveal endpoint.
        Secret leaves are reported set/not-set, not compared.
        """
        scope, err = await _gate(request, Permission.CONFIG_ADMIN)
        if err is not None:
            return err
        results, errors = await _shared_fanout(request, scope, "/config", {})
        return JSONResponse(
            {
                "paths": list(fleet_config.FLEET_CONFIG_PATHS),
                "rows": fleet_config.drift(results),
                "errors": errors,
            }
        )

    async def fleet_config_set(request: Request) -> Response:
        """Fleet-wide config write: validate everywhere, then apply everywhere.

        The request model is the authorization rail — after the admin gate,
        nothing outside `FleetConfigPatch` can reach a backend. See
        `fleet_config.apply_patch` for the two-phase semantics.
        """
        # Wiring must be complete (fail closed if create_app didn't pass these).
        if same_origin is None or store is None or session_identity is None:
            return error(
                "fleet config writes are not configured",
                HTTPStatus.SERVICE_UNAVAILABLE,
            )
        scope, err = await _gate(request, Permission.CONFIG_ADMIN)
        if err is not None:
            return err
        # Under mode=none a loopback request is authenticated by peer address
        # alone and gets dev_role=admin with no cookie — SameSite protects
        # nothing, and the write would be unattributable. Refuse.
        if gateway.auth.mode == AuthMode.NONE:
            return error(
                "fleet config writes are disabled under auth.mode=none",
                HTTPStatus.FORBIDDEN,
            )
        if not same_origin(request):
            return cross_origin_refused()
        content_type = request.headers.get("content-type", "")
        if content_type.split(";")[0].strip().lower() != "application/json":
            # a cross-site <form> can only send text/plain, multipart or
            # urlencoded — this check survives a stripped Origin header
            return error("application/json required", HTTPStatus.UNSUPPORTED_MEDIA_TYPE)
        user, _role = session_identity(request)
        if not user:
            return unauthorized()
        # An explicit, non-empty server list is required: `?servers=` absent
        # means "all servers" for reads — too dangerous as a write default.
        if scope is None:
            return error(
                "an explicit ?servers= list is required for a fleet write",
                HTTPStatus.BAD_REQUEST,
            )
        body_bytes = await read_body(request, _MAX_CONFIG_BODY)
        if body_bytes is None:
            return body_too_large()
        try:
            raw = json.loads(body_bytes)
        except ValueError:
            return error("invalid JSON", HTTPStatus.BAD_REQUEST)
        if not isinstance(raw, dict) or _depth(raw) > _MAX_CONFIG_DEPTH:
            return error("expected a (bounded) JSON object", HTTPStatus.BAD_REQUEST)
        # merge-patch null installs the *default* (for backup.retention: a
        # 2-month deletion policy) — never fan that out; see fleet_config.
        nulls = fleet_config.null_paths(raw)
        if nulls:
            return error(
                f"null is not allowed in a fleet patch: {', '.join(sorted(nulls))}",
                HTTPStatus.BAD_REQUEST,
            )
        try:
            patch = fleet_config.FleetConfigPatch.model_validate(raw)
        except ValidationError as exc:
            return JSONResponse(
                {
                    "detail": exc.errors(
                        include_input=False, include_url=False, include_context=False
                    )
                },
                status_code=HTTPStatus.UNPROCESSABLE_ENTITY,
            )
        body = patch.model_dump(mode="json", exclude_unset=True)
        if not body:
            return error("empty patch", HTTPStatus.BAD_REQUEST)
        masked = fleet_config.masked_secret_paths(patch)
        if masked:
            return error(
                "refusing the redaction placeholder for secret field(s): "
                f"{', '.join(masked)}; send the real secret",
                HTTPStatus.BAD_REQUEST,
            )

        async def send(sid: str, method: str, path: str, payload: dict | None):
            return await _call_one(
                request,
                sid,
                path,
                method=method,
                json=payload,
                timeout=_CONFIG_WRITE_TIMEOUT,
            )

        if config_write_lock.locked():
            return error("another fleet config write is in flight", HTTPStatus.CONFLICT)
        async with config_write_lock:
            result = await fleet_config.apply_patch(patch, scope, send)
        # Writes bypass SharedResults; drop shared reads so the next drift
        # view (or any fleet read) reflects the new state.
        shared.invalidate()
        # The gateway audit row is the only place a per-server outcome (e.g.
        # "server c was unreachable") is durably recorded. Paths, never values.
        touched = ", ".join(
            f"{section}.{leaf}" for section, leaves in body.items() for leaf in leaves
        )
        outcomes = ", ".join(
            f"{sid}={entry['outcome']}" for sid, entry in result["servers"].items()
        )
        store.record_auth(
            "fleet.config.write",
            actor=user,
            role=session_role(request),
            mechanism="gateway",
            detail=f"{touched} → {outcomes}",
        )
        status = {
            "applied": HTTPStatus.OK,
            "partial": HTTPStatus.MULTI_STATUS,
            "aborted": HTTPStatus.CONFLICT,
        }[result["outcome"]]
        return JSONResponse(result, status_code=status)

    async def fleet_metrics_stream(request: Request) -> Response:
        """Live SSE of host/repository samples across servers, relayed on demand
        from each backend's /metrics/stream (metrics.read only)."""
        scope, err = await _gate(request, Permission.METRICS_READ)
        if err is not None:
            return err
        if relay is None:
            return JSONResponse(
                {"detail": "live metrics stream unavailable"},
                status_code=HTTPStatus.SERVICE_UNAVAILABLE,
            )
        return StreamingResponse(
            _sse_frames(request, relay.subscribe(scope), relay.unsubscribe, json.dumps),
            media_type="text/event-stream",
            headers=_SSE_HEADERS,
        )

    return [
        Route("/fleet/servers", fleet_servers, methods=["GET"]),
        Route("/fleet/jobs/stream", fleet_jobs_stream, methods=["GET"]),
        Route("/fleet/jobs", fleet_jobs, methods=["GET"]),
        Route("/fleet/vms/page", fleet_vm_page, methods=["GET"]),
        Route("/fleet/vms", fleet_vms, methods=["GET"]),
        Route("/fleet/clusters", fleet_clusters, methods=["GET"]),
        Route("/fleet/inventory", fleet_inventory, methods=["GET"]),
        Route("/fleet/repositories", fleet_repositories, methods=["GET"]),
        Route("/fleet/orphans", fleet_orphans, methods=["GET"]),
        Route("/fleet/mounts", fleet_mounts, methods=["GET"]),
        Route("/fleet/schedules", fleet_schedules, methods=["GET"]),
        Route("/fleet/config", fleet_config_get, methods=["GET"]),
        Route("/fleet/config", fleet_config_set, methods=["POST"]),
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
