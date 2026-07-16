"""Derived metrics store (SQLite, stdlib `sqlite3`).

Trends + a per-VM read-model, all rebuildable — never the source of truth (the
filesystem + YAML are). Lives at `{state_dir}/metrics.db`, recreated empty if
absent; losing it costs only charts and the last-known discovery/last-backup
cache. Same engine conventions as `store.JobStore` (WAL, single locked
connection, `PRAGMA user_version` migration runner).

Tables:
- `vm_state`      — one row per VM: last-known discovery + last-backup.
- `repository_samples` — per-VM and per-repository usage over time (change-deduped).
- `resource_samples`   — per-job `/proc`-sourced disk/socket byte counters (fine series).
- `backup_summary`     — one coarse aggregate per finished backup.
"""

from __future__ import annotations

import datetime
import pathlib
import sqlite3
import threading
from typing import Any

# Ordered schema migrations (see store.py for the pattern). Append-only.
_MIGRATIONS: tuple[str, ...] = (
    # 1 — initial tables.
    """
    CREATE TABLE IF NOT EXISTS vm_state (
      uuid TEXT PRIMARY KEY,
      cluster TEXT, name TEXT, hypervisor TEXT, state TEXT, discovered_at TEXT,
      last_backup_at TEXT, last_backup_status TEXT, last_backup_level TEXT,
      last_backup_job_id TEXT
    );

    CREATE TABLE IF NOT EXISTS repository_samples (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      ts TEXT NOT NULL,
      repository TEXT NOT NULL,
      uuid TEXT,                 -- NULL = repository-total row
      name TEXT, cluster TEXT,   -- per-VM rows (display), NULL on repo-total
      used_bytes INTEGER NOT NULL,
      total_bytes INTEGER, free_bytes INTEGER,   -- repo-total rows only
      chains INTEGER, points INTEGER, newest TEXT, orphan INTEGER  -- per-VM rows
    );
    CREATE INDEX IF NOT EXISTS idx_repo_uuid_ts ON repository_samples(uuid, ts);
    CREATE INDEX IF NOT EXISTS idx_repo_repo_ts ON repository_samples(repository, ts);
    CREATE INDEX IF NOT EXISTS idx_repo_ts ON repository_samples(ts);

    CREATE TABLE IF NOT EXISTS resource_samples (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      ts TEXT NOT NULL,
      job_id TEXT NOT NULL,
      uuid TEXT,
      kind TEXT,
      rchar INTEGER, wchar INTEGER, read_bytes INTEGER, write_bytes INTEGER,
      sock_rx INTEGER, sock_tx INTEGER
    );
    CREATE INDEX IF NOT EXISTS idx_res_job_ts ON resource_samples(job_id, ts);
    CREATE INDEX IF NOT EXISTS idx_res_ts ON resource_samples(ts);

    CREATE TABLE IF NOT EXISTS backup_summary (
      job_id TEXT PRIMARY KEY,
      uuid TEXT, repository TEXT, level TEXT, ts TEXT NOT NULL,
      duration_seconds REAL, fstype TEXT, block_io INTEGER,
      net_in_bytes INTEGER, net_out_bytes INTEGER,
      disk_read_bytes INTEGER, disk_write_bytes INTEGER,
      avg_disk_write_bps REAL, peak_disk_write_bps REAL,
      avg_net_bps REAL, peak_net_bps REAL
    );
    CREATE INDEX IF NOT EXISTS idx_summary_uuid_ts ON backup_summary(uuid, ts);
    CREATE INDEX IF NOT EXISTS idx_summary_ts ON backup_summary(ts);
    """,
    # 2 — per-process CPU/memory on the fine series + host-wide load series.
    """
    ALTER TABLE resource_samples ADD COLUMN cpu_seconds REAL;
    ALTER TABLE resource_samples ADD COLUMN rss_bytes INTEGER;

    CREATE TABLE IF NOT EXISTS host_samples (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      ts TEXT NOT NULL,
      cpu_percent REAL,
      mem_used_bytes INTEGER,
      mem_total_bytes INTEGER
    );
    CREATE INDEX IF NOT EXISTS idx_host_ts ON host_samples(ts);
    """,
)

