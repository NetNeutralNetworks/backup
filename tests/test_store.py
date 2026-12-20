import sqlite3

import pytest

from nc_backup import store as store_mod
from nc_backup.store import JobStore


def _row(
    job_id, uuid, *, status="succeeded", created_at="2024-01-01T00:00:00", kind="backup"
):
    return {
        "id": job_id,
        "uuid": uuid,
        "cluster": "c",
        "hypervisor": "h",
        "kind": kind,
        "level": "copy",
        "status": status,
        "created_at": created_at,
        "started_at": None,
        "ended_at": None,
        "exit_code": 0,
        "error": None,
    }


def test_audit_round_trip_and_filters(tmp_path):
    store = JobStore(tmp_path / "db.sqlite")
    store.record_audit("alice", "gateway-assertion", "config.write", target="api")
    store.record_audit("bob", "admin-cert", "catalog.purge", target="u1", detail="x")
    rows = store.list_audit()
    assert [r["actor"] for r in rows] == ["bob", "alice"]  # newest first
    assert rows[0]["action"] == "catalog.purge" and rows[0]["target"] == "u1"
    # filters
    assert len(store.list_audit(actor="alice")) == 1
    assert store.list_audit(action="config.write")[0]["actor"] == "alice"
    # category = dotted action prefix; "config" must not match "configx.*"
    store.record_audit("eve", "gateway-assertion", "configx.write", target="x")
    assert [r["action"] for r in store.list_audit(category="config")] == [
        "config.write"
    ]
    assert store.list_audit(category="catalog")[0]["actor"] == "bob"
    assert store.list_audit(category="hostkey") == []


def test_audit_actor_filter_is_a_case_insensitive_substring(tmp_path):
    # Actors read "alice (via nc-backup-gateway)", so an exact match would make
    # the filter useless; the cross-server view filters the same way.
    store = JobStore(tmp_path / "db.sqlite")
    store.record_audit(
        "alice (via nc-backup-gateway)", "gateway-assertion", "config.write"
    )
    store.record_audit("bob", "admin-cert", "catalog.purge")
    assert len(store.list_audit(actor="alice")) == 1
    assert len(store.list_audit(actor="ALICE")) == 1
    assert len(store.list_audit(actor="gateway")) == 1
    assert store.list_audit(actor="carol") == []
    # LIKE wildcards in user input are literal, not globs
    assert store.list_audit(actor="%") == []
    assert store.list_audit(actor="_") == []


def test_record_audit_returns_row(tmp_path):
    store = JobStore(tmp_path / "db.sqlite")
    row = store.record_audit("alice", "gateway-assertion", "config.write", target="api")
    assert row["id"] is not None
    assert row["ts"]
    assert (row["actor"], row["action"], row["target"]) == (
        "alice",
        "config.write",
        "api",
    )
    # id matches what the read side returns (idempotent mirroring downstream)
    assert store.list_audit()[0]["id"] == row["id"]


def test_requested_by_persists(tmp_path):
    store = JobStore(tmp_path / "db.sqlite")
    row = _row("j1", "u1")
    row["requested_by"] = "alice (via nc-backup-gateway)"
    store.upsert(row)
    assert store.get("j1")["requested_by"] == "alice (via nc-backup-gateway)"


def test_engine_persists(tmp_path):
    store = JobStore(tmp_path / "db.sqlite")
    store.upsert({**_row("j1", "u1"), "engine": "rbd"})
    store.upsert(_row("j2", "u1"))  # a job that never got to an engine
    assert (store.get("j1")["engine"], store.get("j2")["engine"]) == ("rbd", None)


def test_upsert_and_update(tmp_path):
    store = JobStore(tmp_path / "db.sqlite")
    store.upsert(_row("j1", "u1", status="running"))
    assert store.get("j1")["status"] == "running"
    store.upsert(_row("j1", "u1", status="succeeded"))  # same id -> update
    assert store.get("j1")["status"] == "succeeded"
    assert store.get("missing") is None


