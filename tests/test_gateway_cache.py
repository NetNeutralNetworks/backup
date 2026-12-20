"""Tests for the gateway fleet cache: the SQLite store and the ingest service.

The ingest tests drive a fake backend via `httpx.MockTransport` (no live server),
exercising job keyset pagination, `since`-watermarked summary/audit pulls, the
bulk vm-state/chain snapshot pull, audit gating, and the SSE upsert path.
"""

from __future__ import annotations

import asyncio
import json
import types

import httpx2 as httpx

from nc_backup.gateway.cache import FleetCache
from nc_backup.gateway.ingest import FleetIngest
from nc_backup.store import db_live_bytes
from nc_backup.auth.security import ASSERTION_HEADER


def _settings(**over):
    # Mirrors FleetCacheConfig defaults (read-only `cache` identity).
    base = dict(
        ingest_role="cache",
        ingest_user="nc-backup-gateway (cache)",
        poll_interval_seconds=60,
        snapshot_interval_seconds=300,
        backfill_limit=5000,
        retention_days=None,
        max_bytes=512 * 1024**2,
    )
    base.update(over)
    return types.SimpleNamespace(**base)


# ---- fake backend --------------------------------------------------------


def _backend(jobs, summaries, vm_states, chains, audit, schedules=None, seen=None):
    """A MockTransport handler emulating the backend read endpoints; `seen`
    collects each request."""

    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        path = request.url.path
        q = request.url.params
        # assertion is always attached
        assert request.headers.get(ASSERTION_HEADER) == "tok"

        if path == "/api/v1/jobs":
            rows = jobs
            cursor = q.get("cursor")
            if cursor:  # keyset: rows strictly older than the cursor
                c_created, c_id = cursor.split("|", 1)
                rows = [
                    r for r in rows if (r["created_at"], r["id"]) < (c_created, c_id)
                ]
            limit = int(q.get("limit", "500"))
            page = rows[:limit]
            nxt = None
            if len(page) == limit and page:
                nxt = f"{page[-1]['created_at']}|{page[-1]['id']}"
            return httpx.Response(200, json={"jobs": page, "next_cursor": nxt})
        if path == "/api/v1/metrics/backups":
            rows = summaries
            since = q.get("since")
            if since:
                rows = [r for r in rows if r["ts"] > since]
            return httpx.Response(200, json={"samples": rows})
        if path == "/api/v1/metrics/vms":
            return httpx.Response(
                200,
                json={
                    "vms": [
                        {"uuid": u, "state": s, "chains": [], "success": None}
                        for u, s in vm_states.items()
                    ]
                },
            )
        if path == "/api/v1/metrics/chains":
            return httpx.Response(
                200, json={"chains": [c for rows in chains.values() for c in rows]}
            )
        if path == "/api/v1/audit":
            # Mirrors the real endpoint: newest-first, inclusive since, a page
            # of `limit` rows and the cursor of a full one.
            rows = sorted(audit, key=lambda r: r["id"], reverse=True)
            since, cursor, limit = q.get("since"), q.get("cursor"), int(q["limit"])
            if since:
                rows = [r for r in rows if r["ts"] >= since]
            if cursor:
                rows = [r for r in rows if r["id"] < int(cursor)]
            page = rows[:limit]
            nxt = str(page[-1]["id"]) if len(page) == limit else None
            return httpx.Response(200, json={"audit": page, "next_cursor": nxt})
        if path == "/api/v1/schedules":
            return httpx.Response(
                200, json=schedules or {"recurring": [], "oneoff": []}
            )
        return httpx.Response(404, json={"detail": "not found"})

    return httpx.AsyncClient(
        base_url="https://backend", transport=httpx.MockTransport(handler)
    )


_DB_SEQ = 0


def _ingest(tmp_path, client, **over):
    global _DB_SEQ
    _DB_SEQ += 1
    cache = FleetCache(tmp_path / f"fleet-cache-{_DB_SEQ}.db")
    ing = FleetIngest(
        cache=cache,
        clients={"s1": client},
        mint_assertion=lambda sid, user, role: "tok",
        servers=["s1"],
        settings=_settings(**over),
    )
    return cache, ing


