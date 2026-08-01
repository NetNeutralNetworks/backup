"""Tests for the gateway's cross-server /fleet/* endpoints (served from cache).

The fleet cache is seeded directly via `app.state.cache` — no live backend or
ingest loop is needed — then the endpoints are exercised over HTTP behind the
auth gate, covering aggregation, keyset pagination, server scoping, freshness,
and the audit permission gate.
"""

from __future__ import annotations

import pytest
from starlette.testclient import TestClient

from nc_backup.config import GatewayConfig
from nc_backup.gateway import app as gateway_app


@pytest.fixture(autouse=True)
def _tmp_state(tmp_path, monkeypatch):
    monkeypatch.setenv("NC_BACKUP_STATE_DIR", str(tmp_path))


def _cfg():
    return GatewayConfig.model_validate(
        {
            "session_secret": "test-secret",
            # No live backends here — seed the cache directly and keep the tests
            # deterministic (no background reconcile racing the assertions).
            "cache": {"enabled": False},
            "auth": {
                "mode": "local",
                "local": {
                    "users": [
                        {"username": "admin", "password": "pw", "role": "admin"},
                        {"username": "view", "password": "pw", "role": "viewer"},
                    ]
                },
            },
            "servers": [
                {
                    "id": "a",
                    "label": "A",
                    "url": "https://a.example:8443",
                    "cert": "/c",
                    "key": "/k",
                    "cacert": "/ca",
                },
                {
                    "id": "b",
                    "label": "B",
                    "url": "https://b.example:8443",
                    "cert": "/c",
                    "key": "/k",
                    "cacert": "/ca",
                },
            ],
        }
    )


@pytest.fixture
def app(monkeypatch):
    monkeypatch.setattr(gateway_app, "_ssl_context", lambda *a, **k: None)
    return gateway_app.create_app(_cfg())


def _login(client, user="admin"):
    return client.post("/auth/login", json={"username": user, "password": "pw"})


def _job(jid, created_at, *, status="success", kind="backup", uuid="u1"):
    return {
        "id": jid,
        "uuid": uuid,
        "cluster": "c1",
        "hypervisor": "hv1",
        "kind": kind,
        "level": "full",
        "status": status,
        "created_at": created_at,
    }


def _seed(app):
    """Populate the cache with jobs/audit/vm_state across servers a and b."""
    cache = app.state.cache
    cache.upsert_jobs(
        "a", [_job("j1", "2026-01-01T00:00:00"), _job("j3", "2026-01-03T00:00:00")]
    )
    cache.upsert_jobs("b", [_job("j2", "2026-01-02T00:00:00", status="failed")])
    cache.upsert_audit(
        "a",
        [{"id": 1, "ts": "2026-01-01T00:00:00", "actor": "x", "action": "backup.run"}],
    )
    cache.upsert_vm_states(
        "a", [{"uuid": "u1", "cluster": "c1", "name": "vm-a", "state": "running"}]
    )
    cache.upsert_vm_states(
        "b", [{"uuid": "u2", "cluster": "c1", "name": "vm-b", "state": "shut off"}]
    )
    # cursor = keyset watermark; reconciled_at is stamped wall-clock (freshness).
    cache.mark_reconciled("a", "jobs", "2026-01-03T00:00:00")
    cache.mark_reconciled("a", "audit", "2026-01-01T00:00:00")
    return cache


# ---- auth gate --------------------------------------------------------------


def test_fleet_endpoints_require_auth(app):
    with TestClient(app, base_url="https://testserver") as client:
        for path in ("/fleet/servers", "/fleet/jobs", "/fleet/vms", "/fleet/audit"):
            assert client.get(path).status_code == 401, path


# ---- aggregation + pagination ----------------------------------------------


def test_fleet_jobs_aggregates_newest_first(app):
    _seed(app)
    with TestClient(app, base_url="https://testserver") as client:
        _login(client)
        body = client.get("/fleet/jobs").json()
    ids = [(j["server_id"], j["id"]) for j in body["jobs"]]
    # Newest-first across both servers: j3 (a, 01-03), j2 (b, 01-02), j1 (a, 01-01).
    assert ids == [("a", "j3"), ("b", "j2"), ("a", "j1")]
    assert body["next_cursor"] is None
    assert set(body["as_of"]) == {"a", "b"}
    assert isinstance(body["as_of"]["a"], str)  # a was reconciled
    assert body["as_of"]["b"] is None  # b never synced


