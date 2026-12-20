"""Persistent job + audit history and the configuration (SQLite, stdlib
`sqlite3`).

Never the source of truth for what backups exist (that's the filesystem).
Lives at `{state_dir}/history.db`; recreated empty if absent. Job *log text* is
kept on disk per job, not here. Holds job history, an `audit` table (who did
which mutating action) and the configuration, which the config file mirrors
(see `config_store`). Schema evolves via a `PRAGMA user_version` migration
runner (see `_MIGRATIONS`).
"""

from __future__ import annotations

import contextlib
import datetime
import logging
import os
import pathlib
import sqlite3
import threading
from collections.abc import Callable, Sequence
from typing import Any
from .util import escape_like
from .util import utcnow_iso as _now

logger = logging.getLogger(__name__)

# Current columns, used for INSERT/UPDATE/SELECT DML. (The v1 schema below is
# frozen; new columns are added by appending migrations, and listed here too.)
_COLUMNS = (
    "id",
    "uuid",
    "cluster",
    "hypervisor",
    "kind",
    "level",
    "status",
    "created_at",
    "started_at",
    "ended_at",
    "exit_code",
    "error",
    "commands",
    "requested_by",
    "chain_intact",
    "engine",
    "requested_level",
)

# The CURRENT schema (version _VERSION), executed directly on a fresh DB — the
# live schema stays readable in one block and never replays history. Existing
# DBs upgrade through _MIGRATIONS instead, so the two must describe the same
# end state (a schema-equivalence test guards the drift).
_SCHEMA = """
    CREATE TABLE IF NOT EXISTS jobs (
      id TEXT PRIMARY KEY,
      uuid TEXT, cluster TEXT, hypervisor TEXT, kind TEXT, level TEXT, status TEXT,
      created_at TEXT, started_at TEXT, ended_at TEXT, error TEXT,
      exit_code INTEGER,
      commands TEXT,
      requested_by TEXT,
      chain_intact INTEGER,
      engine TEXT,
      requested_level TEXT
    );
    CREATE INDEX IF NOT EXISTS idx_jobs_uuid ON jobs(uuid);
    CREATE INDEX IF NOT EXISTS idx_jobs_created ON jobs(created_at);
    CREATE TABLE IF NOT EXISTS audit (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      ts TEXT NOT NULL, actor TEXT NOT NULL, mechanism TEXT NOT NULL,
      action TEXT NOT NULL, target TEXT, detail TEXT
    );
    CREATE INDEX IF NOT EXISTS idx_audit_ts ON audit(ts);
    CREATE TABLE IF NOT EXISTS vm_alert_state (
      uuid TEXT PRIMARY KEY,
      consecutive_backup_failures INTEGER NOT NULL DEFAULT 0,
      updated_at TEXT
    );
    CREATE TABLE IF NOT EXISTS oneoff_backups (
      id TEXT PRIMARY KEY,
      uuid TEXT NOT NULL, cluster TEXT NOT NULL, name TEXT, level TEXT,
      run_at TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
      requested_by TEXT, created_at TEXT NOT NULL, job_id TEXT
    );
    CREATE INDEX IF NOT EXISTS idx_oneoff_status ON oneoff_backups(status);
    CREATE TABLE IF NOT EXISTS config (
      id INTEGER PRIMARY KEY CHECK (id = 1),
      version INTEGER NOT NULL, doc TEXT NOT NULL, updated_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS recurring (
      uuid TEXT PRIMARY KEY, schedule TEXT NOT NULL, next_run TEXT NOT NULL
    );
"""
_VERSION = 11  # schema version _SCHEMA describes (== _BASELINE + len(_MIGRATIONS))
_BASELINE = 0  # floor of the retained delta window (see open_versioned)