# ---- config defaults -----------------------------------------------------


def test_default_ingest_uses_the_read_only_cache_role():
    from nc_backup.config import GatewayConfig

    # test_builtin_role_presets pins the cache role's exact read permissions.
    assert GatewayConfig().cache.ingest_role == "cache"


# ---- cache store ---------------------------------------------------------


def test_cache_upsert_and_scope(tmp_path):
    c = FleetCache(tmp_path / "c.db")
    c.upsert_jobs(
        "a", [{"id": "j1", "created_at": "2026-07-01T00:00:00", "status": "running"}]
    )
    c.upsert_jobs(
        "b", [{"id": "j1", "created_at": "2026-07-02T00:00:00", "status": "succeeded"}]
    )
    # same job id on different servers coexist (composite PK)
    assert len(c.list_jobs()) == 2
    assert [j["server_id"] for j in c.list_jobs(servers=["b"])] == ["b"]
    # in-place status update, not a duplicate
    c.upsert_jobs(
        "a", [{"id": "j1", "created_at": "2026-07-01T00:00:00", "status": "failed"}]
    )
    a = c.list_jobs(servers=["a"])
    assert len(a) == 1 and a[0]["status"] == "failed"
    c.close()


def test_cache_upgrades_an_existing_db_in_place(tmp_path):
    """An older cache file is migrated, not recreated: mirrored rows survive and
    the new column is added. Simulated by rolling a current DB back a version."""
    import sqlite3

    from nc_backup.gateway import cache as cache_mod

    path = tmp_path / "c.db"
    c = FleetCache(path)
    c.upsert_jobs("a", [{"id": "j1", "created_at": "2026-07-01", "status": "failed"}])
    c.close()

    conn = sqlite3.connect(path)  # rewind a version: drop its column
    conn.executescript(
        "BEGIN;\nALTER TABLE jobs DROP COLUMN engine;\n"
        f"PRAGMA user_version = {cache_mod._VERSION - 1};\nCOMMIT;"
    )
    conn.close()

    c = FleetCache(path)
    row = c.list_jobs()[0]
    assert row["status"] == "failed"  # mirrored data kept
    assert row["engine"] is None  # new column, not yet written
    c.upsert_jobs("a", [{"id": "j1", "created_at": "2026-07-01", "engine": "rbd"}])
    assert c.list_jobs()[0]["engine"] == "rbd"
    c.close()


def test_cache_trim_enforces_size_cap_dropping_oldest(tmp_path):
    c = FleetCache(tmp_path / "c.db")
    payload = "x" * 2048  # fat commands blob, so a few hundred jobs fill pages
    c.upsert_jobs(
        "a",
        [
            {
                "id": f"j{n:04d}",
                "created_at": f"2026-07-01T{n:04d}",
                "status": "succeeded",
                "commands": payload,
            }
            for n in range(600)
        ],
    )
    c.upsert_vm_states("a", [{"uuid": "u1", "name": "vm1", "state": "running"}])

    before = db_live_bytes(c._conn)
    cap = before // 2
    assert c.trim(cap) > 0
    assert db_live_bytes(c._conn) <= cap

    ids = sorted(j["id"] for j in c.list_jobs(limit=1000))
    assert ids and ids[-1] == "j0599"  # newest survive
    assert "j0000" not in ids  # oldest dropped
    # Current state is not history — untouched by the cap.
    assert [v["uuid"] for v in c.vm_states()] == ["u1"]
    assert c.trim(0) == 0  # 0 = unlimited
    c.close()


# ---- ingest: reconcile ---------------------------------------------------


