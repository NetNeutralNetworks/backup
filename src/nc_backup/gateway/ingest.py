"""Background ingest that populates the gateway fleet cache.

Per backup server, up to three cooperating async tasks fill `FleetCache`:

- a **reconcile loop** — periodic pull of the incremental streams (jobs via the
  keyset `/jobs` cursor, `backup_summary` via `/metrics/backups?since=`, and
  `audit` via `/audit?since=`) and the `/schedules` snapshot, plus a slower bulk
  snapshot of `vm_state`/`chain_stats` (`/metrics/vms` + `/metrics/chains`);
- a **job event loop** — subscribes to `/jobs/stream` and upserts each job the
  moment it changes, so live status lands without waiting for a poll;
- an **audit event loop** — subscribes to `/audit/stream` for the same immediacy
  on the audit log.

Jobs, metrics and audit are all mirrored unconditionally; the ingest role must
hold `audit.read` (the default `cache` role does).

Requests carry the same signed user assertion the proxy mints, as a
least-privilege identity (the read-only `cache` role by default — `all.read` +
`metrics.read` + `audit.read`, nothing that mutates). A server we hold no signing
key for, or that is unreachable, is skipped for this cycle and retried next — its
cached data simply ages (the UI shows the freshness), nothing crashes.

Cache writes run in a worker thread (`asyncio.to_thread`) so a large backfill
never blocks the event loop; `FleetCache`'s own lock keeps that safe.
"""

from __future__ import annotations

import asyncio
import datetime
import json
import logging
from collections.abc import Callable

import httpx2 as httpx

from ..security import ASSERTION_HEADER
from .cache import FleetCache

logger = logging.getLogger(__name__)

_API = "/api/v1"
_PAGE = 500  # max page size of the backend's /jobs and /audit
_RECENT_CAP = 2000  # incremental job pull ceiling per cycle (transitions + new)
_EVENT_BACKOFF = 5.0  # seconds between SSE reconnect attempts
_SCHED_MIN_REFRESH = 1.0  # coalesce event-driven schedules re-pulls per server


def _norm_job(row: dict) -> dict:
    """Shape a job (history row or SSE summary) for the cache.

    The SSE summary carries `commands` as a list; the cache column is TEXT, so
    serialize it. History rows already store it as a JSON string — leave those.
    """
    cmds = row.get("commands")
    if isinstance(cmds, (list, dict)):
        row = {**row, "commands": json.dumps(cmds)}
    return row


def _sse_data(line: str) -> dict | None:
    """Decode an SSE `data:` line's JSON payload; None for any other line."""
    if not line.startswith("data:"):
        return None
    try:
        return json.loads(line.removeprefix("data:").strip())
    except json.JSONDecodeError:
        return None


def _now() -> str:
    return datetime.datetime.now(datetime.UTC).isoformat()


