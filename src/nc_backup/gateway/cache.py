"""Fleet aggregation cache for the gateway (SQLite).

A read-through mirror of each backup server's disposable read-models
(`history.db` jobs + audit, `metrics.db` rollups), keyed by `server_id`, so the
gateway can serve cross-server "all servers" views from one local query — fast,
correctly paginated, and still renderable when a backend is unreachable.

Not a source of truth: every row is copied from a server whose own DB is itself
a read-model (SPEC §14). Losing this DB costs only history/aggregate speed until
the next reconcile — nothing here is authoritative. Kept in its own file (not
`gateway.db`) so it can be wiped and rebuilt without dropping OAuth sessions,
and so its high-churn ingest never contends with the auth write path.

Raw per-job `resource_samples` are deliberately NOT mirrored (bulky, only viewed
per-job) — fetch those from the origin on demand.
"""

from __future__ import annotations

import datetime
import json
import pathlib
import sqlite3
import threading
from collections.abc import Iterable, Sequence
from typing import Any

from ..store import open_versioned

# Mirrored columns per table, origin order + a leading `server_id`. Kept as
# tuples so upsert SQL is built once and rows map positionally.
_JOB_COLS = (
    "server_id",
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
    "error",
    "exit_code",
    "commands",
    "requested_by",
    "chain_intact",
)
_SUMMARY_COLS = (
    "server_id",
    "job_id",
    "uuid",
    "repository",
    "level",
    "ts",
    "duration_seconds",
    "fstype",
    "block_io",
    "net_in_bytes",
    "net_out_bytes",
    "disk_read_bytes",
    "disk_write_bytes",
    "avg_disk_write_bps",
    "peak_disk_write_bps",
    "avg_net_bps",
    "peak_net_bps",
    "kind",
    "logical_bytes",
    "stored_bytes",
    "compression_ratio",
    "verify_seconds",
)
_CHAIN_COLS = (
    "server_id",
    "repository",
    "uuid",
    "rotation",
    "chain",
    "mtime",
    "size_bytes",
    "points",
    "restore_points",
    "disks",
    "modified",
    "logical_bytes",
    "stored_bytes",
    "compression_ratio",
    "computed_at",
)
_VM_STATE_COLS = (
    "server_id",
    "uuid",
    "cluster",
    "name",
    "hypervisor",
    "state",
    "discovered_at",
    "last_backup_at",
    "last_backup_status",
    "last_backup_level",
    "last_backup_job_id",
    "last_verify_at",
    "last_verify_status",
    "last_verify_job_id",
    "last_restore_at",
    "last_restore_status",
    "last_restore_level",
    "last_restore_job_id",
    "last_mount_at",
    "last_mount_status",
    "last_mount_job_id",
)
# Origin audit rows carry an autoincrement `id`; mirror it as `remote_id` so the
# (server, row) identity is stable and re-ingest is idempotent.
_AUDIT_COLS = (
    "server_id",
    "remote_id",
    "ts",
    "actor",
    "mechanism",
    "action",
    "target",
    "detail",
)
_RECURRING_COLS = (
    "server_id",
    "uuid",
    "cluster",
    "name",
    "schedule",
    "type",
    "next_run",
)
_ONEOFF_COLS = (
    "server_id",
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

_SCHEMA = """
    CREATE TABLE IF NOT EXISTS jobs (
      server_id TEXT NOT NULL,
      id TEXT NOT NULL,
      uuid TEXT, cluster TEXT, hypervisor TEXT, kind TEXT, level TEXT,
      status TEXT, created_at TEXT, started_at TEXT, ended_at TEXT, error TEXT,
      exit_code INTEGER, commands TEXT, requested_by TEXT, chain_intact INTEGER,
      PRIMARY KEY (server_id, id)
    );
    CREATE INDEX IF NOT EXISTS idx_jobs_created ON jobs(created_at);
    CREATE INDEX IF NOT EXISTS idx_jobs_uuid ON jobs(server_id, uuid);

    CREATE TABLE IF NOT EXISTS backup_summary (
      server_id TEXT NOT NULL,
      job_id TEXT NOT NULL,
      uuid TEXT, repository TEXT, level TEXT, ts TEXT,
      duration_seconds REAL, fstype TEXT, block_io INTEGER,
      net_in_bytes INTEGER, net_out_bytes INTEGER,
      disk_read_bytes INTEGER, disk_write_bytes INTEGER,
      avg_disk_write_bps REAL, peak_disk_write_bps REAL,
      avg_net_bps REAL, peak_net_bps REAL, kind TEXT,
      logical_bytes INTEGER, stored_bytes INTEGER, compression_ratio REAL,
      verify_seconds REAL,
      PRIMARY KEY (server_id, job_id)
    );
    CREATE INDEX IF NOT EXISTS idx_summary_ts ON backup_summary(ts);
    CREATE INDEX IF NOT EXISTS idx_summary_uuid ON backup_summary(server_id, uuid);

    CREATE TABLE IF NOT EXISTS chain_stats (
      server_id TEXT NOT NULL,
      repository TEXT NOT NULL,
      uuid TEXT NOT NULL,
      rotation TEXT NOT NULL,
      chain TEXT NOT NULL,
      mtime REAL, size_bytes INTEGER, points INTEGER,
      restore_points TEXT, disks TEXT, modified TEXT,
      logical_bytes INTEGER, stored_bytes INTEGER, compression_ratio REAL,
      computed_at TEXT,
      PRIMARY KEY (server_id, repository, uuid, rotation, chain)
    );
    CREATE INDEX IF NOT EXISTS idx_chain_uuid ON chain_stats(server_id, uuid);

    CREATE TABLE IF NOT EXISTS vm_state (
      server_id TEXT NOT NULL,
      uuid TEXT NOT NULL,
      cluster TEXT, name TEXT, hypervisor TEXT, state TEXT, discovered_at TEXT,
      last_backup_at TEXT, last_backup_status TEXT, last_backup_level TEXT,
      last_backup_job_id TEXT,
      last_verify_at TEXT, last_verify_status TEXT, last_verify_job_id TEXT,
      last_restore_at TEXT, last_restore_status TEXT, last_restore_level TEXT,
      last_restore_job_id TEXT,
      last_mount_at TEXT, last_mount_status TEXT, last_mount_job_id TEXT,
      PRIMARY KEY (server_id, uuid)
    );

    CREATE TABLE IF NOT EXISTS audit (
      server_id TEXT NOT NULL,
      remote_id INTEGER NOT NULL,
      ts TEXT NOT NULL, actor TEXT, mechanism TEXT, action TEXT,
      target TEXT, detail TEXT,
      PRIMARY KEY (server_id, remote_id)
    );
    CREATE INDEX IF NOT EXISTS idx_audit_ts ON audit(ts);

    -- Per-server, per-stream reconcile bookkeeping: the keyset cursor last
    -- ingested and when the server was last successfully reconciled (drives the
    -- UI "live / cached · as of …" freshness badge).
    CREATE TABLE IF NOT EXISTS sync_state (
      server_id TEXT NOT NULL,
      stream TEXT NOT NULL,          -- jobs | backup_summary | chain_stats | vm_state | audit | schedules
      cursor TEXT,
      reconciled_at TEXT,
      PRIMARY KEY (server_id, stream)
    );

    -- Snapshot mirror of each server's /schedules read-model. Rows vanish at
    -- the origin (schedule removed, one-off pruned), so each reconcile replaces
    -- the server's rows whole rather than upserting.
    CREATE TABLE IF NOT EXISTS schedule_recurring (
      server_id TEXT NOT NULL,
      uuid TEXT NOT NULL,
      cluster TEXT, name TEXT, schedule TEXT, type TEXT, next_run TEXT,
      PRIMARY KEY (server_id, uuid)
    );
    CREATE TABLE IF NOT EXISTS schedule_oneoff (
      server_id TEXT NOT NULL,
      id TEXT NOT NULL,
      uuid TEXT, cluster TEXT, name TEXT, level TEXT, run_at TEXT,
      status TEXT, requested_by TEXT, created_at TEXT, job_id TEXT,
      PRIMARY KEY (server_id, id)
    );
"""
_MIGRATION_V2 = """
    CREATE TABLE IF NOT EXISTS schedule_recurring (
      server_id TEXT NOT NULL,
      uuid TEXT NOT NULL,
      cluster TEXT, name TEXT, schedule TEXT, type TEXT, next_run TEXT,
      PRIMARY KEY (server_id, uuid)
    );
    CREATE TABLE IF NOT EXISTS schedule_oneoff (
      server_id TEXT NOT NULL,
      id TEXT NOT NULL,
      uuid TEXT, cluster TEXT, name TEXT, level TEXT, run_at TEXT,
      status TEXT, requested_by TEXT, created_at TEXT, job_id TEXT,
      PRIMARY KEY (server_id, id)
    );
"""
_VERSION = 2
_BASELINE = 0
# A fresh DB runs _SCHEMA; deltas adopt pre-existing files (v1 → +schedules).
_MIGRATIONS: tuple[str, ...] = (_SCHEMA, _MIGRATION_V2)


def _now() -> str:
    return datetime.datetime.now(datetime.UTC).isoformat()


def _escape_like(value: str) -> str:
    """Escape LIKE wildcards so user input matches literally (ESCAPE '\\')."""
    return value.replace("\\", "\\\\").replace("%", r"\%").replace("_", r"\_")


def _iso_to_epoch(s: str | None) -> float | None:
    """Parse an ISO timestamp to a UTC epoch; naive values are treated as UTC."""
    if not s:
        return None
    try:
        dt = datetime.datetime.fromisoformat(str(s))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.UTC)
    return dt.timestamp()