def test_reconcile_jobs_paginates_and_watermarks(tmp_path):
    # 1200 jobs, newest first; PAGE=500 so this needs 3 pages via keyset cursor.
    jobs = [
        {
            "id": f"j{n:04d}",
            "uuid": "u",
            "kind": "backup",
            "level": "inc",
            "status": "succeeded",
            "created_at": f"2026-07-01T{n:04d}",
        }
        for n in range(1200, 0, -1)
    ]
    client = _backend(jobs, [], {}, {}, [])
    cache, ing = _ingest(tmp_path, client)

    def job_count():
        with cache._lock:
            return cache._conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]

    asyncio.run(ing._reconcile_jobs("s1", backfill=True))
    assert job_count() == 1200  # 3 keyset pages (500+500+200)
    # watermark == newest created_at ingested
    assert cache.get_cursor("s1", "jobs") == "2026-07-01T1200"

    # incremental cycle after a new, newer job appears: stops at the watermark
    jobs.insert(
        0,
        {
            "id": "j9999",
            "uuid": "u",
            "kind": "backup",
            "level": "inc",
            "status": "running",
            "created_at": "2026-07-02T0001",
        },
    )
    asyncio.run(ing._reconcile_jobs("s1", backfill=False))
    assert job_count() == 1201
    assert cache.list_jobs(limit=1)[0]["id"] == "j9999"  # newest-first ordering
    cache.close()


def test_reconcile_backups_uses_since(tmp_path):
    summaries = [
        {"job_id": "j1", "uuid": "u", "ts": "2026-07-01T00:00:00", "stored_bytes": 10},
        {"job_id": "j2", "uuid": "u", "ts": "2026-07-02T00:00:00", "stored_bytes": 20},
    ]
    seen = []
    cache, ing = _ingest(tmp_path, _backend([], summaries, {}, {}, [], seen=seen))

    def count():
        with cache._lock:
            return cache._conn.execute(
                "SELECT COUNT(*) FROM backup_summary"
            ).fetchone()[0]

    asyncio.run(ing._reconcile_backups("s1"))
    assert "since" not in seen[-1].url.params
    assert count() == 2
    assert cache.get_cursor("s1", "backup_summary") == "2026-07-02T00:00:00"

    # The next pull asks only for rows past the watermark: nothing new, nothing moved.
    asyncio.run(ing._reconcile_backups("s1"))
    assert seen[-1].url.params["since"] == "2026-07-02T00:00:00"
    assert count() == 2
    assert cache.get_cursor("s1", "backup_summary") == "2026-07-02T00:00:00"
    cache.close()


def test_reconcile_snapshots_bulk_pull(tmp_path):
    vm_states = {
        "u1": {"uuid": "u1", "name": "web", "state": "running"},
        "u2": {"uuid": "u2", "name": "db", "state": "running"},
    }
    chains = {
        "u1": [
            {
                "repository": "primary",
                "uuid": "u1",
                "rotation": "2026-07",
                "chain": "t0",
                "size_bytes": 100,
                "points": 3,
                # The origin sends these as JSON arrays; SQLite can't bind a list,
                # so the cache must serialize them (regression: "type 'list' is
                # not supported" during reconcile).
                "restore_points": ["2026-07-01T00:00:00", "2026-07-02T00:00:00"],
                "disks": ["vda", "vdb"],
            }
        ],
        "u2": [],
    }
    client = _backend([], [], vm_states, chains, [])
    cache, ing = _ingest(tmp_path, client)
    asyncio.run(ing._reconcile_snapshots("s1"))
    assert {v["uuid"] for v in cache.vm_states()} == {"u1", "u2"}
    with cache._lock:
        rows = cache._conn.execute(
            "SELECT restore_points, disks FROM chain_stats"
        ).fetchall()
    assert len(rows) == 1  # only u1 had a chain
    # Stored as JSON text, round-trippable.
    assert json.loads(rows[0]["restore_points"]) == [
        "2026-07-01T00:00:00",
        "2026-07-02T00:00:00",
    ]
    assert json.loads(rows[0]["disks"]) == ["vda", "vdb"]
    assert cache.get_cursor("s1", "vm_state") is not None
    cache.close()


