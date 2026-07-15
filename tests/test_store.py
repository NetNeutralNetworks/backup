import sqlite3

import pytest

from nc_backup import store as store_mod
from nc_backup.store import JobStore


def _row(job_id, uuid, *, status="succeeded", created_at="2024-01-01T00:00:00", kind="backup"):
    return {
        "id": job_id, "uuid": uuid, "cluster": "c", "hypervisor": "h", "kind": kind,
        "level": "copy", "status": status, "created_at": created_at,
        "started_at": None, "ended_at": None, "exit_code": 0, "error": None,
    }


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


def test_fresh_db_is_stamped_to_latest_version(tmp_path):
    path = tmp_path / "jobs.db"
    JobStore(path)
    assert _user_version(path) == len(store_mod._MIGRATIONS)


def test_adopts_pre_migration_db(tmp_path):
    # A jobs.db from before migrations existed: table present, user_version 0.
    path = tmp_path / "jobs.db"
    conn = sqlite3.connect(str(path))
    conn.executescript(store_mod._MIGRATIONS[0])  # create table, leave user_version 0
    conn.execute("INSERT INTO jobs (id, uuid, kind, status, created_at) VALUES ('j','u','backup','succeeded','2024')")
    conn.commit()
    conn.close()
    assert _user_version(path) == 0

    store = JobStore(path)  # should migrate without error, preserving the row
    assert _user_version(path) == len(store_mod._MIGRATIONS)
    assert store.get("j")["status"] == "succeeded"


def test_new_migration_is_applied_incrementally(tmp_path, monkeypatch):
    path = tmp_path / "jobs.db"
    JobStore(path)  # at current latest version
    base = len(store_mod._MIGRATIONS)

    # Append a v+1 migration and re-open — only the new step runs.
    monkeypatch.setattr(
        store_mod,
        "_MIGRATIONS",
        (*store_mod._MIGRATIONS, "ALTER TABLE jobs ADD COLUMN bytes_total INTEGER"),
    )
    store = JobStore(path)
    assert _user_version(path) == base + 1
    cols = [r[1] for r in store._conn.execute("PRAGMA table_info(jobs)").fetchall()]
    assert "bytes_total" in cols


def test_migration_and_reopen_is_idempotent(tmp_path):
    db = tmp_path / "db.sqlite"
    s = JobStore(db)
    n = len(store_mod._MIGRATIONS)
    assert s._conn.execute("PRAGMA user_version").fetchone()[0] == n
    # Reopening runs no migration again (the non-idempotent ALTER would raise).
    s2 = JobStore(db)
    assert s2._conn.execute("PRAGMA user_version").fetchone()[0] == n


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
    with pytest.raises(sqlite3.Error):
        JobStore(db)
    monkeypatch.undo()
    s = JobStore(db)
    assert s._conn.execute("PRAGMA user_version").fetchone()[0] == n  # not bumped
    tables = [
        r[0] for r in s._conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    ]
    assert "probe" not in tables  # the partial DDL was rolled back