def _epoch_to_iso(epoch: float) -> str:
    return datetime.datetime.fromtimestamp(epoch, datetime.UTC).isoformat()


def _bind(value: Any) -> Any:
    """Coerce a value for SQLite binding.

    SQLite can't bind a list/dict. The columns that receive them from the origin
    API are declared TEXT and hold JSON (chain_stats.restore_points/disks,
    jobs.commands, …), so serialize defensively; scalars pass through unchanged.
    """
    if isinstance(value, (list, dict)):
        return json.dumps(value)
    return value


def _upsert_sql(table: str, cols: Sequence[str], pk: Sequence[str]) -> str:
    """Build an idempotent INSERT … ON CONFLICT upsert over `cols` (pk = key)."""
    placeholders = ", ".join("?" * len(cols))
    non_pk = [c for c in cols if c not in pk]
    base = f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({placeholders})"
    if non_pk:  # mutable rows (jobs, summaries, chain/vm state) refresh in place
        sets = ", ".join(f"{c}=excluded.{c}" for c in non_pk)
        return f"{base} ON CONFLICT({', '.join(pk)}) DO UPDATE SET {sets}"
    return f"{base} ON CONFLICT({', '.join(pk)}) DO NOTHING"  # append-only (audit)


_JOB_UPSERT = _upsert_sql("jobs", _JOB_COLS, ("server_id", "id"))
_SUMMARY_UPSERT = _upsert_sql("backup_summary", _SUMMARY_COLS, ("server_id", "job_id"))
_CHAIN_UPSERT = _upsert_sql(
    "chain_stats", _CHAIN_COLS, ("server_id", "repository", "uuid", "rotation", "chain")
)
_VM_STATE_UPSERT = _upsert_sql("vm_state", _VM_STATE_COLS, ("server_id", "uuid"))
_AUDIT_UPSERT = _upsert_sql("audit", _AUDIT_COLS, ("server_id", "remote_id"))
# Schedules are replaced whole per server (see _SCHEMA), so plain INSERTs.
_RECURRING_INSERT = (
    f"INSERT INTO schedule_recurring ({', '.join(_RECURRING_COLS)}) "
    f"VALUES ({', '.join('?' * len(_RECURRING_COLS))})"
)
_ONEOFF_INSERT = (
    f"INSERT INTO schedule_oneoff ({', '.join(_ONEOFF_COLS)}) "
    f"VALUES ({', '.join('?' * len(_ONEOFF_COLS))})"
)