def test_reconcile_schedules_replaces_whole(tmp_path):
    schedules = {
        "recurring": [
            {
                "uuid": "u1",
                "cluster": "c1",
                "name": "web",
                "schedule": "0 1 * * *",
                "type": "inc",
                "next_run": "2026-08-01T01:00:00+00:00",
            }
        ],
        "oneoff": [
            {
                "id": "o1",
                "uuid": "u1",
                "cluster": "c1",
                "name": "web",
                "level": None,
                "run_at": "2026-08-02T00:00:00+00:00",
                "status": "pending",
                "requested_by": "admin",
                "created_at": "2026-07-31T00:00:00+00:00",
                "job_id": None,
            }
        ],
    }
    client = _backend([], [], {}, {}, [], schedules=schedules)
    cache, ing = _ingest(tmp_path, client)
    asyncio.run(ing._reconcile_schedules("s1"))
    d = cache.schedules()
    assert [(r["server_id"], r["uuid"]) for r in d["recurring"]] == [("s1", "u1")]
    assert d["oneoff"][0]["status"] == "pending"
    assert "schedules" in cache.stream_reconciled("s1")

    # Origin dropped the recurring schedule and the one-off fired: the next
    # snapshot replaces the server's rows whole — no stale leftovers.
    schedules["recurring"].clear()
    schedules["oneoff"][0] = {
        **schedules["oneoff"][0],
        "status": "started",
        "job_id": "j1",
    }
    asyncio.run(ing._reconcile_schedules("s1"))
    d = cache.schedules()
    assert d["recurring"] == []
    assert d["oneoff"][0]["status"] == "started"
    assert d["oneoff"][0]["job_id"] == "j1"
    cache.close()


def test_job_event_refreshes_schedules(tmp_path):
    # A backup job SSE event triggers an immediate schedules re-pull for that
    # server (a one-off firing must be visible before the browser's refresh).
    schedules = {
        "recurring": [],
        "oneoff": [
            {
                "id": "o1",
                "uuid": "u1",
                "run_at": "2026-07-31T00:00:00+00:00",
                "status": "started",
                "job_id": "j1",
            }
        ],
    }
    client = _backend([], [], {}, {}, [], schedules=schedules)
    cache, ing = _ingest(tmp_path, client)
    line = json.dumps({"job": {"id": "j1", "kind": "backup", "status": "running"}})
    asyncio.run(ing._consume_event("s1", f"data: {line}"))
    assert cache.schedules()["oneoff"][0]["status"] == "started"
    cache.close()


def _audit_rows(n, start=1):
    """`n` audit rows with strictly increasing timestamps (newest = highest)."""
    return [
        {
            "id": i,
            "ts": f"2026-07-01T{i // 3600:02d}:{i // 60 % 60:02d}:{i % 60:02d}",
            "actor": "alice",
            "action": "config.write",
        }
        for i in range(start, start + n)
    ]


def _audit_count(cache):
    """Total mirrored audit rows (recent_audit caps its page at 1000)."""
    return cache._conn.execute("SELECT count(*) FROM audit").fetchone()[0]


def test_audit_backfills_past_one_page(tmp_path):
    # The backend caps a page at 500, so a first sync follows `next_cursor`:
    # otherwise only the newest page is ever mirrored and older history can
    # never reach the cross-server view.
    audit = _audit_rows(1200)
    cache, ing = _ingest(tmp_path, _backend([], [], {}, {}, audit))
    asyncio.run(ing._reconcile_audit("s1"))
    assert _audit_count(cache) == 1200
    cache.close()


def test_audit_burst_between_polls_is_not_skipped(tmp_path):
    # More than one page of new rows since the watermark: the newest page must
    # not advance the watermark past the rows below it (they'd never re-appear).
    audit = _audit_rows(10)
    cache, ing = _ingest(tmp_path, _backend([], [], {}, {}, audit))
    asyncio.run(ing._reconcile_audit("s1"))
    assert _audit_count(cache) == 10

    audit.extend(_audit_rows(700, start=11))  # burst while we weren't looking
    asyncio.run(ing._reconcile_audit("s1"))
    assert _audit_count(cache) == 710
    cache.close()