def test_query_order_and_filters(tmp_path):
    store = JobStore(tmp_path / "db.sqlite")
    store.upsert(_row("a", "u1", created_at="2024-01-01T00:00:00"))
    store.upsert(_row("b", "u2", created_at="2024-01-02T00:00:00"))
    store.upsert(_row("c", "u1", created_at="2024-01-03T00:00:00", status="failed"))
    assert [r["id"] for r in store.query()] == ["c", "b", "a"]  # newest first
    assert [r["id"] for r in store.query(uuid="u1")] == ["c", "a"]
    assert [r["id"] for r in store.query(status="failed")] == ["c"]
    assert [r["id"] for r in store.query(limit=1)] == ["c"]


def test_cursor_pagination(tmp_path):
    store = JobStore(tmp_path / "db.sqlite")
    for i, ts in enumerate(["2024-01-01", "2024-01-02", "2024-01-03"]):
        store.upsert(_row(f"j{i}", "u", created_at=f"{ts}T00:00:00"))
    page1 = store.query(limit=2)
    assert [r["id"] for r in page1] == ["j2", "j1"]
    page2 = store.query(limit=2, cursor=f"{page1[-1]['created_at']}|{page1[-1]['id']}")
    assert [r["id"] for r in page2] == ["j0"]


def test_cursor_pagination_does_not_skip_created_at_ties(tmp_path):
    # Several jobs can share a created_at (one cron minute firing many VMs).
    # The compound (created_at, id) cursor must not drop the rows that share
    # the boundary timestamp with the last row of the previous page.
    store = JobStore(tmp_path / "db.sqlite")
    for job_id in ("a1", "a2", "a3"):
        store.upsert(_row(job_id, "u", created_at="2024-01-01T00:00:00"))
    store.upsert(_row("b1", "u", created_at="2024-01-02T00:00:00"))

    seen, cursor = [], None
    while True:
        page = store.query(limit=2, cursor=cursor)
        if not page:
            break
        seen += [r["id"] for r in page]
        cursor = f"{page[-1]['created_at']}|{page[-1]['id']}"
    assert seen == ["b1", "a3", "a2", "a1"]  # every row on exactly one page


def test_recover_orphans(tmp_path):
    store = JobStore(tmp_path / "db.sqlite")
    store.upsert(_row("run", "u", status="running"))
    store.upsert(_row("done", "u2", status="succeeded"))
    assert store.recover_orphans() == 1
    assert store.get("run")["status"] == "interrupted"
    assert store.get("done")["status"] == "succeeded"


def test_db_created_when_absent(tmp_path):
    path = tmp_path / "state" / "jobs.db"
    JobStore(path)
    assert path.exists()


def _user_version(path):
    conn = sqlite3.connect(str(path))
    try:
        return conn.execute("PRAGMA user_version").fetchone()[0]
    finally:
        conn.close()


def test_adopts_pre_migration_db(tmp_path):
    # A jobs.db from before migrations existed: table present, user_version 0.
    path = tmp_path / "jobs.db"
    conn = sqlite3.connect(str(path))
    conn.executescript(store_mod._MIGRATIONS[0])  # create table, leave user_version 0
    conn.execute(
        "INSERT INTO jobs (id, uuid, kind, status, created_at) VALUES ('j','u','backup','succeeded','2024')"
    )
    conn.commit()
    conn.close()
    assert _user_version(path) == 0

    store = JobStore(path)  # should migrate without error, preserving the row
    assert _user_version(path) == len(store_mod._MIGRATIONS)
    assert store.get("j")["status"] == "succeeded"
    # the fresh fast path must not skip the later ALTERs
    cols = [r[1] for r in store._conn.execute("PRAGMA table_info(jobs)")]
    assert "commands" in cols