class FleetIngest:
    """Owns the per-server ingest tasks; start on lifespan up, aclose on down."""

    def __init__(
        self,
        *,
        cache: FleetCache,
        clients: dict[str, httpx.AsyncClient],
        mint_assertion: Callable[[str, str, str], str | None],
        servers: list[str],
        settings,
        broker=None,
    ) -> None:
        self._cache = cache
        self._clients = clients
        self._mint = mint_assertion
        self._servers = servers
        # Live fan-out to browser SSE (/fleet/*/stream); None disables it.
        self._broker = broker
        self._role = settings.ingest_role
        self._user = settings.ingest_user
        self._interval = settings.poll_interval_seconds
        self._snapshot_interval = settings.snapshot_interval_seconds
        self._backfill_limit = settings.backfill_limit
        self._retention_days = settings.retention_days
        self._tasks: list[asyncio.Task] = []
        # Last event-driven schedules re-pull per server (loop-clock seconds).
        self._schedules_refreshed: dict[str, float] = {}
        # Per-server liveness for the gateway's /fleet/servers freshness badge.
        # `reconcile_ok`/`reconcile_error` describe the last poll cycle; the
        # `*_stream` flags whether each SSE is currently connected.
        self._status: dict[str, dict] = {
            sid: {
                "reconcile_ok": None,
                "reconcile_error": None,
                "jobs_stream": False,
                "audit_stream": False,
            }
            for sid in servers
        }

    # -- lifecycle ----------------------------------------------------------

    async def start(self) -> None:
        for sid in self._servers:
            self._tasks.append(asyncio.create_task(self._reconcile_loop(sid)))
            self._tasks.append(asyncio.create_task(self._events_loop(sid)))
            self._tasks.append(asyncio.create_task(self._audit_events_loop(sid)))

    async def aclose(self) -> None:
        for t in self._tasks:
            t.cancel()
        for t in self._tasks:
            try:
                await t
            except (asyncio.CancelledError, Exception):  # noqa: BLE001 — teardown
                pass
        self._tasks.clear()

    def status(self) -> dict[str, dict]:
        """Per-server ingest liveness snapshot (copy) for /fleet/servers."""
        return {sid: dict(st) for sid, st in self._status.items()}

    # -- request helper -----------------------------------------------------

    async def _get(self, server_id: str, path: str, params: dict | None = None):
        """GET a backend JSON endpoint as the ingest identity (raises on error)."""
        token = self._mint(server_id, self._user, self._role)
        if token is None:
            raise RuntimeError("no signing key")  # fail closed; caller skips
        client = self._clients[server_id]
        resp = await client.get(
            _API + path, params=params, headers={ASSERTION_HEADER: token}
        )
        resp.raise_for_status()
        return resp.json()

    # -- reconcile streams --------------------------------------------------

    async def _reconcile_jobs(self, server_id: str, *, backfill: bool) -> None:
        watermark = await asyncio.to_thread(self._cache.get_cursor, server_id, "jobs")
        cap = self._backfill_limit if (backfill or watermark is None) else _RECENT_CAP
        newest = watermark
        cursor: str | None = None
        seen = 0
        while seen < cap:
            params: dict = {"limit": _PAGE}
            if cursor:
                params["cursor"] = cursor
            data = await self._get(server_id, "/jobs", params)
            rows = data.get("jobs", [])
            if not rows:
                break
            await asyncio.to_thread(
                self._cache.upsert_jobs, server_id, [_norm_job(r) for r in rows]
            )
            if newest is None or rows[0]["created_at"] > newest:
                newest = rows[0]["created_at"]  # rows are newest-first
            seen += len(rows)
            cursor = data.get("next_cursor")
            if cursor is None:  # short page — no more history
                break
            # Reached already-known history — stop paging into the past.
            if watermark and rows[-1]["created_at"] <= watermark:
                break
        await asyncio.to_thread(self._cache.mark_reconciled, server_id, "jobs", newest)

    async def _reconcile_backups(self, server_id: str) -> None:
        watermark = await asyncio.to_thread(
            self._cache.get_cursor, server_id, "backup_summary"
        )
        params: dict = {"limit": _PAGE}
        if watermark:
            params["since"] = watermark
        data = await self._get(server_id, "/metrics/backups", params)
        samples = data.get("samples", [])
        if samples:
            await asyncio.to_thread(
                self._cache.upsert_backup_summaries, server_id, samples
            )
        newest = max((s["ts"] for s in samples if s.get("ts")), default=watermark)
        await asyncio.to_thread(
            self._cache.mark_reconciled, server_id, "backup_summary", newest
        )

    async def _reconcile_audit(self, server_id: str) -> None:
        """Mirror audit rows newer than the watermark, up to the backfill cap.

        The backend's /audit has no keyset cursor (only since/until + a 500-row
        page), so page backwards with `until` = the previous page's oldest ts.
        `until` is inclusive, so the boundary row is re-fetched and deduped by
        the (server_id, remote_id) upsert key.
        """
        watermark = await asyncio.to_thread(self._cache.get_cursor, server_id, "audit")
        newest = watermark
        until: str | None = None
        seen = 0
        while seen < self._backfill_limit:
            params: dict = {"limit": _PAGE}
            if watermark:
                params["since"] = watermark
            if until:
                params["until"] = until
            rows = (await self._get(server_id, "/audit", params)).get("audit", [])
            if not rows:
                break
            await asyncio.to_thread(self._cache.upsert_audit, server_id, rows)
            if newest is None or rows[0]["ts"] > newest:
                newest = rows[0]["ts"]  # pages are newest-first
            seen += len(rows)
            if len(rows) < _PAGE:
                break  # short page — no more history in range
            oldest = rows[-1]["ts"]
            if until is not None and oldest >= until:
                break  # a full page of identical timestamps — can't advance
            until = oldest
        await asyncio.to_thread(self._cache.mark_reconciled, server_id, "audit", newest)

    async def _reconcile_schedules(self, server_id: str) -> None:
        """Snapshot pull of the schedules read-model (replaced whole per server)."""
        data = await self._get(server_id, "/schedules")
        await asyncio.to_thread(
            self._cache.replace_schedules,
            server_id,
            data.get("recurring", []),
            data.get("oneoff", []),
        )
        now = datetime.datetime.now(datetime.UTC).isoformat()
        await asyncio.to_thread(
            self._cache.mark_reconciled, server_id, "schedules", now
        )

    async def _reconcile_snapshots(self, server_id: str) -> bool:
        """Bulk current-state pull: vm_state + chain_stats (no incremental key).

        Two requests per server regardless of VM count — the backend serves
        both from its read model in one query each. Returns False when the
        backend reported no VM state (typically its discovery is still running
        right after start) so the caller retries next cycle instead of leaving
        the fleet views empty for a whole snapshot interval."""
        vms = (await self._get(server_id, "/metrics/vms")).get("vms", [])
        states = [vm["state"] for vm in vms if vm.get("state")]
        if states:
            await asyncio.to_thread(self._cache.upsert_vm_states, server_id, states)
        data = await self._get(server_id, "/metrics/chains")
        if data.get("truncated"):
            logger.warning(
                "ingest %s: /metrics/chains hit the backend row cap; "
                "mirrored chain stats are incomplete (oldest chains dropped)",
                server_id,
            )
        chains = data.get("chains", [])
        if chains:
            await asyncio.to_thread(self._cache.upsert_chain_stats, server_id, chains)
        now = datetime.datetime.now(datetime.UTC).isoformat()
        for stream in ("vm_state", "chain_stats"):
            await asyncio.to_thread(self._cache.mark_reconciled, server_id, stream, now)
        return bool(states)

    async def _prune(self, server_id: str) -> None:
        if not self._retention_days:
            return
        cutoff = (
            datetime.datetime.now(datetime.UTC)
            - datetime.timedelta(days=self._retention_days)
        ).isoformat()
        await asyncio.to_thread(self._cache.prune_before, cutoff)

    # -- loops --------------------------------------------------------------

    async def _reconcile_loop(self, server_id: str) -> None:
        first = True
        last_snapshot = 0.0
        while True:
            started = asyncio.get_running_loop().time()
            try:
                await self._reconcile_jobs(server_id, backfill=first)
                await self._reconcile_backups(server_id)
                await self._reconcile_audit(server_id)
                await self._reconcile_schedules(server_id)
                if first or (started - last_snapshot) >= self._snapshot_interval:
                    # An empty snapshot keeps last_snapshot unset → retried
                    # every poll until the backend has VM state to mirror.
                    if await self._reconcile_snapshots(server_id):
                        last_snapshot = started
                await self._prune(server_id)
                first = False
                st = self._status[server_id]
                st["reconcile_ok"] = _now()
                st["reconcile_error"] = None
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 — one bad cycle must not kill the loop
                logger.warning("ingest: reconcile failed for %s: %s", server_id, exc)
                self._status[server_id]["reconcile_error"] = str(exc)
            await asyncio.sleep(self._interval)

    async def _events_loop(self, server_id: str) -> None:
        """Follow the job lifecycle SSE, upserting each job as it changes."""
        await self._stream_sse(
            server_id, "/jobs/stream", self._consume_event, "jobs_stream"
        )

    async def _audit_events_loop(self, server_id: str) -> None:
        """Follow the audit SSE, upserting each new audit row as it lands."""
        await self._stream_sse(
            server_id, "/audit/stream", self._consume_audit_event, "audit_stream"
        )

    async def _stream_sse(self, server_id: str, path: str, consume, flag: str) -> None:
        """Connect a backend SSE endpoint and hand each line to `consume`; reconnect on drop.

        `flag` is the `_status` key toggled true while connected, false on drop —
        so /fleet/servers reflects whether live push is currently flowing.
        """
        client = self._clients[server_id]
        while True:
            try:
                token = self._mint(server_id, self._user, self._role)
                if token is None:
                    await asyncio.sleep(self._interval)
                    continue
                async with client.stream(
                    "GET",
                    _API + path,
                    headers={ASSERTION_HEADER: token, "accept": "text/event-stream"},
                    timeout=httpx.Timeout(30.0, read=None),
                ) as resp:
                    resp.raise_for_status()
                    self._status[server_id][flag] = True
                    async for line in resp.aiter_lines():
                        await consume(server_id, line)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 — reconnect on any drop
                logger.debug(
                    "ingest: %s stream for %s dropped: %s", path, server_id, exc
                )
            finally:
                self._status[server_id][flag] = False
            await asyncio.sleep(_EVENT_BACKOFF)

    async def _consume_event(self, server_id: str, line: str) -> None:
        """Parse one job-SSE `data:` line and upsert its job (ignore anything else).

        A backup job event may be a schedule firing (one-off status flip,
        recurring next_run advance), so the server's schedules are re-pulled
        BEFORE the broker publish — a browser refresh triggered by this same
        event then reads fresh cache rows. Coalesced per server; a failure only
        costs freshness (the reconcile poll backfills)."""
        payload = _sse_data(line)
        job = payload.get("job") if payload else None
        if job and job.get("id"):
            await asyncio.to_thread(
                self._cache.upsert_jobs, server_id, [_norm_job(job)]
            )
            if job.get("kind") == "backup":
                await self._refresh_schedules_soon(server_id)
            if self._broker is not None:
                self._broker.publish("jobs", server_id, job)

    async def _refresh_schedules_soon(self, server_id: str) -> None:
        """Event-driven schedules re-pull, rate-limited per server."""
        now = asyncio.get_running_loop().time()
        if now - self._schedules_refreshed.get(server_id, 0.0) < _SCHED_MIN_REFRESH:
            return
        self._schedules_refreshed[server_id] = now
        try:
            await self._reconcile_schedules(server_id)
        except Exception as exc:  # noqa: BLE001 — freshness only
            logger.debug("ingest: schedules refresh for %s failed: %s", server_id, exc)

    async def _consume_audit_event(self, server_id: str, line: str) -> None:
        """Parse one audit-SSE `data:` line and upsert its row (idempotent)."""
        payload = _sse_data(line)
        row = payload.get("row") if payload else None
        if row and row.get("id") is not None:
            await asyncio.to_thread(self._cache.upsert_audit, server_id, [row])
            if self._broker is not None:
                self._broker.publish("audit", server_id, row)