# Discovery columns owned by the discovery writer; last-backup columns owned by
# the job writer. Kept disjoint so neither upsert clobbers the other's data.
_DISCOVERY_COLS = ("cluster", "name", "hypervisor", "state", "discovered_at")
_LAST_BACKUP_COLS = (
    "last_backup_at", "last_backup_status", "last_backup_level", "last_backup_job_id",
)

_REPO_SAMPLE_COLS = (
    "ts", "repository", "uuid", "name", "cluster", "used_bytes",
    "total_bytes", "free_bytes", "chains", "points", "newest", "orphan",
)
_RESOURCE_COLS = (
    "ts", "job_id", "uuid", "kind",
    "rchar", "wchar", "read_bytes", "write_bytes", "sock_rx", "sock_tx",
    "cpu_seconds", "rss_bytes",
)
_HOST_COLS = ("ts", "cpu_percent", "mem_used_bytes", "mem_total_bytes")
_SUMMARY_COLS = (
    "job_id", "uuid", "repository", "level", "ts", "duration_seconds",
    "fstype", "block_io", "net_in_bytes", "net_out_bytes",
    "disk_read_bytes", "disk_write_bytes", "avg_disk_write_bps",
    "peak_disk_write_bps", "avg_net_bps", "peak_net_bps",
)

_MAX_SERIES = 5000  # cap any single series query


def _now() -> str:
    return datetime.datetime.now(datetime.UTC).isoformat()