# Ordered schema deltas for versions _BASELINE.._VERSION. `PRAGMA user_version` is
# the count applied; on open a DB runs any with an index >= that. Add a step by
# appending here AND folding the same change into _SCHEMA (+ bump _VERSION).
# Squash policy: when this window gets long, fold old deltas into _SCHEMA, raise
# _BASELINE and delete them — pre-baseline DBs are disposable and get recreated,
# so the tuple stays bounded.
# Migration 1 uses IF NOT EXISTS so it also adopts a pre-migration DB.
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
    # 3 — the acting identity that requested a job (RBAC audit)
    "ALTER TABLE jobs ADD COLUMN requested_by TEXT",
    # 4 — audit log of mutating actions
    """
    CREATE TABLE IF NOT EXISTS audit (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      ts TEXT NOT NULL, actor TEXT NOT NULL, mechanism TEXT NOT NULL,
      action TEXT NOT NULL, target TEXT, detail TEXT
    );
    CREATE INDEX IF NOT EXISTS idx_audit_ts ON audit(ts);
    """,
    # 5 — per-VM consecutive backup-failure counter (drives alert thresholds)
    """
    CREATE TABLE IF NOT EXISTS vm_alert_state (
      uuid TEXT PRIMARY KEY,
      consecutive_backup_failures INTEGER NOT NULL DEFAULT 0,
      updated_at TEXT
    );
    """,
    # 6 — cancel that surgically reverted its leaf checkpoint (chain still
    # continuable): 1 = chain intact, else NULL. Lets the next backup continue
    # an incremental instead of forcing a full.
    "ALTER TABLE jobs ADD COLUMN chain_intact INTEGER",
    # 7 — persistent one-off (future) backups: durable pending requests the
    # scheduler re-registers on start/reload, so a run scheduled for later
    # survives a restart. Terminal rows are pruned with job history.
    """
    CREATE TABLE IF NOT EXISTS oneoff_backups (
      id TEXT PRIMARY KEY,
      uuid TEXT NOT NULL, cluster TEXT NOT NULL, name TEXT, level TEXT,
      run_at TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
      requested_by TEXT, created_at TEXT NOT NULL, job_id TEXT
    );
    CREATE INDEX IF NOT EXISTS idx_oneoff_status ON oneoff_backups(status);
    """,
    # 8 — the engine a job ran with (virtnbd | rbd); NULL when it never got
    # that far.
    "ALTER TABLE jobs ADD COLUMN engine TEXT",
    # 9 — the level a backup was asked for (NULL: by the VM's type), so a
    # queued one can be taken up again after a restart
    "ALTER TABLE jobs ADD COLUMN requested_level TEXT",
    # 10 — the configuration: the config file's `backup_server` section (JSON)
    """
    CREATE TABLE IF NOT EXISTS config (
      id INTEGER PRIMARY KEY CHECK (id = 1),
      version INTEGER NOT NULL, doc TEXT NOT NULL, updated_at TEXT NOT NULL
    );
    """,
    # 11 — next scheduled backups, for coalescing after downtime
    """
    CREATE TABLE IF NOT EXISTS recurring (
      uuid TEXT PRIMARY KEY, schedule TEXT NOT NULL, next_run TEXT NOT NULL
    );
    """,
)

# Non-terminal statuses: a row left in one of these by a crashed process is an
# orphan (recover_orphans marks it interrupted). Mounts add "mapping"/"ready" —
# a mount is a job whose live device can't survive a restart.
_ACTIVE = ("queued", "running", "cancelling", "mapping", "ready")


def upsert_sql(
    table: str,
    cols: Sequence[str],
    pk: Sequence[str],
    update: Sequence[str] | None = None,
) -> str:
    """Build an idempotent INSERT … ON CONFLICT upsert over `cols` (pk = key).

    `update` narrows what the conflict path overwrites; the rest are insert-only.
    That is how two writers share a row without clobbering each other — discovery
    owns a vm_state row's identity columns, the walk and finalize passes own
    disjoint halves of chain_stats. Default: every non-pk column.
    """
    placeholders = ", ".join("?" * len(cols))
    sets = [c for c in (update if update is not None else cols) if c not in pk]
    base = f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({placeholders})"
    if sets:  # mutable rows (jobs, summaries, chain/vm state) refresh in place
        assignments = ", ".join(f"{c}=excluded.{c}" for c in sets)
        return f"{base} ON CONFLICT({', '.join(pk)}) DO UPDATE SET {assignments}"
    return f"{base} ON CONFLICT({', '.join(pk)}) DO NOTHING"  # append-only (audit)