def test_fleet_jobs_keyset_pagination(app):
    _seed(app)
    with TestClient(app, base_url="https://testserver") as client:
        _login(client)
        page1 = client.get("/fleet/jobs?limit=2").json()
        assert [j["id"] for j in page1["jobs"]] == ["j3", "j2"]
        assert page1["next_cursor"] is not None
        page2 = client.get(f"/fleet/jobs?limit=2&cursor={page1['next_cursor']}").json()
    assert [j["id"] for j in page2["jobs"]] == ["j1"]
    assert page2["next_cursor"] is None


def test_fleet_jobs_filters(app):
    _seed(app)
    with TestClient(app, base_url="https://testserver") as client:
        _login(client)
        only_a = client.get("/fleet/jobs?servers=a").json()
        assert {j["server_id"] for j in only_a["jobs"]} == {"a"}
        assert set(only_a["as_of"]) == {"a"}
        failed = client.get("/fleet/jobs?status=failed").json()
        assert [j["id"] for j in failed["jobs"]] == ["j2"]


def test_fleet_jobs_unknown_server_is_rejected(app):
    with TestClient(app, base_url="https://testserver") as client:
        _login(client)
        r = client.get("/fleet/jobs?servers=nope")
        assert r.status_code == 400 and "unknown" in r.json()["detail"].lower()


def test_fleet_jobs_bad_cursor_is_400(app):
    with TestClient(app, base_url="https://testserver") as client:
        _login(client)
        assert client.get("/fleet/jobs?cursor=garbage").status_code == 400


def test_fleet_vms_aggregates(app):
    _seed(app)
    with TestClient(app, base_url="https://testserver") as client:
        _login(client)
        body = client.get("/fleet/vms").json()
    names = {(v["server_id"], v["name"]) for v in body["vms"]}
    assert names == {("a", "vm-a"), ("b", "vm-b")}


def test_fleet_schedules_aggregates_and_scopes(app):
    cache = app.state.cache
    cache.replace_schedules(
        "a",
        [
            {
                "uuid": "u1",
                "cluster": "c1",
                "name": "vm-a",
                "schedule": "0 1 * * *",
                "type": "inc",
                "next_run": "2026-08-01T01:00:00+00:00",
            }
        ],
        [{"id": "o1", "uuid": "u1", "run_at": "2026-08-02", "status": "pending"}],
    )
    cache.replace_schedules(
        "b",
        [
            {
                "uuid": "u2",
                "cluster": "c2",
                "name": "vm-b",
                "schedule": "0 2 * * *",
                "type": "full",
                "next_run": None,
            }
        ],
        [],
    )
    with TestClient(app, base_url="https://testserver") as client:
        _login(client)
        body = client.get("/fleet/schedules").json()
        assert {(r["server_id"], r["uuid"]) for r in body["recurring"]} == {
            ("a", "u1"),
            ("b", "u2"),
        }
        assert [(o["server_id"], o["id"]) for o in body["oneoff"]] == [("a", "o1")]
        assert set(body["as_of"]) == {"a", "b"}
        scoped = client.get("/fleet/schedules?servers=b").json()
        assert [r["server_id"] for r in scoped["recurring"]] == ["b"]
        assert scoped["oneoff"] == []


# ---- freshness --------------------------------------------------------------


def test_fleet_servers_reports_all_configured_with_freshness(app):
    _seed(app)
    with TestClient(app, base_url="https://testserver") as client:
        _login(client)
        body = client.get("/fleet/servers").json()
    by_id = {s["id"]: s for s in body["servers"]}
    assert set(by_id) == {"a", "b"}  # every configured server is listed
    assert isinstance(by_id["a"]["reconciled_at"], str)  # a was reconciled
    assert set(by_id["a"]["streams"]) == {"jobs", "audit"}  # per-stream freshness
    assert by_id["b"]["reconciled_at"] is None  # never reconciled yet
    assert by_id["a"]["label"] == "A"
    assert by_id["a"]["ingest"] is False  # ingest disabled in this cfg