class MetricsStore:
    def __init__(self, path: pathlib.Path | str) -> None:
        self.path = pathlib.Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._migrate()

    def _migrate(self) -> None:
        with self._lock:
            applied = self._conn.execute("PRAGMA user_version").fetchone()[0]
            for version in range(applied, len(_MIGRATIONS)):
                self._conn.executescript(
                    "BEGIN;\n"
                    f"{_MIGRATIONS[version]};\n"
                    f"PRAGMA user_version = {version + 1};\n"
                    "COMMIT;"
                )

    # ---- vm_state ----------------------------------------------------------

    def upsert_discovery(self, rows: list[dict[str, Any]]) -> None:
        """Upsert discovery columns for each row (keyed by uuid).

        Only the discovery columns are written; a row's last-backup columns are
        preserved on conflict. Absent VMs are represented by the caller passing
        a row with state='absent'.
        """
        cols = ("uuid", *_DISCOVERY_COLS)
        sql = (
            f"INSERT INTO vm_state ({', '.join(cols)}) "
            f"VALUES ({', '.join('?' * len(cols))}) "
            "ON CONFLICT(uuid) DO UPDATE SET "
            + ", ".join(f"{c}=excluded.{c}" for c in _DISCOVERY_COLS)
        )
        with self._lock:
            self._conn.executemany(sql, [[r.get(c) for c in cols] for r in rows])
            self._conn.commit()

    def upsert_last_backup(self, row: dict[str, Any]) -> None:
        """Upsert last-backup columns for one VM (keyed by uuid).

        Identity columns (cluster/name) are set on insert but not overwritten on
        conflict — discovery owns them.
        """
        cols = ("uuid", "cluster", "name", *_LAST_BACKUP_COLS)
        sql = (
            f"INSERT INTO vm_state ({', '.join(cols)}) "
            f"VALUES ({', '.join('?' * len(cols))}) "
            "ON CONFLICT(uuid) DO UPDATE SET "
            + ", ".join(f"{c}=excluded.{c}" for c in _LAST_BACKUP_COLS)
        )
        with self._lock:
            self._conn.execute(sql, [row.get(c) for c in cols])
            self._conn.commit()

    def vm_state(self, cluster: str | None = None) -> list[dict[str, Any]]:
        where, params = ("WHERE cluster = ?", [cluster]) if cluster else ("", [])
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM vm_state {where} ORDER BY uuid", params
            ).fetchall()
        return [dict(r) for r in rows]

    def get_vm(self, uuid: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM vm_state WHERE uuid = ?", (uuid,)
            ).fetchone()
        return dict(row) if row else None

    # ---- repository_samples ------------------------------------------------

    def record_repository(self, rows: list[dict[str, Any]]) -> None:
        """Bulk-insert usage rows (caller applies change-dedupe upstream)."""
        if not rows:
            return
        sql = (
            f"INSERT INTO repository_samples ({', '.join(_REPO_SAMPLE_COLS)}) "
            f"VALUES ({', '.join('?' * len(_REPO_SAMPLE_COLS))})"
        )
        with self._lock:
            self._conn.executemany(
                sql, [[r.get(c) for c in _REPO_SAMPLE_COLS] for r in rows]
            )
            self._conn.commit()

    def latest_breakdown(self) -> dict[str, Any]:
        """Reassemble the newest `?vms=true` snapshot from per-VM rows.

        Returns `{"repositories": [{"name", "vms": [...]}], "as_of"}` — the same
        shape RepositoryCache computes, used to rehydrate the in-memory snapshot
        on startup so the view survives a restart without a cold walk.
        """
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT r.* FROM repository_samples r
                JOIN (
                  SELECT repository, uuid, MAX(id) AS mid FROM repository_samples
                  WHERE uuid IS NOT NULL GROUP BY repository, uuid
                ) m ON r.id = m.mid
                ORDER BY r.repository, r.uuid
                """
            ).fetchall()
        buckets: dict[str, list[dict[str, Any]]] = {}
        as_of: str | None = None
        for r in rows:
            as_of = max(as_of, r["ts"]) if as_of else r["ts"]
            vm = {
                "uuid": r["uuid"], "name": r["name"], "cluster": r["cluster"],
                "repository": r["repository"], "used_bytes": r["used_bytes"],
                "chains": r["chains"], "points": r["points"], "newest": r["newest"],
            }
            if r["orphan"]:
                vm["orphan"] = True
            buckets.setdefault(r["repository"], []).append(vm)
        return {
            "repositories": [{"name": n, "vms": v} for n, v in buckets.items()],
            "as_of": as_of,
        }

    def repository_series(
        self, repository: str, *, since: str | None = None, until: str | None = None
    ) -> list[dict[str, Any]]:
        """Repo-total usage over time (used/total/free) for one repository."""
        return self._series(
            "SELECT ts, used_bytes, total_bytes, free_bytes FROM repository_samples "
            "WHERE repository = ? AND uuid IS NULL",
            [repository], since, until,
        )

    def vm_repository_series(
        self, uuid: str, *, repository: str | None = None,
        since: str | None = None, until: str | None = None,
    ) -> list[dict[str, Any]]:
        """A VM's usage over time (optionally within one repository)."""
        sql = (
            "SELECT ts, repository, used_bytes, chains, points FROM repository_samples "
            "WHERE uuid = ?"
        )
        params: list[Any] = [uuid]
        if repository is not None:
            sql += " AND repository = ?"
            params.append(repository)
        return self._series(sql, params, since, until)

    def latest_repository(self) -> list[dict[str, Any]]:
        """Newest repo-total point per repository (dashboard/overview tiles)."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT r.repository, r.ts, r.used_bytes, r.total_bytes, r.free_bytes
                FROM repository_samples r
                JOIN (
                  SELECT repository, MAX(id) AS mid FROM repository_samples
                  WHERE uuid IS NULL GROUP BY repository
                ) m ON r.id = m.mid
                ORDER BY r.repository
                """
            ).fetchall()
        return [dict(r) for r in rows]

    # ---- resource_samples --------------------------------------------------

    def append_resource(self, rows: list[dict[str, Any]]) -> None:
        if not rows:
            return
        sql = (
            f"INSERT INTO resource_samples ({', '.join(_RESOURCE_COLS)}) "
            f"VALUES ({', '.join('?' * len(_RESOURCE_COLS))})"
        )
        with self._lock:
            self._conn.executemany(
                sql, [[r.get(c) for c in _RESOURCE_COLS] for r in rows]
            )
            self._conn.commit()

    def resource_series(self, job_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM resource_samples WHERE job_id = ? "
                "ORDER BY ts LIMIT ?",
                (job_id, _MAX_SERIES),
            ).fetchall()
        return [dict(r) for r in rows]

    def resource_window(
        self, *, since: str | None = None, until: str | None = None
    ) -> list[dict[str, Any]]:
        """All resource samples across jobs in a time window (dashboard)."""
        return self._series(
            "SELECT ts, job_id, uuid, rchar, wchar, read_bytes, write_bytes, "
            "sock_rx, sock_tx, cpu_seconds, rss_bytes FROM resource_samples WHERE 1=1",
            [], since, until,
        )

    # ---- host_samples ------------------------------------------------------

    def record_host(self, rows: list[dict[str, Any]]) -> None:
        if not rows:
            return
        sql = (
            f"INSERT INTO host_samples ({', '.join(_HOST_COLS)}) "
            f"VALUES ({', '.join('?' * len(_HOST_COLS))})"
        )
        with self._lock:
            self._conn.executemany(
                sql, [[r.get(c) for c in _HOST_COLS] for r in rows]
            )
            self._conn.commit()

    def host_series(
        self, *, since: str | None = None, until: str | None = None
    ) -> list[dict[str, Any]]:
        """Host CPU%/memory over time (backup-server load)."""
        return self._series(
            "SELECT ts, cpu_percent, mem_used_bytes, mem_total_bytes "
            "FROM host_samples WHERE 1=1",
            [], since, until,
        )

    # ---- backup_summary ----------------------------------------------------

    def record_summary(self, row: dict[str, Any]) -> None:
        sql = (
            f"INSERT INTO backup_summary ({', '.join(_SUMMARY_COLS)}) "
            f"VALUES ({', '.join('?' * len(_SUMMARY_COLS))}) "
            "ON CONFLICT(job_id) DO UPDATE SET "
            + ", ".join(f"{c}=excluded.{c}" for c in _SUMMARY_COLS if c != "job_id")
        )
        with self._lock:
            self._conn.execute(sql, [row.get(c) for c in _SUMMARY_COLS])
            self._conn.commit()

    def get_summary(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM backup_summary WHERE job_id = ?", (job_id,)
            ).fetchone()
        return dict(row) if row else None

    def summary_series(
        self, uuid: str, *, since: str | None = None, until: str | None = None
    ) -> list[dict[str, Any]]:
        return self._series(
            "SELECT * FROM backup_summary WHERE uuid = ?", [uuid], since, until
        )

    def recent_summaries(self, limit: int = 20) -> list[dict[str, Any]]:
        """The most recent per-backup summaries across all VMs (newest first)."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM backup_summary ORDER BY ts DESC LIMIT ?",
                (max(1, min(limit, 500)),),
            ).fetchall()
        return [dict(r) for r in rows]

    # ---- shared helpers ----------------------------------------------------

    def _series(
        self, sql: str, params: list[Any], since: str | None, until: str | None
    ) -> list[dict[str, Any]]:
        """Append optional ts range + chronological order + cap, run, return dicts."""
        if since is not None:
            sql += " AND ts >= ?"
            params.append(since)
        if until is not None:
            sql += " AND ts <= ?"
            params.append(until)
        sql += " ORDER BY ts LIMIT ?"
        params.append(_MAX_SERIES)
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    def prune(
        self, *, fine_before: str | None, meta_before: str | None
    ) -> None:
        """Drop fine resource samples older than `fine_before` and repository
        samples + summaries older than `meta_before`; reclaim space. A `None`
        cutoff disables pruning that tier (retention 'keep forever')."""
        with self._lock:
            if fine_before is not None:
                self._conn.execute(
                    "DELETE FROM resource_samples WHERE ts < ?", (fine_before,)
                )
                self._conn.execute(
                    "DELETE FROM host_samples WHERE ts < ?", (fine_before,)
                )
            if meta_before is not None:
                self._conn.execute(
                    "DELETE FROM repository_samples WHERE ts < ?", (meta_before,)
                )
                self._conn.execute(
                    "DELETE FROM backup_summary WHERE ts < ?", (meta_before,)
                )
            self._conn.commit()
            self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            self._conn.execute("VACUUM")