def prepare_private_db(path: pathlib.Path) -> None:
    """Restrict the database and existing SQLite sidecars before opening."""
    path.parent.mkdir(parents=True, exist_ok=True)
    os.close(os.open(path, os.O_RDWR | os.O_CREAT, 0o600))
    for suffix in ("", "-wal", "-shm"):
        with contextlib.suppress(FileNotFoundError):
            os.chmod(f"{path}{suffix}", 0o600)


def open_db(
    path: pathlib.Path | str,
    *,
    schema: str,
    version: int,
    migrations: tuple[str, ...],
    floor: int = 0,
    name: str = "database",
    pragmas: Sequence[str] = (),
) -> sqlite3.Connection:
    """Open (creating the parent dir) a WAL-mode connection at `path`, brought to
    schema `version` by `open_versioned`. WAL makes a commit an append plus an
    occasional checkpoint rather than a full journal fsync."""
    path = pathlib.Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), check_same_thread=False)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        for pragma in pragmas:
            conn.execute(pragma)
        open_versioned(
            conn,
            schema=schema,
            version=version,
            migrations=migrations,
            floor=floor,
            name=name,
        )
    except BaseException:
        conn.close()
        raise
    return conn


# Trim to a little under the cap so the next cycle doesn't immediately re-trim,
# and bound the passes so a pathological table can't spin. Passes allow for
# working down the tiers when the first one can't free enough on its own.
_TRIM_TARGET = 0.9
_TRIM_PASSES = 8


def db_live_bytes(conn: sqlite3.Connection) -> int:
    """Bytes the database would occupy after a VACUUM: (page_count - freelist)
    * page_size. Using live pages rather than the file size means space already
    reclaimable from an earlier trim doesn't trigger another one."""
    page = conn.execute("PRAGMA page_size").fetchone()[0]
    pages = conn.execute("PRAGMA page_count").fetchone()[0]
    free = conn.execute("PRAGMA freelist_count").fetchone()[0]
    return int((pages - free) * page)


def _drop_oldest(
    conn: sqlite3.Connection, table: str, col: str, fraction: float
) -> None:
    """Delete the oldest `fraction` of `table` by `col`. Identifiers come from the
    caller's schema literals, never request data — only cutoffs are bound."""
    total = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
    drop = int(total * fraction)
    if drop <= 0:
        return
    row = conn.execute(
        f"SELECT {col} FROM {table} ORDER BY {col} LIMIT 1 OFFSET ?", (drop,)
    ).fetchone()
    if row is None:
        conn.execute(f"DELETE FROM {table}")
    else:
        conn.execute(f"DELETE FROM {table} WHERE {col} < ?", (row[0],))