def test_failed_migration_rolls_back_atomically(tmp_path, monkeypatch):
    """A migration + its user_version bump are one transaction: a failure part
    way rolls both back, so the version isn't advanced over a half-applied
    schema (which would wedge startup on the next non-idempotent re-run)."""
    db = tmp_path / "db.sqlite"
    JobStore(db)  # apply the real migrations
    n = len(store_mod._MIGRATIONS)
    # Append a migration that creates a table then hits a hard error.
    bad = "CREATE TABLE probe (x); SELECT bad_fn()"
    monkeypatch.setattr(store_mod, "_MIGRATIONS", store_mod._MIGRATIONS + (bad,))
    monkeypatch.setattr(store_mod, "_VERSION", store_mod._VERSION + 1)
    with pytest.raises(sqlite3.Error):
        JobStore(db)
    monkeypatch.undo()
    s = JobStore(db)
    assert s._conn.execute("PRAGMA user_version").fetchone()[0] == n  # not bumped
    tables = [
        r[0]
        for r in s._conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    ]
    assert "probe" not in tables  # the partial DDL was rolled back


# ---- aggregates for the metrics endpoints ------------------------------------


def test_counts_by_status(tmp_path):
    store = JobStore(tmp_path / "db.sqlite")
    store.upsert(_row("a", "u1"))
    store.upsert(_row("b", "u1", status="failed"))
    store.upsert(_row("c", "u2", kind="restore"))
    counts = {(r["kind"], r["status"]): r["count"] for r in store.counts_by_status()}
    assert counts[("backup", "succeeded")] == 1
    assert counts[("backup", "failed")] == 1
    assert counts[("restore", "succeeded")] == 1


def test_vm_success_rates_window_and_skipped(tmp_path):
    store = JobStore(tmp_path / "db.sqlite")
    for i, status in enumerate(("succeeded", "failed", "succeeded", "skipped")):
        store.upsert(
            _row(f"j{i}", "u1", status=status, created_at=f"2024-01-0{i + 1}T00:00:00")
        )
    store.upsert(
        _row(
            "r1",
            "u1",
            kind="restore",
            status="failed",
            created_at="2024-01-09T00:00:00",
        )
    )
    rates = store.vm_success_rates()
    assert rates == [
        {"uuid": "u1", "total": 3, "succeeded": 2, "success_ratio": 2 / 3}
    ]  # skipped + restores excluded
    # The window bounds how far back each VM's ratio looks.
    narrow = store.vm_success_rates(window=1)
    assert narrow[0]["total"] == 1 and narrow[0]["succeeded"] == 1


def test_backup_failure_streak_bump_and_reset(tmp_path):
    store = JobStore(tmp_path / "db.sqlite")
    assert store.bump_backup_failure_streak("u1") == 1
    assert store.bump_backup_failure_streak("u1") == 2
    assert store.bump_backup_failure_streak("u1") == 3
    # A second VM's streak is independent.
    assert store.bump_backup_failure_streak("u2") == 1
    store.reset_backup_failure_streak("u1")
    assert store.bump_backup_failure_streak("u1") == 1  # counts up from zero again
    assert store.bump_backup_failure_streak("u2") == 2  # u2 untouched by u1's reset


def test_backup_failure_streak_reset_before_any_failure(tmp_path):
    # Resetting a VM with no prior row is a no-op that leaves it at zero.
    store = JobStore(tmp_path / "db.sqlite")
    store.reset_backup_failure_streak("u1")
    assert store.bump_backup_failure_streak("u1") == 1


def test_queue_wait_seconds(tmp_path):
    store = JobStore(tmp_path / "db.sqlite")
    row = _row("j1", "u1", created_at="2024-01-01T00:00:00")
    row["started_at"] = "2024-01-01T00:00:30"
    store.upsert(row)
    row = _row("j2", "u1", created_at="2024-01-02T00:00:00")
    row["started_at"] = "2024-01-02T00:01:30"
    store.upsert(row)
    wait = store.queue_wait_seconds()
    assert round(wait["avg_seconds"]) == 60 and round(wait["max_seconds"]) == 90
    assert JobStore(tmp_path / "empty.sqlite").queue_wait_seconds() is None


# ---- baseline schema + bounded delta window (open_versioned) -----------------


