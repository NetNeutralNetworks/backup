"""Persistent job history (SQLite, stdlib `sqlite3`).

Operational history only — never the source of truth for what backups exist
(that's the filesystem + YAML). Lives at `{backup_dir}/state/jobs.db`; recreated
empty if absent. Job *log text* is kept on disk per job, not here. Schema
evolves via a `PRAGMA user_version` migration runner (see `_MIGRATIONS`).
"""

from __future__ import annotations

import datetime
import pathlib
import sqlite3
import threading
from typing import Any

# Current columns, used for INSERT/UPDATE/SELECT DML. (The v1 schema below is
# frozen; new columns are added by appending migrations, and listed here too.)
_COLUMNS = (
    "id", "uuid", "cluster", "hypervisor", "kind", "level", "status",
    "created_at", "started_at", "ended_at", "exit_code", "error", "commands",
)

# Invariant over _COLUMNS — built once, not per upsert (fires every job transition).
_UPSERT_SQL = (
    f"INSERT INTO jobs ({', '.join(_COLUMNS)}) "
    f"VALUES ({', '.join('?' * len(_COLUMNS))}) "
    "ON CONFLICT(id) DO UPDATE SET "
    + ", ".join(f"{c}=excluded.{c}" for c in _COLUMNS if c != "id")
)

# Ordered schema migrations. The DB's `PRAGMA user_version` is the count of
# migrations applied; on open we run any with an index >= that. Add a new step
# by appending to this tuple (e.g. "ALTER TABLE jobs ADD COLUMN bytes INTEGER").
# Migration 1 uses IF NOT EXISTS so it also adopts a pre-migration jobs.db.
_MIGRATIONS: tuple[str, ...] = (
    # 1 — initial jobs table. FROZEN: do not edit; add columns via a new migration.
    """
    CREATE TABLE IF NOT EXISTS jobs (
      id TEXT PRIMARY KEY,
      uuid TEXT, cluster TEXT, hypervisor TEXT, kind TEXT, level TEXT, status TEXT,
      created_at TEXT, started_at TEXT, ended_at TEXT, error TEXT,
      exit_code INTEGER
    );
    CREATE INDEX IF NOT EXISTS idx_jobs_uuid ON jobs(uuid);
    CREATE INDEX IF NOT EXISTS idx_jobs_created ON jobs(created_at);
    """,
    # 2 — executed-command visibility (JSON list of {phase, argv})
    "ALTER TABLE jobs ADD COLUMN commands TEXT",
)

# Non-terminal statuses: a row left in one of these by a crashed process is an
# orphan (recover_orphans marks it interrupted). Mounts add "mapping"/"ready" —
# a mount is a job whose live device can't survive a restart.
_ACTIVE = ("queued", "running", "cancelling", "mapping", "ready")


def _now() -> str:
    return datetime.datetime.now(datetime.UTC).isoformat()


class JobStore:
    def __init__(self, path: pathlib.Path | str) -> None:
        self.path = pathlib.Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        # WAL: a commit is an append + occasional checkpoint instead of a
        # full journal fsync — status updates fire on every job transition.
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._migrate()

    def _migrate(self) -> None:
        """Apply any migrations beyond the DB's current `user_version`.

        Each migration and its `user_version` bump run in one explicit
        transaction (SQLite DDL is transactional), so a crash mid-migration
        rolls both back — never leaving a bumped version with a half-applied
        schema, nor a re-run of a non-idempotent ALTER that would wedge startup.
        """
        with self._lock:
            applied = self._conn.execute("PRAGMA user_version").fetchone()[0]
            for version in range(applied, len(_MIGRATIONS)):
                # executescript commits any open tx first and ignores
                # isolation_level, so drive the transaction explicitly here.
                self._conn.executescript(
                    "BEGIN;\n"
                    f"{_MIGRATIONS[version]};\n"
                    f"PRAGMA user_version = {version + 1};\n"
                    "COMMIT;"
                )

    def upsert(self, row: dict[str, Any]) -> None:
        values = [row.get(c) for c in _COLUMNS]
        with self._lock:
            self._conn.execute(_UPSERT_SQL, values)
            self._conn.commit()

    def get(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM jobs WHERE id = ?", (job_id,)
            ).fetchone()
        return dict(row) if row else None

    def query(
        self,
        *,
        uuid: str | None = None,
        status: str | None = None,
        kind: str | None = None,
        since: str | None = None,
        until: str | None = None,
        limit: int = 50,
        cursor: str | None = None,
    ) -> list[dict[str, Any]]:
        """History newest-first. `cursor` is the last-seen row's keyset position.

        The cursor is `"{created_at}|{id}"`, matching the
        `(created_at, id)` sort order — a bare created_at also works but can
        skip rows that share the boundary timestamp. Several jobs can be
        created in the same microsecond (e.g. one cron minute firing many
        VMs), so the id tiebreaker is what makes pagination lossless.
        """
        clauses: list[str] = []
        params: list[Any] = []
        for col, val in (("uuid", uuid), ("status", status), ("kind", kind)):
            if val is not None:
                clauses.append(f"{col} = ?")
                params.append(val)
        if since is not None:
            clauses.append("created_at >= ?")
            params.append(since)
        if until is not None:
            clauses.append("created_at <= ?")
            params.append(until)
        if cursor is not None:
            created_at, _, job_id = cursor.partition("|")
            if job_id:
                clauses.append("(created_at < ? OR (created_at = ? AND id < ?))")
                params += [created_at, created_at, job_id]
            else:
                clauses.append("created_at < ?")
                params.append(created_at)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, min(limit, 500)))
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM jobs{where} ORDER BY created_at DESC, id DESC LIMIT ?",
                params,
            ).fetchall()
        return [dict(r) for r in rows]

    def prune(self, before_ts: str) -> list[str]:
        """Delete job rows created before `before_ts`; return their ids.

        The caller uses the returned ids to remove each pruned job's on-disk log.
        Job history is disposable (the catalog is filesystem-derived), so this
        bounds long-term growth without touching anything authoritative.
        """
        with self._lock:
            ids = [
                r["id"]
                for r in self._conn.execute(
                    "SELECT id FROM jobs WHERE created_at < ?", (before_ts,)
                ).fetchall()
            ]
            if ids:
                self._conn.execute(
                    "DELETE FROM jobs WHERE created_at < ?", (before_ts,)
                )
                self._conn.commit()
        return ids

    def recover_orphans(self) -> int:
        """Mark jobs left active by a previous (crashed) process as interrupted."""
        placeholders = ", ".join("?" * len(_ACTIVE))
        with self._lock:
            cur = self._conn.execute(
                f"UPDATE jobs SET status = 'interrupted', ended_at = ? "
                f"WHERE status IN ({placeholders})",
                (_now(), *_ACTIVE),
            )
            self._conn.commit()
            return cur.rowcount