def test_audit_backfill_stops_at_the_limit(tmp_path):
    # The walk is bounded by the configured backfill limit (rounded up to the
    # page it was reached on, as the jobs backfill is), not the whole history.
    cache, ing = _ingest(
        tmp_path, _backend([], [], {}, {}, _audit_rows(3000)), backfill_limit=600
    )
    asyncio.run(ing._reconcile_audit("s1"))
    assert 600 <= _audit_count(cache) <= 600 + 500
    cache.close()


def test_snapshot_reports_whether_vm_state_was_mirrored(tmp_path):
    # A backend whose discovery hasn't run yet returns no VM state. The snapshot
    # must say so, so the loop retries next cycle instead of leaving the
    # all-servers VM view empty for a whole snapshot interval.
    cache, ing = _ingest(tmp_path, _backend([], [], {}, {}, []))
    assert asyncio.run(ing._reconcile_snapshots("s1")) is False
    assert cache.vm_states() == []
    cache.close()

    cache, ing = _ingest(tmp_path, _backend([], [], {"u1": {"uuid": "u1"}}, {}, []))
    assert asyncio.run(ing._reconcile_snapshots("s1")) is True
    assert len(cache.vm_states()) == 1
    cache.close()


def test_recent_audit_filters_match_the_backend(tmp_path):
    # Same filter semantics as the backend's own /audit, so a filter typed in
    # the UI gives the same answer in both scopes.
    c = FleetCache(tmp_path / "c.db")
    c.upsert_audit(
        "a",
        [
            {
                "id": 1,
                "ts": "2026-07-01T00:00:00",
                "actor": "alice (via gw)",
                "action": "config.write",
            },
            {
                "id": 2,
                "ts": "2026-07-02T00:00:00",
                "actor": "bob",
                "action": "inventory.vm.add",
            },
            {
                "id": 3,
                "ts": "2026-07-03T00:00:00",
                "actor": "ALICE",
                "action": "catalog.purge",
            },
        ],
    )
    ids = lambda **kw: {r["remote_id"] for r in c.recent_audit(**kw)}  # noqa: E731
    assert ids(actor="ali") == {1, 3}  # substring, case-insensitive
    assert ids(category="inventory") == {2}
    assert ids(since="2026-07-02T00:00:00") == {2, 3}
    assert ids(actions=["catalog.purge"]) == {3}
    assert c.recent_audit(actor="%") == []  # wildcards are literal, not globs
    c.close()


# ---- ingest: SSE ---------------------------------------------------------


def test_sse_event_upserts_job(tmp_path):
    client = _backend([], [], {}, {}, [])
    cache, ing = _ingest(tmp_path, client)
    summary = {
        "id": "j1",
        "uuid": "u",
        "name": "web",
        "kind": "backup",
        "level": "inc",
        "status": "running",
        "created_at": "2026-07-01T00:00:00",
        "commands": [{"phase": "backup", "argv": ["virtnbdbackup"]}],
    }

    async def feed():
        await ing._consume_event(
            "s1", f"data: {json.dumps({'type': 'started', 'job': summary})}"
        )
        await ing._consume_event("s1", ": comment line")  # ignored
        await ing._consume_event("s1", "event: ping")  # non-data, ignored
        # status transition arrives; upsert updates in place
        summary["status"] = "succeeded"
        await ing._consume_event(
            "s1", f"data: {json.dumps({'type': 'finished', 'job': summary})}"
        )

    asyncio.run(feed())
    rows = cache.list_jobs()
    assert len(rows) == 1
    assert rows[0]["status"] == "succeeded"
    # commands list was JSON-serialized into the TEXT column
    assert json.loads(rows[0]["commands"])[0]["phase"] == "backup"
    cache.close()


def test_sse_audit_event_upserts_row(tmp_path):
    client = _backend([], [], {}, {}, [])
    cache, ing = _ingest(tmp_path, client)
    row = {
        "id": 5,
        "ts": "2026-07-01T00:00:00",
        "actor": "tony",
        "mechanism": "SSO",
        "action": "config.write",
        "target": "backup",
        "detail": "x",
    }

    async def feed():
        await ing._consume_audit_event(
            "s1", f"data: {json.dumps({'type': 'audit', 'row': row})}"
        )
        await ing._consume_audit_event("s1", ": comment")  # ignored
        # duplicate delivery must not double-insert (append-only on (server, id))
        await ing._consume_audit_event(
            "s1", f"data: {json.dumps({'type': 'audit', 'row': row})}"
        )

    asyncio.run(feed())
    rows = cache.recent_audit()
    assert len(rows) == 1
    assert rows[0]["action"] == "config.write"
    cache.close()