def _fingerprint(conn):
    """Schema identity: per-table column tuples + explicitly created indexes."""
    fp = {}
    tables = [
        r[0]
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name NOT LIKE 'sqlite_%' ORDER BY name"
        )
    ]
    for t in tables:
        cols = [tuple(r)[1:] for r in conn.execute(f"PRAGMA table_info({t})")]
        idx = sorted(
            (
                r[1],
                r[2],
                tuple(i[2] for i in conn.execute(f"PRAGMA index_info({r[1]})")),
            )
            for r in conn.execute(f"PRAGMA index_list({t})")
            if r[3] == "c"  # origin: explicit CREATE INDEX only
        )
        fp[t] = (cols, idx)
    return fp


def _replay_migrations(path, migrations, upto=None):
    """Build a DB the old way: replay deltas 0..upto on a raw connection."""
    conn = sqlite3.connect(path)
    for i, step in enumerate(migrations[:upto]):
        conn.executescript(f"BEGIN;\n{step};\nPRAGMA user_version = {i + 1};\nCOMMIT;")
    return conn


def test_schema_matches_replayed_migrations(tmp_path):
    """Drift guard: _SCHEMA and the migration chain must produce the same DB."""
    fresh = JobStore(tmp_path / "fresh.sqlite")  # empty → _SCHEMA fast path
    replayed = _replay_migrations(tmp_path / "replay.sqlite", store_mod._MIGRATIONS)
    assert _fingerprint(fresh._conn) == _fingerprint(replayed)
    assert (
        fresh._conn.execute("PRAGMA user_version").fetchone()[0] == store_mod._VERSION
    )
    assert replayed.execute("PRAGMA user_version").fetchone()[0] == store_mod._VERSION


def test_fresh_db_skips_migration_replay(tmp_path, monkeypatch):
    """An empty DB executes _SCHEMA directly — no delta ever runs."""

    class Boom(tuple):
        def __getitem__(self, i):
            raise AssertionError("delta replay on a fresh DB")

    monkeypatch.setattr(store_mod, "_MIGRATIONS", Boom(store_mod._MIGRATIONS))
    s = JobStore(tmp_path / "db.sqlite")
    assert s._conn.execute("PRAGMA user_version").fetchone()[0] == store_mod._VERSION


def test_v1_db_upgrades_in_place_with_data(tmp_path):
    """A deployed older-schema DB takes the delta path and keeps its rows."""
    path = tmp_path / "db.sqlite"
    conn = _replay_migrations(
        path, store_mod._MIGRATIONS, upto=1
    )  # v1: no commands col
    conn.execute(
        "INSERT INTO jobs (id, uuid, status, created_at) VALUES ('j1', 'u1', "
        "'succeeded', '2024-01-01T00:00:00')"
    )
    conn.commit()
    conn.close()
    s = JobStore(path)
    assert s._conn.execute("PRAGMA user_version").fetchone()[0] == store_mod._VERSION
    row = s.get("j1")
    assert row["status"] == "succeeded" and row["commands"] is None
    fresh = JobStore(tmp_path / "fresh.sqlite")
    assert _fingerprint(s._conn) == _fingerprint(fresh._conn)


def test_pre_baseline_db_is_recreated(tmp_path, caplog):
    """A DB older than the retained window is dropped + rebuilt from _SCHEMA."""
    path = tmp_path / "db.sqlite"
    conn = _replay_migrations(path, store_mod._MIGRATIONS, upto=1)
    conn.execute(
        "INSERT INTO jobs (id, uuid, status, created_at) VALUES ('old', 'u1', "
        "'succeeded', '2024-01-01T00:00:00')"
    )
    conn.commit()
    with caplog.at_level("WARNING"):
        # Window starts at v2: a v1 DB predates it entirely.
        store_mod.open_versioned(
            conn,
            schema=store_mod._SCHEMA,
            version=2,
            migrations=(),
            floor=2,
            name="jobs.db",
        )
    assert "recreating" in caplog.text
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 2
    assert conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 0  # derived data
    cols = [r[1] for r in conn.execute("PRAGMA table_info(jobs)")]
    assert "commands" in cols


def test_newer_db_is_refused(tmp_path):
    """Fail closed: a downgraded binary must not open an unknown schema."""
    path = tmp_path / "db.sqlite"
    JobStore(path)
    conn = sqlite3.connect(path)
    conn.execute(f"PRAGMA user_version = {store_mod._VERSION + 5}")
    conn.close()
    with pytest.raises(RuntimeError, match="newer nc-backup"):
        JobStore(path)