def trim_to_size(
    conn: sqlite3.Connection,
    tiers: Sequence[Sequence[tuple[str, str]]],
    max_bytes: int,
    *,
    name: str = "database",
) -> int:
    """Drop the oldest rows until the live size fits `max_bytes`; returns the
    bytes reclaimed. A backstop behind time-based retention, not a replacement.

    `tiers` is an ordered sequence of ((table, timestamp_column), ...) groups,
    cheapest-to-lose first: a tier is only touched once the earlier ones can no
    longer free enough. That matters because the bulky per-sample series dwarf
    the compact summaries — trimming both proportionally would sacrifice years
    of coarse trends to reclaim a rounding error. Within a tier the same
    fraction comes off every table, so recent history survives across all of
    them. Current-state tables must not appear at all.
    0 (or a database already under the cap) is a no-op.
    """
    if max_bytes <= 0:
        return 0
    before = db_live_bytes(conn)
    if before <= max_bytes:
        return 0
    target = int(max_bytes * _TRIM_TARGET)
    for tier in tiers:
        # Bite repeatedly at this tier, and only fall through to the next once it
        # is exhausted. One bite is capped at 90%, so a tier that could satisfy
        # the cap on its own always does — later tiers stay whole.
        for _ in range(_TRIM_PASSES):
            live = db_live_bytes(conn)
            if live <= target:
                break
            if not any(
                conn.execute(f"SELECT EXISTS(SELECT 1 FROM {t})").fetchone()[0]
                for t, _ in tier
            ):
                break  # nothing left here — the next tier has to give
            for table, col in tier:
                _drop_oldest(conn, table, col, min(0.9, 1.0 - target / live))
            conn.commit()
            # DELETEs move pages to the freelist, so the live size drops without
            # vacuuming here; the file is reclaimed once, at the end.
        if db_live_bytes(conn) <= target:
            break
    # VACUUM before the checkpoint: in WAL mode it rewrites the database into the
    # WAL, so checkpointing first would leave the shrunk pages unmerged and the
    # main file no smaller.
    conn.execute("VACUUM")
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    after = db_live_bytes(conn)
    logger.warning(
        "%s exceeded its %d-byte cap: dropped the oldest rows (%d -> %d bytes)",
        name,
        max_bytes,
        before,
        after,
    )
    return before - after