# ---- permission gate --------------------------------------------------------


def test_fleet_audit_requires_audit_read(app):
    _seed(app)
    with TestClient(app, base_url="https://testserver") as client:
        # viewer lacks audit.read -> 403, but can still read jobs/vms.
        _login(client, user="view")
        assert client.get("/fleet/audit").status_code == 403
        assert client.get("/fleet/jobs").status_code == 200
        assert client.get("/fleet/vms").status_code == 200
        client.post("/auth/logout", headers={"Origin": "https://testserver"})
        # admin has audit.read -> 200 and sees the row.
        _login(client, user="admin")
        r = client.get("/fleet/audit")
        assert r.status_code == 200
        assert [row["action"] for row in r.json()["audit"]] == ["backup.run"]


# ---- fleet metrics (cache-backed, backup-level) -----------------------------


def test_fleet_metrics_backups_aggregates(app):
    cache = app.state.cache
    cache.upsert_backup_summaries(
        "a",
        [
            {
                "job_id": "j1",
                "uuid": "u1",
                "ts": "2026-01-01T00:00:00",
                "kind": "backup",
                "duration_seconds": 100.0,
                "stored_bytes": 500,
            }
        ],
    )
    cache.upsert_backup_summaries(
        "b",
        [
            {
                "job_id": "j2",
                "uuid": "u2",
                "ts": "2026-01-02T00:00:00",
                "kind": "backup",
                "duration_seconds": 50.0,
                "stored_bytes": 100,
            }
        ],
    )
    with TestClient(app, base_url="https://testserver") as client:
        _login(client)
        body = client.get("/fleet/metrics/backups").json()
    assert {s["server_id"] for s in body["samples"]} == {"a", "b"}
    assert set(body["as_of"]) == {"a", "b"}


def test_fleet_metrics_success_series_buckets_per_server(app):
    cache = app.state.cache
    cache.upsert_jobs(
        "a",
        [
            _job("ja", "2026-01-01T00:00:00", status="succeeded"),
            _job("jb", "2026-01-01T01:00:00", status="failed"),
        ],
    )
    cache.upsert_jobs("b", [_job("jc", "2026-01-01T00:00:00", status="succeeded")])
    with TestClient(app, base_url="https://testserver") as client:
        _login(client)
        body = client.get("/fleet/metrics/success?bucket=86400").json()
    per = {}
    for s in body["samples"]:
        d = per.setdefault(s["server_id"], {"total": 0, "succeeded": 0})
        d["total"] += s["total"]
        d["succeeded"] += s["succeeded"]
    assert per["a"] == {"total": 2, "succeeded": 1}
    assert per["b"] == {"total": 1, "succeeded": 1}


def test_fleet_metrics_requires_metrics_read():
    # A role without metrics.read is denied the cache-backed aggregates.
    app, _ = _metrics_app(role="nobody")
    with TestClient(app, base_url="https://testserver") as client:
        assert client.get("/fleet/metrics/backups").status_code == 403
        assert client.get("/fleet/metrics/success").status_code == 403


# ---- aggregate SSE streams --------------------------------------------------


def test_fleet_streams_require_auth(app):
    with TestClient(app, base_url="https://testserver") as client:
        for path in ("/fleet/jobs/stream", "/fleet/audit/stream"):
            assert client.get(path).status_code == 401, path


def test_fleet_audit_stream_requires_audit_read(app):
    with TestClient(app, base_url="https://testserver") as client:
        _login(client, user="view")  # viewer lacks audit.read
        assert client.get("/fleet/audit/stream").status_code == 403


def test_fleet_jobs_stream_rejects_unknown_server(app):
    with TestClient(app, base_url="https://testserver") as client:
        _login(client)
        r = client.get("/fleet/jobs/stream?servers=nope")
        assert r.status_code == 400


# ---- live fan-out metrics (host + repositories) -----------------------------