def test_migration_window_consistency_guard(tmp_path):
    """len(migrations) must cover floor..version — authoring mistakes abort."""
    conn = sqlite3.connect(tmp_path / "db.sqlite")
    with pytest.raises(ValueError, match="cannot cover"):
        store_mod.open_versioned(
            conn,
            schema="CREATE TABLE t (x)",
            version=3,
            migrations=("CREATE TABLE t (x)",),
            floor=0,
            name="x.db",
        )


# ---- one-off (future) backups ----------------------------------------------


def _oneoff(
    oneoff_id, *, uuid="u1", run_at="2026-08-01T00:00:00+00:00", status="pending"
):
    return {
        "id": oneoff_id,
        "uuid": uuid,
        "cluster": "c1",
        "name": "vm",
        "level": None,
        "run_at": run_at,
        "status": status,
        "requested_by": "alice",
        "created_at": "2026-07-30T00:00:00+00:00",
        "job_id": None,
    }


def test_oneoff_add_list_get(tmp_path):
    store = JobStore(tmp_path / "db.sqlite")
    store.add_oneoff(_oneoff("o2", run_at="2026-08-02T00:00:00+00:00"))
    store.add_oneoff(_oneoff("o1", run_at="2026-08-01T00:00:00+00:00"))
    # Listed soonest-first by run_at.
    assert [r["id"] for r in store.list_oneoff()] == ["o1", "o2"]
    assert store.get_oneoff("o1")["uuid"] == "u1"
    assert store.get_oneoff("nope") is None
    assert [r["id"] for r in store.list_oneoff(status="pending")] == ["o1", "o2"]


def test_oneoff_list_keeps_pending_and_newest(tmp_path):
    store = JobStore(tmp_path / "db.sqlite")
    store.add_oneoff(
        _oneoff("old", run_at="2026-07-01T00:00:00+00:00", status="fired"),
        _oneoff("new", run_at="2026-07-02T00:00:00+00:00", status="fired"),
        _oneoff("p2", run_at="2026-08-02T00:00:00+00:00"),
        _oneoff("p1", run_at="2026-08-01T00:00:00+00:00"),
    )
    assert [r["id"] for r in store.list_oneoff()] == ["p1", "p2", "new", "old"]
    assert [r["id"] for r in store.list_oneoff(limit=3)] == ["p1", "p2", "new"]


def test_oneoff_add_is_all_or_nothing(tmp_path):
    store = JobStore(tmp_path / "db.sqlite")
    with pytest.raises(sqlite3.IntegrityError):
        store.add_oneoff(_oneoff("o1"), _oneoff("o1"))
    assert store.list_oneoff() == []


def test_oneoff_claim_is_single_winner(tmp_path):
    store = JobStore(tmp_path / "db.sqlite")
    store.add_oneoff(_oneoff("o1"))
    assert store.claim_oneoff("o1") is True  # pending -> firing
    assert store.claim_oneoff("o1") is False  # already firing (no double-fire)
    assert store.get_oneoff("o1")["status"] == "firing"


def test_oneoff_status_and_cancel(tmp_path):
    store = JobStore(tmp_path / "db.sqlite")
    store.add_oneoff(_oneoff("o1"))
    store.set_oneoff_status("o1", "fired", job_id="job1")
    assert store.get_oneoff("o1")["status"] == "fired"
    assert store.get_oneoff("o1")["job_id"] == "job1"
    # A cancel only succeeds while pending.
    assert store.cancel_oneoff("o1") is False
    store.add_oneoff(_oneoff("o2"))
    assert store.cancel_oneoff("o2") is True
    assert store.get_oneoff("o2")["status"] == "cancelled"