class FleetCache:
    """SQLite mirror of every backup server's read-models, keyed by server_id."""

    def __init__(self, path: pathlib.Path | str) -> None:
        self.path = pathlib.Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        with self._lock:
            open_versioned(
                self._conn,
                schema=_SCHEMA,
                version=_VERSION,
                migrations=_MIGRATIONS,
                floor=_BASELINE,
                name="fleet-cache.db",
            )

    # -- ingest -------------------------------------------------------------

    def _upsert(
        self, sql: str, cols: Sequence[str], server_id: str, rows: Iterable[dict]
    ) -> int:
        """Upsert `rows` (origin-shaped dicts) for one server. Returns row count.

        `server_id` is injected, never taken from the row; the origin audit `id`
        maps to `remote_id`. Missing columns default to NULL.
        """
        params = []
        for r in rows:
            src = {**r, "server_id": server_id}
            if "remote_id" in cols and "remote_id" not in src:
                src["remote_id"] = r.get("id")
            params.append(tuple(_bind(src.get(c)) for c in cols))
        if not params:
            return 0
        with self._lock:
            self._conn.executemany(sql, params)
            self._conn.commit()
        return len(params)

    def upsert_jobs(self, server_id: str, rows: Iterable[dict]) -> int:
        return self._upsert(_JOB_UPSERT, _JOB_COLS, server_id, rows)

    def upsert_backup_summaries(self, server_id: str, rows: Iterable[dict]) -> int:
        return self._upsert(_SUMMARY_UPSERT, _SUMMARY_COLS, server_id, rows)

    def upsert_chain_stats(self, server_id: str, rows: Iterable[dict]) -> int:
        return self._upsert(_CHAIN_UPSERT, _CHAIN_COLS, server_id, rows)

    def upsert_vm_states(self, server_id: str, rows: Iterable[dict]) -> int:
        return self._upsert(_VM_STATE_UPSERT, _VM_STATE_COLS, server_id, rows)

    def upsert_audit(self, server_id: str, rows: Iterable[dict]) -> int:
        return self._upsert(_AUDIT_UPSERT, _AUDIT_COLS, server_id, rows)

    def replace_schedules(
        self, server_id: str, recurring: Iterable[dict], oneoff: Iterable[dict]
    ) -> None:
        """Replace one server's schedules snapshot whole, in one transaction —
        origin rows can vanish (schedule removed, one-off pruned), so an upsert
        would leave stale rows behind."""

        def _params(rows: Iterable[dict], cols: Sequence[str]) -> list[tuple]:
            return [
                tuple(_bind({**r, "server_id": server_id}.get(c)) for c in cols)
                for r in rows
            ]

        rec = _params(recurring, _RECURRING_COLS)
        one = _params(oneoff, _ONEOFF_COLS)
        with self._lock:
            self._conn.execute(
                "DELETE FROM schedule_recurring WHERE server_id=?", (server_id,)
            )
            self._conn.execute(
                "DELETE FROM schedule_oneoff WHERE server_id=?", (server_id,)
            )
            if rec:
                self._conn.executemany(_RECURRING_INSERT, rec)
            if one:
                self._conn.executemany(_ONEOFF_INSERT, one)
            self._conn.commit()

    # -- reconcile bookkeeping ---------------------------------------------

    def get_cursor(self, server_id: str, stream: str) -> str | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT cursor FROM sync_state WHERE server_id=? AND stream=?",
                (server_id, stream),
            ).fetchone()
        return row["cursor"] if row else None

    def mark_reconciled(self, server_id: str, stream: str, cursor: str | None) -> None:
        """Record the latest keyset cursor + reconcile time for a server/stream."""
        with self._lock:
            self._conn.execute(
                "INSERT INTO sync_state (server_id, stream, cursor, reconciled_at) "
                "VALUES (?, ?, ?, ?) ON CONFLICT(server_id, stream) DO UPDATE SET "
                "cursor=excluded.cursor, reconciled_at=excluded.reconciled_at",
                (server_id, stream, cursor, _now()),
            )
            self._conn.commit()

    def reconciled_at(self, server_id: str) -> str | None:
        """Oldest per-stream reconcile time for a server (its overall freshness)."""
        with self._lock:
            row = self._conn.execute(
                "SELECT MIN(reconciled_at) AS at FROM sync_state WHERE server_id=?",
                (server_id,),
            ).fetchone()
        return row["at"] if row and row["at"] else None

    def stream_reconciled(self, server_id: str) -> dict[str, str]:
        """Per-stream last-reconcile times for a server (drives the freshness badge)."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT stream, reconciled_at FROM sync_state "
                "WHERE server_id=? AND reconciled_at IS NOT NULL",
                (server_id,),
            ).fetchall()
        return {r["stream"]: r["reconciled_at"] for r in rows}

    # -- reads (aggregate, cross-server) -----------------------------------

    @staticmethod
    def _server_filter(servers: Sequence[str] | None) -> tuple[str, list[Any]]:
        if not servers:
            return "", []
        marks = ", ".join("?" * len(servers))
        return f" AND server_id IN ({marks})", list(servers)

    def list_jobs(
        self,
        *,
        servers: Sequence[str] | None = None,
        kind: str | None = None,
        status: str | None = None,
        limit: int = 100,
        cursor: str | None = None,
    ) -> list[dict[str, Any]]:
        """Newest-first jobs across servers, keyset-paginated.

        Cursor is opaque `created_at|server_id|id`; pass the last row's to page.
        Sort is stable on that triple so pagination never repeats or skips rows.
        """
        limit = max(1, min(limit, 1000))
        where = "WHERE 1=1"
        params: list[Any] = []
        sf, sp = self._server_filter(servers)
        where += sf
        params += sp
        if kind:
            where += " AND kind=?"
            params.append(kind)
        if status:
            where += " AND status=?"
            params.append(status)
        if cursor:
            try:
                c_created, c_srv, c_id = cursor.split("|", 2)
            except ValueError:
                raise ValueError("bad cursor") from None
            where += " AND (created_at, server_id, id) < (?, ?, ?)"  # row-value keyset
            params += [c_created, c_srv, c_id]
        params.append(limit)
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM jobs {where} "
                "ORDER BY created_at DESC, server_id DESC, id DESC LIMIT ?",
                params,
            ).fetchall()
        return [dict(r) for r in rows]

    def recent_audit(
        self,
        *,
        servers: Sequence[str] | None = None,
        actions: Sequence[str] | None = None,
        actor: str | None = None,
        category: str | None = None,
        since: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """Audit rows newest-first, filtered like the backend's own /audit.

        `actor` is a case-insensitive substring, `actions` an exact set,
        `category` the action's dotted prefix — so the same filters give the
        same answer whichever scope the UI is in."""
        limit = max(1, min(limit, 1000))
        where = "WHERE 1=1"
        params: list[Any] = []
        sf, sp = self._server_filter(servers)
        where += sf
        params += sp
        if actions:
            marks = ", ".join("?" * len(actions))
            where += f" AND action IN ({marks})"
            params += list(actions)
        if actor:
            where += " AND actor LIKE ? ESCAPE '\\'"
            params.append(f"%{_escape_like(actor)}%")
        if category:
            where += " AND action LIKE ? ESCAPE '\\'"
            params.append(f"{_escape_like(category)}.%")
        if since:
            where += " AND ts >= ?"
            params.append(since)
        params.append(limit)
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM audit {where} ORDER BY ts DESC LIMIT ?", params
            ).fetchall()
        return [dict(r) for r in rows]

    def vm_states(
        self, *, servers: Sequence[str] | None = None
    ) -> list[dict[str, Any]]:
        where = "WHERE 1=1"
        params: list[Any] = []
        sf, sp = self._server_filter(servers)
        where += sf
        params += sp
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM vm_state {where} ORDER BY server_id, name", params
            ).fetchall()
        return [dict(r) for r in rows]

    def schedules(
        self, *, servers: Sequence[str] | None = None
    ) -> dict[str, list[dict[str, Any]]]:
        """Recurring + one-off schedules across servers (rows carry server_id)."""
        sf, sp = self._server_filter(servers)
        where = "WHERE 1=1" + sf
        with self._lock:
            rec = self._conn.execute(
                f"SELECT * FROM schedule_recurring {where} ORDER BY server_id, name",
                sp,
            ).fetchall()
            one = self._conn.execute(
                f"SELECT * FROM schedule_oneoff {where} ORDER BY run_at DESC", sp
            ).fetchall()
        return {
            "recurring": [dict(r) for r in rec],
            "oneoff": [dict(r) for r in one],
        }

    def backup_summaries(
        self,
        *,
        servers: Sequence[str] | None = None,
        kind: str | None = None,
        since: str | None = None,
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        """Backup-performance samples across servers, newest-first. Each row
        carries `server_id` so the UI can split one series per server."""
        limit = max(1, min(limit, 5000))
        where = "WHERE 1=1"
        params: list[Any] = []
        sf, sp = self._server_filter(servers)
        where += sf
        params += sp
        if kind:
            where += " AND kind=?"
            params.append(kind)
        if since:
            where += " AND ts >= ?"
            params.append(since)
        params.append(limit)
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM backup_summary {where} ORDER BY ts DESC LIMIT ?", params
            ).fetchall()
        return [dict(r) for r in rows]

    def backup_success_series(
        self,
        *,
        servers: Sequence[str] | None = None,
        since: str | None = None,
        bucket: int = 86400,
    ) -> list[dict[str, Any]]:
        """Per-server backup success counts bucketed over time (from `jobs`).

        Returns [{server_id, ts, total, succeeded}] with `ts` the bucket start
        (ISO, UTC). Bucketed in Python so ISO parsing is robust across formats.
        """
        bucket = max(3600, min(bucket, 604800))
        where = "WHERE kind='backup'"
        params: list[Any] = []
        sf, sp = self._server_filter(servers)
        where += sf
        params += sp
        if since:
            where += " AND created_at >= ?"
            params.append(since)
        with self._lock:
            rows = self._conn.execute(
                f"SELECT server_id, created_at, status FROM jobs {where}", params
            ).fetchall()
        agg: dict[tuple[str, int], dict[str, int]] = {}
        for r in rows:
            epoch = _iso_to_epoch(r["created_at"])
            if epoch is None:
                continue
            b = (int(epoch) // bucket) * bucket
            d = agg.setdefault((r["server_id"], b), {"total": 0, "succeeded": 0})
            d["total"] += 1
            if r["status"] == "succeeded":
                d["succeeded"] += 1
        out = []
        for (server_id, b), d in sorted(agg.items()):
            out.append(
                {
                    "server_id": server_id,
                    "ts": _epoch_to_iso(b),
                    "total": d["total"],
                    "succeeded": d["succeeded"],
                }
            )
        return out

    # -- maintenance --------------------------------------------------------

    def purge_server(self, server_id: str) -> None:
        """Drop every cached row for a server (call when it's removed from config)."""
        with self._lock:
            for table in (
                "jobs",
                "backup_summary",
                "chain_stats",
                "vm_state",
                "audit",
                "schedule_recurring",
                "schedule_oneoff",
                "sync_state",
            ):
                self._conn.execute(
                    f"DELETE FROM {table} WHERE server_id=?", (server_id,)
                )
            self._conn.commit()

    def prune_before(self, cutoff_iso: str) -> None:
        """Drop time-series/history rows older than `cutoff_iso` (own retention).

        vm_state/chain_stats/schedules are current-state, not history — kept.
        """
        with self._lock:
            self._conn.execute("DELETE FROM jobs WHERE created_at < ?", (cutoff_iso,))
            self._conn.execute("DELETE FROM backup_summary WHERE ts < ?", (cutoff_iso,))
            self._conn.execute("DELETE FROM audit WHERE ts < ?", (cutoff_iso,))
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()