def _metrics_app(*, authed=True, role="admin", clients=None, shared=None):
    """A minimal Starlette app mounting just the fleet routes, with injected
    stubs — so the fan-out (which needs working clients + mint) is testable
    without real backends or key files."""
    from unittest.mock import MagicMock

    import httpx2 as httpx
    from starlette.applications import Starlette

    from nc_backup.gateway.fleet import make_fleet_routes

    async def _authed_ok(_request):
        return authed

    routes = make_fleet_routes(
        cache=MagicMock(),
        gateway=_cfg(),
        authed_ok=_authed_ok,
        session_role=lambda _r: role,
        ingest=None,
        broker=None,
        clients=clients or {},
        mint_assertion=lambda sid, user, role: "tok",
        session_identity=lambda _r: ("u", role),
        relay=MagicMock(),
        shared=shared,
    )
    return Starlette(routes=routes), httpx


def test_fleet_metrics_host_gates_and_scope():
    app, _ = _metrics_app(authed=False)
    with TestClient(app, base_url="https://testserver") as c:
        assert c.get("/fleet/metrics/host").status_code == 401
    app, _ = _metrics_app(role="nobody")  # a role without metrics.read
    with TestClient(app, base_url="https://testserver") as c:
        assert c.get("/fleet/metrics/host").status_code == 403
        assert c.get("/fleet/metrics/repositories").status_code == 403
    app, _ = _metrics_app()  # admin
    with TestClient(app, base_url="https://testserver") as c:
        assert c.get("/fleet/metrics/host?servers=nope").status_code == 400


def test_fleet_metrics_host_merges_and_fails_soft():
    import httpx2 as httpx

    def ok_host(request):
        return httpx.Response(
            200, json={"samples": [{"ts": "2026-01-01T00:00:00", "cpu_percent": 12}]}
        )

    def down(request):
        raise httpx.ConnectError("unreachable")

    clients = {
        "a": httpx.AsyncClient(
            transport=httpx.MockTransport(ok_host), base_url="https://a"
        ),
        "b": httpx.AsyncClient(
            transport=httpx.MockTransport(down), base_url="https://b"
        ),
    }
    app, _ = _metrics_app(clients=clients)
    with TestClient(app, base_url="https://testserver") as c:
        body = c.get("/fleet/metrics/host").json()
    # Server a's samples are tagged with server_id; b failed soft into errors.
    assert [s["server_id"] for s in body["samples"]] == ["a"]
    assert body["samples"][0]["cpu_percent"] == 12
    assert "b" in body["errors"] and "a" not in body["errors"]
    assert body["as_of"]["a"] == "2026-01-01T00:00:00"


def test_fleet_metrics_repositories_merges():
    import httpx2 as httpx

    def repos(request):
        return httpx.Response(
            200,
            json={
                "repositories": [
                    {
                        "repository": "default",
                        "latest": {
                            "ts": "2026-01-02T00:00:00",
                            "used_bytes": 5,
                            "total_bytes": 10,
                            "free_bytes": 5,
                        },
                        "days_until_full": 30,
                        "samples": [{"ts": "2026-01-01T00:00:00", "used_bytes": 4}],
                    }
                ]
            },
        )

    clients = {
        "a": httpx.AsyncClient(
            transport=httpx.MockTransport(repos), base_url="https://a"
        ),
        "b": httpx.AsyncClient(
            transport=httpx.MockTransport(repos), base_url="https://b"
        ),
    }
    app, _ = _metrics_app(clients=clients)
    with TestClient(app, base_url="https://testserver") as c:
        body = c.get("/fleet/metrics/repositories").json()
    assert {r["server_id"] for r in body["repos"]} == {"a", "b"}
    assert all(r["repository"] == "default" for r in body["repos"])
    assert body["errors"] == {}


def test_fleet_metrics_fanout_shared_across_viewers_and_keyed():
    import httpx2 as httpx

    calls = {"n": 0}

    def counting(request):
        calls["n"] += 1
        return httpx.Response(200, json={"samples": []})

    clients = {
        "a": httpx.AsyncClient(
            transport=httpx.MockTransport(counting), base_url="https://a"
        )
    }
    app, _ = _metrics_app(clients=clients)
    with TestClient(app, base_url="https://testserver") as c:
        # Exact `since` values never repeat across polls/viewers (charts
        # quantize per tick) — same 10s bucket must share one upstream sweep.
        c.get("/fleet/metrics/host", params={"since": "2026-07-31T00:00:00+00:00"})
        c.get("/fleet/metrics/host", params={"since": "2026-07-31T00:00:01+00:00"})
        assert calls["n"] == 1
        # A different bucket is a different window — refetch.
        c.get("/fleet/metrics/host", params={"since": "2026-07-31T00:05:00+00:00"})
        assert calls["n"] == 2
        # Scope is part of the key.
        c.get(
            "/fleet/metrics/host",
            params={"servers": "a", "since": "2026-07-31T00:00:00+00:00"},
        )
        assert calls["n"] == 3
        # And so is the path: repositories shares independently of host.
        c.get("/fleet/metrics/repositories")
        c.get("/fleet/metrics/repositories")
        assert calls["n"] == 4