def test_prune_keeps_pending_drops_terminal(tmp_path):
    store = JobStore(tmp_path / "db.sqlite")
    old = "2000-01-01T00:00:00+00:00"
    store.add_oneoff({**_oneoff("keep"), "created_at": old, "status": "pending"})
    store.add_oneoff({**_oneoff("drop"), "created_at": old, "status": "fired"})
    store.prune("2001-01-01T00:00:00+00:00")
    ids = {r["id"] for r in store.list_oneoff()}
    assert ids == {"keep"}  # pending survives regardless of age; terminal pruned


# ---- size cap (db_live_bytes / trim_to_size) ------------------------------


def _sized_db(path, rows_per_table=400):
    """Two history tables with `rows_per_table` fat, timestamp-ordered rows.

    WAL like every real store (see open_db) — the trim's VACUUM/checkpoint order
    only matters in WAL mode."""
    conn = sqlite3.connect(str(path))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE a (ts TEXT, blob TEXT)")
    conn.execute("CREATE TABLE b (ts TEXT, blob TEXT)")
    conn.execute("CREATE TABLE current_state (uuid TEXT)")
    payload = "x" * 2048
    for i in range(rows_per_table):
        ts = f"2026-01-01T00:{i:04d}"
        conn.execute("INSERT INTO a VALUES (?, ?)", (ts, payload))
        conn.execute("INSERT INTO b VALUES (?, ?)", (ts, payload))
    conn.execute("INSERT INTO current_state VALUES ('u1')")
    conn.commit()
    return conn


# One tier holding both tables — the plain proportional case.
_TIERS = ((("a", "ts"), ("b", "ts")),)
_FLAT = (("a", "ts"), ("b", "ts"))


def test_trim_to_size_drops_oldest_until_under_cap(tmp_path):
    conn = _sized_db(tmp_path / "t.db")
    before = store_mod.db_live_bytes(conn)
    cap = before // 2
    freed = store_mod.trim_to_size(conn, _TIERS, cap, name="t.db")

    assert freed > 0
    assert store_mod.db_live_bytes(conn) <= cap
    for table in ("a", "b"):
        rows = conn.execute(f"SELECT ts FROM {table} ORDER BY ts").fetchall()
        assert rows, f"{table} must not be emptied wholesale"
        # The survivors are the newest: the last inserted row is still there and
        # the first is gone.
        assert rows[-1][0] == "2026-01-01T00:0399"
        assert rows[0][0] > "2026-01-01T00:0000"
    # Tables outside the list are untouched.
    assert conn.execute("SELECT COUNT(*) FROM current_state").fetchone()[0] == 1


def test_trim_to_size_shrinks_the_file_on_disk(tmp_path):
    # Regression guard on the VACUUM/checkpoint order: in WAL mode a checkpoint
    # before the VACUUM leaves the reclaimed pages unmerged and the file large.
    path = tmp_path / "t.db"
    conn = _sized_db(path)

    def on_disk():
        return sum(f.stat().st_size for f in tmp_path.glob("t.db*"))

    cap = store_mod.db_live_bytes(conn) // 2
    store_mod.trim_to_size(conn, _TIERS, cap, name="t.db")
    assert on_disk() <= cap * 1.2


def test_trim_to_size_noop_when_unlimited_or_under_cap(tmp_path):
    conn = _sized_db(tmp_path / "t.db", rows_per_table=20)

    def counts():
        return [
            conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t, _ in _FLAT
        ]

    original = counts()

    assert store_mod.trim_to_size(conn, _TIERS, 0, name="t.db") == 0
    assert store_mod.trim_to_size(conn, _TIERS, 1 << 30, name="t.db") == 0
    assert counts() == original


def test_db_live_bytes_ignores_reclaimable_pages(tmp_path):
    conn = _sized_db(tmp_path / "t.db")
    full = store_mod.db_live_bytes(conn)
    conn.execute("DELETE FROM a")
    conn.commit()
    # Deleted pages go to the freelist; the file has not shrunk, but the live
    # size has — that is what the cap is measured against.
    assert store_mod.db_live_bytes(conn) < full