def test_sse_events_publish_to_broker(tmp_path):
    """Live job/audit SSE events are also fanned out to the broker (aggregate SSE)."""
    from nc_backup.gateway.broker import EventBroker

    client = _backend([], [], {}, {}, [])
    cache = FleetCache(tmp_path / "fleet-broker.db")
    broker = EventBroker()
    ing = FleetIngest(
        cache=cache,
        clients={"s1": client},
        mint_assertion=lambda sid, user, role: "tok",
        servers=["s1"],
        settings=_settings(),
        broker=broker,
    )
    jq, aq = broker.subscribe("jobs"), broker.subscribe("audit")
    job = {
        "id": "j1",
        "uuid": "u",
        "status": "running",
        "created_at": "2026-07-01T00:00:00",
    }
    row = {
        "id": 1,
        "ts": "2026-07-01T00:00:00",
        "actor": "a",
        "mechanism": "m",
        "action": "x",
    }

    async def feed():
        await ing._consume_event("s1", f"data: {json.dumps({'job': job})}")
        await ing._consume_audit_event("s1", f"data: {json.dumps({'row': row})}")

    asyncio.run(feed())
    assert jq.get_nowait() == ("s1", job)
    assert aq.get_nowait() == ("s1", row)
    cache.close()


def test_summary_paging_across_equal_timestamps(tmp_path):
    from nc_backup.api import create_api_app
    from nc_backup.config import AppConfig

    app = create_api_app(AppConfig())
    store = app.state.metrics()

    async def scenario():
        async with httpx.AsyncClient(
            base_url="https://testserver", transport=httpx.ASGITransport(app=app)
        ) as client:
            cache, ing = _ingest(tmp_path, client)
            for i in range(502):
                store.record_summary(
                    dict(
                        job_id=str(i),
                        ts="2026-01-01T00:00:00+00:00",
                        kind="backup",
                        uuid="a1a1a1a1-1111-1111-1111-111111111111",
                    )
                )
                if i == 0:
                    await ing._reconcile_backups("s1")
            await ing._reconcile_backups("s1")
            assert len(cache.backup_summaries(limit=1000)) == 502
            cache.close()

    asyncio.run(scenario())


def test_metrics_failure_does_not_block_audit_or_schedules(tmp_path, monkeypatch):
    seen = []
    cache, ing = _ingest(tmp_path, _backend([], [], {}, {}, [], seen=seen))

    async def scenario():
        pruned = asyncio.Event()

        async def disabled(server_id):
            raise RuntimeError("metrics disabled")

        async def prune():
            pruned.set()

        monkeypatch.setattr(ing, "_reconcile_backups", disabled)
        monkeypatch.setattr(ing, "_prune", prune)
        task = asyncio.create_task(ing._reconcile_loop("s1"))
        try:
            await asyncio.wait_for(pruned.wait(), 3)
            assert "metrics disabled" in ing.status()["s1"]["reconcile_error"]
            assert cache.get_cursor("s1", "schedules")
            assert any(req.url.path.endswith("/audit") for req in seen)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            cache.close()

    asyncio.run(scenario())


def test_a_full_summary_page_without_a_cursor_advances_the_watermark(tmp_path):
    samples = [dict(job_id=str(i), uuid="vm", ts="2026-03-01") for i in range(500)]
    seen = []
    cache, ing = _ingest(tmp_path, _backend([], samples, {}, {}, [], seen=seen))
    asyncio.run(ing._reconcile_backups("s1"))
    assert cache.get_cursor("s1", "backup_summary") == "2026-03-01"
    assert len(seen) == 1
    assert len(cache.backup_summaries(limit=500)) == 500
    cache.close()