def test_fleet_clusters_and_repositories_merge_and_fail_soft():
    import httpx2 as httpx

    def backend_a(request):
        if request.url.path.endswith("/clusters"):
            return httpx.Response(200, json={"clusters": [{"name": "c1", "vms": []}]})
        if request.url.path.endswith("/orphans"):
            return httpx.Response(
                200, json={"orphans": [{"uuid": "u9", "name": "old-vm", "chains": 2}]}
            )
        if request.url.path.endswith("/mounts"):
            return httpx.Response(
                200, json={"mounts": [{"id": "m1", "status": "ready", "uuid": "u1"}]}
            )
        return httpx.Response(
            200, json={"repositories": [{"name": "primary", "dir": "/b"}]}
        )

    def down(request):
        raise httpx.ConnectError("unreachable")

    clients = {
        "a": httpx.AsyncClient(
            transport=httpx.MockTransport(backend_a), base_url="https://a"
        ),
        "b": httpx.AsyncClient(
            transport=httpx.MockTransport(down), base_url="https://b"
        ),
    }
    app, _ = _metrics_app(clients=clients)
    with TestClient(app, base_url="https://testserver") as c:
        body = c.get("/fleet/clusters").json()
        # Per-server rows in configured order; a down server fails soft.
        assert [r["server_id"] for r in body["servers"]] == ["a", "b"]
        assert body["servers"][0]["clusters"][0]["name"] == "c1"
        assert "error" in body["servers"][1]
        repos = c.get("/fleet/repositories").json()
        assert repos["servers"][0]["repositories"][0]["name"] == "primary"
        assert "error" in repos["servers"][1]
        orphans = c.get("/fleet/orphans").json()
        assert orphans["servers"][0]["orphans"][0]["uuid"] == "u9"
        assert "error" in orphans["servers"][1]
        # Mounts are live devices on their own server — same fan-out contract,
        # so the Jobs page can pin active mounts in both scopes.
        mounts = c.get("/fleet/mounts").json()
        assert mounts["servers"][0]["mounts"][0]["id"] == "m1"
        assert "error" in mounts["servers"][1]
        # Scoping.
        scoped = c.get("/fleet/clusters?servers=a").json()
        assert [r["server_id"] for r in scoped["servers"]] == ["a"]


def test_fleet_inventory_shared_until_invalidated():
    import httpx2 as httpx

    from nc_backup.gateway.fleet import SharedResults

    calls = {"n": 0}

    def counting(request):
        calls["n"] += 1
        return httpx.Response(200, json=[])

    clients = {
        "a": httpx.AsyncClient(
            transport=httpx.MockTransport(counting), base_url="https://a"
        )
    }
    shared = SharedResults()
    app, _ = _metrics_app(clients=clients, shared=shared)
    with TestClient(app, base_url="https://testserver") as c:
        c.get("/fleet/clusters")
        c.get("/fleet/clusters")
        assert calls["n"] == 1  # second read served from the shared result
        # A mutating proxy call invalidates (the proxy calls this hook) — the
        # next read re-fans-out instead of serving pre-write data.
        shared.invalidate()
        c.get("/fleet/clusters")
        assert calls["n"] == 2


def test_fleet_metrics_stream_gates():
    app, _ = _metrics_app(authed=False)
    with TestClient(app, base_url="https://testserver") as c:
        assert c.get("/fleet/metrics/stream").status_code == 401
    app, _ = _metrics_app()  # admin, unknown server → 400 before streaming
    with TestClient(app, base_url="https://testserver") as c:
        assert c.get("/fleet/metrics/stream?servers=nope").status_code == 400