def test_trim_to_size_spares_later_tiers(tmp_path):
    # Table `a` is the bulky per-sample tier, `b` the compact summaries. Trimming
    # `a` alone frees plenty, so `b` must come through untouched — the whole point
    # of tiering: never sacrifice years of coarse trends for a rounding error.
    conn = sqlite3.connect(str(tmp_path / "t.db"))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE a (ts TEXT, blob TEXT)")
    conn.execute("CREATE TABLE b (ts TEXT, blob TEXT)")
    for i in range(2000):
        conn.execute("INSERT INTO a VALUES (?, ?)", (f"2026-01-01T{i:05d}", "x" * 512))
    for i in range(50):
        conn.execute("INSERT INTO b VALUES (?, ?)", (f"2026-01-01T{i:05d}", "y"))
    conn.commit()

    tiers = ((("a", "ts"),), (("b", "ts"),))
    cap = store_mod.db_live_bytes(conn) // 2
    store_mod.trim_to_size(conn, tiers, cap, name="t.db")

    assert store_mod.db_live_bytes(conn) <= cap
    assert conn.execute("SELECT COUNT(*) FROM a").fetchone()[0] < 2000  # trimmed
    assert conn.execute("SELECT COUNT(*) FROM b").fetchone()[0] == 50  # spared


def test_trim_to_size_reaches_later_tiers_when_needed(tmp_path):
    # A cap so small the whole first tier can't satisfy it: the second must give
    # too, or the cap wouldn't be a cap.
    conn = sqlite3.connect(str(tmp_path / "t.db"))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE a (ts TEXT, blob TEXT)")
    conn.execute("CREATE TABLE b (ts TEXT, blob TEXT)")
    for i in range(500):
        conn.execute("INSERT INTO a VALUES (?, ?)", (f"2026-01-01T{i:05d}", "x" * 2048))
        conn.execute("INSERT INTO b VALUES (?, ?)", (f"2026-01-01T{i:05d}", "y" * 2048))
    conn.commit()

    tiers = ((("a", "ts"),), (("b", "ts"),))
    store_mod.trim_to_size(conn, tiers, 64 * 1024, name="t.db")

    assert store_mod.db_live_bytes(conn) <= 64 * 1024
    assert conn.execute("SELECT COUNT(*) FROM b").fetchone()[0] < 500


def test_oneoff_recovery_retries_only_unsubmitted_claims(tmp_path):
    store = JobStore(tmp_path / "jobs.db")
    for key in ("before", "after"):
        store.add_oneoff(
            dict(
                id=key,
                uuid="u",
                cluster="c",
                status="pending",
                created_at="2026-01-01",
                run_at="2026-02-01",
            )
        )
        assert store.claim_oneoff(key)
    job_id = store.get_oneoff("after")["job_id"]
    store.upsert(_row(job_id, "u", status="queued"))
    store.recover_orphans()
    assert store.get_oneoff("before")["status"] == "pending"
    assert store.get_oneoff("after")["status"] == "fired"
    assert store.get_oneoff("after")["job_id"] == job_id
    assert [row["id"] for row in store.queued_backups()] == [job_id]


def test_a_oneoff_whose_job_was_skipped_recovers_as_skipped(tmp_path):
    """The busy VM's skipped job was written; the one-off's status was not."""
    store = JobStore(tmp_path / "jobs.db")
    store.add_oneoff(
        dict(
            id="o1",
            uuid="u",
            cluster="c",
            status="pending",
            created_at="2026-01-01",
            run_at="2026-02-01",
        )
    )
    assert store.claim_oneoff("o1")
    job_id = store.get_oneoff("o1")["job_id"]
    store.upsert(_row(job_id, "u", status="skipped"))
    store.recover_orphans()
    oneoff = store.get_oneoff("o1")
    assert (oneoff["status"], oneoff["job_id"]) == ("skipped", job_id)


def test_skips_and_other_jobs_do_not_mask_failed_backup(tmp_path):
    store = JobStore(tmp_path / "jobs.db")
    store.upsert(_row("bad", "u", status="failed"))
    store.upsert(_row("skip", "u", status="skipped", created_at="2024-01-02"))
    store.upsert(_row("mount", "u", kind="mount", created_at="2024-01-03"))
    assert store.last_backup("u")["status"] == "failed"