def open_versioned(
    conn: sqlite3.Connection,
    *,
    schema: str,
    version: int,
    migrations: tuple[str, ...],
    floor: int = 0,
    name: str = "database",
) -> None:
    """Bring an open SQLite connection to schema `version` (fail closed).

    Versioning is `PRAGMA user_version`. A fresh DB executes `schema` (the
    full current DDL) directly and jumps to `version` — no history replay. An
    existing DB applies the `migrations` deltas (covering versions
    `floor`..`version`), each with its version bump in one explicit
    transaction, so a crash mid-migration rolls both back — never a bumped
    version with a half-applied schema. Edge versions fail closed:

    - newer than `version` → raise (a downgraded binary must not run against
      an unknown schema);
    - older than `floor` → the DB predates the retained delta window: it is
      recreated from `schema` with a warning. Every store here is a disposable
      read-model (SPEC §14), so this costs only history/charts — and it is
      what makes squashing old deltas safe.
    """
    if len(migrations) != version - floor:
        raise ValueError(
            f"{name}: {len(migrations)} migrations cannot cover "
            f"versions {floor}..{version}"
        )
    applied = conn.execute("PRAGMA user_version").fetchone()[0]
    if applied == version:
        return
    if applied > version:
        raise RuntimeError(
            f"{name} is schema v{applied}, but this build knows only "
            f"v{version} — it was created by a newer nc-backup; refusing to open"
        )
    empty = (
        conn.execute(
            "SELECT COUNT(*) FROM sqlite_master "
            "WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
        ).fetchone()[0]
        == 0
    )
    if applied == 0 and empty:
        conn.executescript(
            f"BEGIN;\n{schema};\nPRAGMA user_version = {version};\nCOMMIT;"
        )
        return
    # A non-empty v0 DB predates versioning: adopt it through the deltas when
    # the window still starts at 0, else it's pre-baseline like any other.
    if applied < floor:
        logger.warning(
            "%s is schema v%d, older than the retained migration window "
            "(v%d+) — recreating it (derived data only)",
            name,
            applied,
            floor,
        )
        drops = "".join(
            f'DROP {type_.upper()} IF EXISTS "{obj}";\n'
            for type_, obj in conn.execute(
                "SELECT type, name FROM sqlite_master "
                "WHERE type IN ('table', 'view') AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
        )
        conn.executescript(
            f"BEGIN;\n{drops}{schema};\nPRAGMA user_version = {version};\nCOMMIT;"
        )
        return
    for v in range(applied, version):
        # executescript commits any open tx first and ignores isolation_level,
        # so drive the transaction explicitly here.
        conn.executescript(
            f"BEGIN;\n{migrations[v - floor]};\nPRAGMA user_version = {v + 1};\nCOMMIT;"
        )


# Invariant over _COLUMNS — built once, not per upsert (fires every job transition).
_UPSERT_SQL = upsert_sql("jobs", _COLUMNS, ("id",))


class JobStore:
    def __init__(self, path: pathlib.Path | str) -> None:
        self.path = pathlib.Path(path)
        self._lock = threading.Lock()
        # Holds the configuration, secrets included: its owner's alone.
        prepare_private_db(self.path)
        self._conn = open_db(
            self.path,
            schema=_SCHEMA,
            version=_VERSION,
            migrations=_MIGRATIONS,
            floor=_BASELINE,
            name="history.db",
        )

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ---- configuration -----------------------------------------------------

    def config(self) -> dict[str, Any] | None:
        """The stored configuration: `version`, `doc` (JSON) and `updated_at`."""
        with self._lock:
            row = self._conn.execute("SELECT * FROM config").fetchone()
        return dict(row) if row else None

    def save_config(self, doc: str, export: Callable[[], None] | None = None) -> int:
        """Store `doc` as the next version and return that. `export` runs
        before the commit: when it raises, nothing is stored."""
        with self._lock:
            try:
                version = self._conn.execute(
                    "INSERT INTO config (id, version, doc, updated_at) "
                    "VALUES (1, 1, ?, ?) ON CONFLICT(id) DO UPDATE SET "
                    "version = version + 1, doc = excluded.doc, "
                    "updated_at = excluded.updated_at RETURNING version",
                    (doc, _now()),
                ).fetchone()[0]
                if export is not None:
                    export()
                self._conn.commit()
            except BaseException:
                self._conn.rollback()
                raise
        return version

    def record_audit(
        self,
        actor: str,
        mechanism: str,
        action: str,
        target: str | None = None,
        detail: str | None = None,
    ) -> dict[str, Any]:
        """Append one audit row (who did which mutating action, to what).

        Returns the stored row (incl. its autoincrement `id` and `ts`) so callers
        can broadcast it on the audit event stream.
        """
        ts = _now()
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO audit (ts, actor, mechanism, action, target, detail) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (ts, actor, mechanism, action, target, detail),
            )
            self._conn.commit()
            rowid = cur.lastrowid
        return {
            "id": rowid,
            "ts": ts,
            "actor": actor,
            "mechanism": mechanism,
            "action": action,
            "target": target,
            "detail": detail,
        }

    def list_audit(
        self,
        *,
        actor: str | None = None,
        action: str | None = None,
        category: str | None = None,
        since: str | None = None,
        until: str | None = None,
        limit: int = 100,
        cursor: int | None = None,
    ) -> list[dict[str, Any]]:
        """Audit rows newest-first, filtered by actor/action/category/since/until.
        `cursor` is the id of the last row seen: the rows after it follow.

        `actor` is a case-insensitive substring match (the UI's actor filter
        semantics in both scopes); `action` is exact; `category` matches the
        action's dotted prefix (`config` → `config.*`).
        """
        clauses: list[str] = []
        params: list[Any] = []
        if actor is not None:
            clauses.append("actor LIKE ? ESCAPE '\\'")
            params.append(f"%{escape_like(actor)}%")
        if action is not None:
            clauses.append("action = ?")
            params.append(action)
        if category is not None:
            clauses.append("action LIKE ? ESCAPE '\\'")
            params.append(f"{escape_like(category)}.%")
        if since is not None:
            clauses.append("ts >= ?")
            params.append(since)
        if until is not None:
            clauses.append("ts <= ?")
            params.append(until)
        if cursor is not None:
            clauses.append("id < ?")
            params.append(cursor)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, min(limit, 1000)))
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM audit{where} ORDER BY id DESC LIMIT ?", params
            ).fetchall()
        return [dict(r) for r in rows]

    def upsert_many(self, rows: list[dict[str, Any]]) -> None:
        """Several rows in one transaction: all or none."""
        with self._lock, self._conn:
            self._conn.executemany(
                _UPSERT_SQL, [[row.get(c) for c in _COLUMNS] for row in rows]
            )

    def upsert(
        self, row: dict[str, Any], *, recurring: tuple[str, str] | None = None
    ) -> None:
        values = [row.get(c) for c in _COLUMNS]
        with self._lock, self._conn:
            self._conn.execute(_UPSERT_SQL, values)
            if recurring is not None:
                schedule, due = recurring
                self._conn.execute(
                    "UPDATE recurring SET next_run = ? WHERE uuid = ? AND schedule = ? AND next_run < ?",
                    (due, row["uuid"], schedule, due),
                )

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

    def last_backup(
        self, uuid: str, exclude: str | None = None
    ) -> dict[str, Any] | None:
        """A skipped run or a read-only job cannot establish chain health."""
        with self._lock:
            row = self._conn.execute(
                "SELECT status, chain_intact FROM jobs WHERE uuid=? AND id IS NOT ? "
                "AND kind='backup' AND status IN ('succeeded','failed','cancelled','interrupted') "
                "ORDER BY created_at DESC, id DESC LIMIT 1",
                (uuid, exclude),
            ).fetchone()
        return dict(row) if row else None

    def bump_backup_failure_streak(self, uuid: str) -> int:
        """Increment a VM's consecutive backup-failure counter; return the new value."""
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO vm_alert_state (uuid, consecutive_backup_failures, updated_at)
                VALUES (?, 1, datetime('now'))
                ON CONFLICT(uuid) DO UPDATE SET
                  consecutive_backup_failures = consecutive_backup_failures + 1,
                  updated_at = datetime('now')
                """,
                (uuid,),
            )
            row = self._conn.execute(
                "SELECT consecutive_backup_failures FROM vm_alert_state WHERE uuid = ?",
                (uuid,),
            ).fetchone()
            self._conn.commit()
        return int(row[0])

    def reset_backup_failure_streak(self, uuid: str) -> None:
        """Zero a VM's consecutive backup-failure counter (after a success)."""
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO vm_alert_state (uuid, consecutive_backup_failures, updated_at)
                VALUES (?, 0, datetime('now'))
                ON CONFLICT(uuid) DO UPDATE SET
                  consecutive_backup_failures = 0, updated_at = datetime('now')
                """,
                (uuid,),
            )
            self._conn.commit()

    def recurring(self) -> dict[str, tuple[str, str]]:
        with self._lock:
            rows = self._conn.execute("SELECT uuid, schedule, next_run FROM recurring")
            return {uuid: (schedule, due) for uuid, schedule, due in rows}

    def replace_recurring(self, runs: list[tuple[str, str, str]]) -> None:
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM recurring")
            self._conn.executemany("INSERT INTO recurring VALUES (?, ?, ?)", runs)

    # ---- one-off (future) backups -----------------------------------------

    _ONEOFF_COLUMNS = (
        "id",
        "uuid",
        "cluster",
        "name",
        "level",
        "run_at",
        "status",
        "requested_by",
        "created_at",
        "job_id",
    )

    def add_oneoff(self, *rows: dict[str, Any]) -> None:
        """Insert pending one-off backup requests: all of them or none."""
        cols = self._ONEOFF_COLUMNS
        with self._lock, self._conn:
            self._conn.executemany(
                f"INSERT INTO oneoff_backups ({', '.join(cols)}) "
                f"VALUES ({', '.join('?' * len(cols))})",
                [[row.get(c) for c in cols] for row in rows],
            )

    def list_oneoff(
        self, *, status: str | None = None, limit: int | None = 200
    ) -> list[dict[str, Any]]:
        """One-off rows: pending ones soonest first, then the rest newest first,
        so the limit drops the oldest finished ones. Optionally one status."""
        where = " WHERE status = ?" if status is not None else ""
        params: list[Any] = [status] if status is not None else []
        params.append(-1 if limit is None else max(1, min(limit, 1000)))
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM oneoff_backups{where} ORDER BY status = 'pending' DESC, "
                "CASE WHEN status = 'pending' THEN run_at END ASC, run_at DESC LIMIT ?",
                params,
            ).fetchall()
        return [dict(r) for r in rows]

    def get_oneoff(self, oneoff_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM oneoff_backups WHERE id = ?", (oneoff_id,)
            ).fetchone()
        return dict(row) if row else None

    def claim_oneoff(self, oneoff_id: str) -> bool:
        """Atomically move a pending one-off to 'firing'; True iff we won the claim.

        The conditional UPDATE is the guard against a double-fire (e.g. a config
        reload re-registering a trigger that is already firing)."""
        with self._lock:
            cur = self._conn.execute(
                "UPDATE oneoff_backups SET status = 'firing', job_id = lower(hex(randomblob(6))) "
                "WHERE id = ? AND status = 'pending'",
                (oneoff_id,),
            )
            self._conn.commit()
            return cur.rowcount == 1

    def set_oneoff_status(
        self, oneoff_id: str, status: str, *, job_id: str | None = None
    ) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE oneoff_backups SET status = ?, job_id = ? WHERE id = ?",
                (status, job_id, oneoff_id),
            )
            self._conn.commit()

    def cancel_oneoff(self, oneoff_id: str) -> bool:
        """Cancel a still-pending one-off; True iff it was pending (else no-op)."""
        with self._lock:
            cur = self._conn.execute(
                "UPDATE oneoff_backups SET status = 'cancelled' "
                "WHERE id = ? AND status = 'pending'",
                (oneoff_id,),
            )
            self._conn.commit()
            return cur.rowcount == 1

    def counts_by_status(self) -> list[dict[str, Any]]:
        """Job counts grouped by (kind, status) — cheap aggregate for metrics."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT kind, status, COUNT(*) AS count FROM jobs GROUP BY kind, status"
            ).fetchall()
        return [dict(r) for r in rows]

    def vm_success_rates(
        self, kind: str = "backup", window: int = 20, uuid: str | None = None
    ) -> list[dict[str, Any]]:
        """Per-VM success ratio over each VM's last `window` terminal jobs.

        `skipped` is a clean no-op (threshold / already-busy), not an outcome —
        excluded, as are non-terminal rows. `uuid` narrows to one VM.
        """
        uuid_clause, params = ("AND uuid = ?", [uuid]) if uuid else ("", [])
        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT uuid, COUNT(*) AS total,
                       SUM(status = 'succeeded') AS succeeded
                FROM (
                  SELECT uuid, status,
                         ROW_NUMBER() OVER (
                           PARTITION BY uuid ORDER BY created_at DESC, id DESC
                         ) AS rn
                  FROM jobs
                  WHERE kind = ? AND status IN
                        ('succeeded', 'failed', 'cancelled', 'interrupted')
                        {uuid_clause}
                )
                WHERE rn <= ? GROUP BY uuid ORDER BY uuid
                """,
                (kind, *params, window),
            ).fetchall()
        return [
            {
                "uuid": r["uuid"],
                "total": r["total"],
                "succeeded": r["succeeded"],
                "success_ratio": (r["succeeded"] / r["total"] if r["total"] else None),
            }
            for r in rows
        ]

    def success_series(
        self,
        kind: str = "backup",
        *,
        since: str | None = None,
        bucket: int = 86400,
    ) -> list[dict[str, Any]]:
        """Terminal-job success counts in fixed-width time buckets (newest last).

        Each bucket is `bucket` seconds wide, labeled by its start (epoch → ISO
        UTC in the caller). Feeds the dashboard success-rate trend. `skipped`
        and non-terminal rows are excluded (same rule as `vm_success_rates`).
        """
        bucket = max(1, bucket)
        clauses = [
            "kind = ?",
            "status IN ('succeeded', 'failed', 'cancelled', 'interrupted')",
        ]
        params: list[Any] = [bucket, bucket, kind]
        if since is not None:
            clauses.append("created_at >= ?")
            params.append(since)
        where = " AND ".join(clauses)
        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT CAST(strftime('%s', created_at) AS INTEGER) / ? * ?
                         AS bucket_epoch,
                       COUNT(*) AS total,
                       SUM(status = 'succeeded') AS succeeded
                FROM jobs WHERE {where}
                GROUP BY bucket_epoch ORDER BY bucket_epoch
                """,
                params,
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            if r["bucket_epoch"] is None:  # unparseable created_at
                continue
            ts = datetime.datetime.fromtimestamp(
                r["bucket_epoch"], tz=datetime.UTC
            ).isoformat()
            out.append(
                {"ts": ts, "total": r["total"], "succeeded": r["succeeded"] or 0}
            )
        return out

    def queue_wait_seconds(
        self, kind: str = "backup", limit: int = 100
    ) -> dict[str, float] | None:
        """Average/max queue wait (created→started) over the last `limit` runs."""
        with self._lock:
            row = self._conn.execute(
                """
                SELECT AVG(w) AS avg_wait, MAX(w) AS max_wait FROM (
                  SELECT (julianday(started_at) - julianday(created_at)) * 86400.0
                         AS w
                  FROM jobs
                  WHERE kind = ? AND started_at IS NOT NULL
                  ORDER BY created_at DESC, id DESC LIMIT ?
                )
                """,
                (kind, limit),
            ).fetchone()
        if row is None or row["avg_wait"] is None:
            return None
        return {
            "avg_seconds": max(0.0, row["avg_wait"]),
            "max_seconds": max(0.0, row["max_wait"]),
        }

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
            # Terminal one-offs age out with history; pending ones (a future
            # request) are always kept regardless of when they were created.
            self._conn.execute(
                "DELETE FROM oneoff_backups WHERE created_at < ? "
                "AND status IN ('fired', 'cancelled', 'missed', 'skipped')",
                (before_ts,),
            )
            self._conn.commit()
        return ids

    def recover_orphans(self) -> int:
        """Mark jobs left active by a previous (crashed) process as interrupted.
        A backup still queued had not started: it stays, to be taken up again
        (`queued_backups`)."""
        placeholders = ", ".join("?" * len(_ACTIVE))
        with self._lock, self._conn:
            # Claims reserve the backup id before submission. Only retry
            # when no job was persisted. Legacy claims have no such proof.
            self._conn.execute(
                "UPDATE oneoff_backups SET status = CASE "
                "WHEN job_id IS NULL THEN 'missed' "
                "WHEN job_id IN (SELECT id FROM jobs WHERE status = 'skipped') "
                "THEN 'skipped' "
                "WHEN job_id IN (SELECT id FROM jobs) THEN 'fired' "
                "ELSE 'pending' END WHERE status = 'firing'"
            )
            self._conn.execute(
                "UPDATE oneoff_backups SET job_id = NULL "
                "WHERE status = 'pending' AND job_id IS NOT NULL"
            )
            cur = self._conn.execute(
                f"UPDATE jobs SET status = 'interrupted', ended_at = ? "
                f"WHERE status IN ({placeholders}) "
                "AND NOT (status = 'queued' AND kind = 'backup')",
                (_now(), *_ACTIVE),
            )
            return cur.rowcount

    def queued_backups(self) -> list[dict[str, Any]]:
        """The backups still queued, oldest first."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM jobs WHERE status = 'queued' AND kind = 'backup' "
                "ORDER BY created_at, id"
            ).fetchall()
        return [dict(row) for row in rows]
