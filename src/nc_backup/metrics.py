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
- `backup_summary`     — one coarse aggregate per finished backup/verify/restore.
- `host_samples`       — backup-server CPU/memory/load/swap scalars over time.
- `host_disk_samples` / `host_net_samples` / `host_fs_samples` — per-device
  host detail series (cumulative counters; rates derived at read time).
- `chain_stats`   — compute-once per-chain facts (size/points/restore points +
  authoritative logical/stored bytes and compression), keyed by
  (repository, uuid, rotation, chain). Walk-owned and finalize-owned columns
  are disjoint (like `vm_state`), so neither writer clobbers the other.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime
import json
import logging
import pathlib
import sqlite3
import threading
from collections.abc import AsyncIterator
from typing import Any

from .store import open_versioned

logger = logging.getLogger(__name__)

# The CURRENT schema (version _VERSION), executed directly on a fresh DB; the
# deltas below upgrade existing DBs to the same end state (drift is guarded by
# a schema-equivalence test). Squash policy: when the delta window gets long,
# fold old deltas in here, raise _BASELINE, delete them — pre-baseline DBs are
# recreated (this store is disposable), so _MIGRATIONS stays bounded.
_SCHEMA = """
    CREATE TABLE IF NOT EXISTS vm_state (
      uuid TEXT PRIMARY KEY,
      cluster TEXT, name TEXT, hypervisor TEXT, state TEXT, discovered_at TEXT,
      last_backup_at TEXT, last_backup_status TEXT, last_backup_level TEXT,
      last_backup_job_id TEXT,
      last_verify_at TEXT, last_verify_status TEXT, last_verify_job_id TEXT,
      last_restore_at TEXT, last_restore_status TEXT, last_restore_level TEXT,
      last_restore_job_id TEXT,
      last_mount_at TEXT, last_mount_status TEXT, last_mount_job_id TEXT
    );

    CREATE TABLE IF NOT EXISTS repository_samples (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      ts TEXT NOT NULL,
      repository TEXT NOT NULL,
      uuid TEXT,                 -- NULL = repository-total row
      name TEXT, cluster TEXT,   -- per-VM rows (display), NULL on repo-total
      used_bytes INTEGER NOT NULL,
      total_bytes INTEGER, free_bytes INTEGER,   -- repo-total rows only
      chains INTEGER, points INTEGER, newest TEXT, orphan INTEGER,  -- per-VM rows
      oldest TEXT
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
      sock_rx INTEGER, sock_tx INTEGER,
      cpu_seconds REAL, rss_bytes INTEGER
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
      avg_net_bps REAL, peak_net_bps REAL,
      kind TEXT,
      logical_bytes INTEGER, stored_bytes INTEGER, compression_ratio REAL,
      verify_seconds REAL
    );
    CREATE INDEX IF NOT EXISTS idx_summary_uuid_ts ON backup_summary(uuid, ts);
    CREATE INDEX IF NOT EXISTS idx_summary_ts ON backup_summary(ts);

    CREATE TABLE IF NOT EXISTS host_samples (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      ts TEXT NOT NULL,
      cpu_percent REAL,
      mem_used_bytes INTEGER,
      mem_total_bytes INTEGER,
      load1 REAL, load5 REAL, load15 REAL,
      iowait_percent REAL,
      core_percents TEXT,        -- JSON list
      mem_cached_bytes INTEGER,
      swap_total_bytes INTEGER, swap_used_bytes INTEGER,
      procs_running INTEGER, procs_blocked INTEGER,
      ctxt_per_second REAL,
      service_cpu_percent REAL, service_rss_bytes INTEGER, service_fds INTEGER
    );
    CREATE INDEX IF NOT EXISTS idx_host_ts ON host_samples(ts);

    CREATE TABLE IF NOT EXISTS chain_stats (
      repository TEXT NOT NULL,
      uuid TEXT NOT NULL,
      rotation TEXT NOT NULL,
      chain TEXT NOT NULL,
      -- walk-owned (filesystem listing; refreshed when the dir mtime changes)
      mtime REAL,
      size_bytes INTEGER, points INTEGER,
      restore_points TEXT, disks TEXT,          -- JSON lists
      modified TEXT,
      -- finalize-owned (dump + stat after a successful backup)
      logical_bytes INTEGER, stored_bytes INTEGER, compression_ratio REAL,
      computed_at TEXT,
      PRIMARY KEY (repository, uuid, rotation, chain)
    );
    CREATE INDEX IF NOT EXISTS idx_chain_uuid ON chain_stats(uuid);

    CREATE TABLE IF NOT EXISTS host_disk_samples (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      ts TEXT NOT NULL, device TEXT NOT NULL,
      read_bytes INTEGER, write_bytes INTEGER,
      reads INTEGER, writes INTEGER,
      read_time_ms INTEGER, write_time_ms INTEGER,
      io_time_ms INTEGER, weighted_io_time_ms INTEGER, in_flight INTEGER
    );
    CREATE INDEX IF NOT EXISTS idx_hostdisk_ts ON host_disk_samples(ts);
    CREATE INDEX IF NOT EXISTS idx_hostdisk_dev_ts ON host_disk_samples(device, ts);

    CREATE TABLE IF NOT EXISTS host_net_samples (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      ts TEXT NOT NULL, iface TEXT NOT NULL,
      rx_bytes INTEGER, tx_bytes INTEGER,
      rx_packets INTEGER, tx_packets INTEGER,
      rx_errs INTEGER, tx_errs INTEGER, rx_drop INTEGER, tx_drop INTEGER
    );
    CREATE INDEX IF NOT EXISTS idx_hostnet_ts ON host_net_samples(ts);
    CREATE INDEX IF NOT EXISTS idx_hostnet_if_ts ON host_net_samples(iface, ts);

    CREATE TABLE IF NOT EXISTS host_fs_samples (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      ts TEXT NOT NULL, mount TEXT NOT NULL,
      total_bytes INTEGER, used_bytes INTEGER, free_bytes INTEGER,
      inodes_total INTEGER, inodes_free INTEGER
    );
    CREATE INDEX IF NOT EXISTS idx_hostfs_ts ON host_fs_samples(ts);
    CREATE INDEX IF NOT EXISTS idx_hostfs_mount_ts ON host_fs_samples(mount, ts);
"""
_VERSION = 5  # schema version _SCHEMA describes (== _BASELINE + len(_MIGRATIONS))
_BASELINE = 0  # floor of the retained delta window (see store.open_versioned)

# Ordered schema deltas for versions _BASELINE.._VERSION (see store.py for the
# runner and the squash policy above).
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
    # 3 — compute-once chain stats, authoritative backup sizes on the summary,
    #     richer host scalars, and per-device host detail series.
    """
    ALTER TABLE vm_state ADD COLUMN last_verify_at TEXT;
    ALTER TABLE vm_state ADD COLUMN last_verify_status TEXT;
    ALTER TABLE vm_state ADD COLUMN last_verify_job_id TEXT;

    ALTER TABLE repository_samples ADD COLUMN oldest TEXT;

    CREATE TABLE IF NOT EXISTS chain_stats (
      repository TEXT NOT NULL,
      uuid TEXT NOT NULL,
      rotation TEXT NOT NULL,
      chain TEXT NOT NULL,
      -- walk-owned (filesystem listing; refreshed when the dir mtime changes)
      mtime REAL,
      size_bytes INTEGER, points INTEGER,
      restore_points TEXT, disks TEXT,          -- JSON lists
      modified TEXT,
      -- finalize-owned (dump + stat after a successful backup)
      logical_bytes INTEGER, stored_bytes INTEGER, compression_ratio REAL,
      computed_at TEXT,
      PRIMARY KEY (repository, uuid, rotation, chain)
    );
    CREATE INDEX IF NOT EXISTS idx_chain_uuid ON chain_stats(uuid);

    ALTER TABLE backup_summary ADD COLUMN kind TEXT;
    ALTER TABLE backup_summary ADD COLUMN logical_bytes INTEGER;
    ALTER TABLE backup_summary ADD COLUMN stored_bytes INTEGER;
    ALTER TABLE backup_summary ADD COLUMN compression_ratio REAL;

    ALTER TABLE host_samples ADD COLUMN load1 REAL;
    ALTER TABLE host_samples ADD COLUMN load5 REAL;
    ALTER TABLE host_samples ADD COLUMN load15 REAL;
    ALTER TABLE host_samples ADD COLUMN iowait_percent REAL;
    ALTER TABLE host_samples ADD COLUMN core_percents TEXT;       -- JSON list
    ALTER TABLE host_samples ADD COLUMN mem_cached_bytes INTEGER;
    ALTER TABLE host_samples ADD COLUMN swap_total_bytes INTEGER;
    ALTER TABLE host_samples ADD COLUMN swap_used_bytes INTEGER;
    ALTER TABLE host_samples ADD COLUMN procs_running INTEGER;
    ALTER TABLE host_samples ADD COLUMN procs_blocked INTEGER;
    ALTER TABLE host_samples ADD COLUMN ctxt_per_second REAL;
    ALTER TABLE host_samples ADD COLUMN service_cpu_percent REAL;
    ALTER TABLE host_samples ADD COLUMN service_rss_bytes INTEGER;
    ALTER TABLE host_samples ADD COLUMN service_fds INTEGER;

    CREATE TABLE IF NOT EXISTS host_disk_samples (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      ts TEXT NOT NULL, device TEXT NOT NULL,
      read_bytes INTEGER, write_bytes INTEGER,
      reads INTEGER, writes INTEGER,
      read_time_ms INTEGER, write_time_ms INTEGER,
      io_time_ms INTEGER, weighted_io_time_ms INTEGER, in_flight INTEGER
    );
    CREATE INDEX IF NOT EXISTS idx_hostdisk_ts ON host_disk_samples(ts);
    CREATE INDEX IF NOT EXISTS idx_hostdisk_dev_ts ON host_disk_samples(device, ts);

    CREATE TABLE IF NOT EXISTS host_net_samples (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      ts TEXT NOT NULL, iface TEXT NOT NULL,
      rx_bytes INTEGER, tx_bytes INTEGER,
      rx_packets INTEGER, tx_packets INTEGER,
      rx_errs INTEGER, tx_errs INTEGER, rx_drop INTEGER, tx_drop INTEGER
    );
    CREATE INDEX IF NOT EXISTS idx_hostnet_ts ON host_net_samples(ts);
    CREATE INDEX IF NOT EXISTS idx_hostnet_if_ts ON host_net_samples(iface, ts);

    CREATE TABLE IF NOT EXISTS host_fs_samples (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      ts TEXT NOT NULL, mount TEXT NOT NULL,
      total_bytes INTEGER, used_bytes INTEGER, free_bytes INTEGER,
      inodes_total INTEGER, inodes_free INTEGER
    );
    CREATE INDEX IF NOT EXISTS idx_hostfs_ts ON host_fs_samples(ts);
    CREATE INDEX IF NOT EXISTS idx_hostfs_mount_ts ON host_fs_samples(mount, ts);
    """,
    # 4 — per-run verify duration on summaries.
    """
    ALTER TABLE backup_summary ADD COLUMN verify_seconds REAL;
    """,
    # 5 — per-VM last-restore and last-mount read-model columns.
    """
    ALTER TABLE vm_state ADD COLUMN last_restore_at TEXT;
    ALTER TABLE vm_state ADD COLUMN last_restore_status TEXT;
    ALTER TABLE vm_state ADD COLUMN last_restore_level TEXT;
    ALTER TABLE vm_state ADD COLUMN last_restore_job_id TEXT;
    ALTER TABLE vm_state ADD COLUMN last_mount_at TEXT;
    ALTER TABLE vm_state ADD COLUMN last_mount_status TEXT;
    ALTER TABLE vm_state ADD COLUMN last_mount_job_id TEXT;
    """,
)

# Discovery columns owned by the discovery writer; last-backup/last-verify
# columns owned by the job writer. Kept disjoint so no upsert clobbers another's.
_DISCOVERY_COLS = ("cluster", "name", "hypervisor", "state", "discovered_at")
_LAST_BACKUP_COLS = (
    "last_backup_at",
    "last_backup_status",
    "last_backup_level",
    "last_backup_job_id",
)
_LAST_VERIFY_COLS = ("last_verify_at", "last_verify_status", "last_verify_job_id")
_LAST_RESTORE_COLS = (
    "last_restore_at",
    "last_restore_status",
    "last_restore_level",
    "last_restore_job_id",
)
_LAST_MOUNT_COLS = ("last_mount_at", "last_mount_status", "last_mount_job_id")

_REPO_SAMPLE_COLS = (
    "ts",
    "repository",
    "uuid",
    "name",
    "cluster",
    "used_bytes",
    "total_bytes",
    "free_bytes",
    "chains",
    "points",
    "newest",
    "oldest",
    "orphan",
)
_RESOURCE_COLS = (
    "ts",
    "job_id",
    "uuid",
    "kind",
    "rchar",
    "wchar",
    "read_bytes",
    "write_bytes",
    "sock_rx",
    "sock_tx",
    "cpu_seconds",
    "rss_bytes",
)
_HOST_COLS = (
    "ts",
    "cpu_percent",
    "mem_used_bytes",
    "mem_total_bytes",
    "load1",
    "load5",
    "load15",
    "iowait_percent",
    "core_percents",
    "mem_cached_bytes",
    "swap_total_bytes",
    "swap_used_bytes",
    "procs_running",
    "procs_blocked",
    "ctxt_per_second",
    "service_cpu_percent",
    "service_rss_bytes",
    "service_fds",
)
_SUMMARY_COLS = (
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
_HOST_DISK_COLS = (
    "ts",
    "device",
    "read_bytes",
    "write_bytes",
    "reads",
    "writes",
    "read_time_ms",
    "write_time_ms",
    "io_time_ms",
    "weighted_io_time_ms",
    "in_flight",
)
_HOST_NET_COLS = (
    "ts",
    "iface",
    "rx_bytes",
    "tx_bytes",
    "rx_packets",
    "tx_packets",
    "rx_errs",
    "tx_errs",
    "rx_drop",
    "tx_drop",
)
_HOST_FS_COLS = (
    "ts",
    "mount",
    "total_bytes",
    "used_bytes",
    "free_bytes",
    "inodes_total",
    "inodes_free",
)
# chain_stats column ownership (see the vm_state pattern above): the repository
# walk owns the listing-derived columns; the backup-finalize writer owns the
# authoritative size/compression columns. Kept disjoint so upserts can't clobber.
_CHAIN_KEY_COLS = ("repository", "uuid", "rotation", "chain")
_CHAIN_WALK_COLS = (
    "mtime",
    "size_bytes",
    "points",
    "restore_points",
    "disks",
    "modified",
)
_CHAIN_SIZE_COLS = (
    "logical_bytes",
    "stored_bytes",
    "compression_ratio",
    "computed_at",
)
# JSON-encoded list columns on chain_stats (decoded on read).
_CHAIN_JSON_COLS = ("restore_points", "disks")

_MAX_SERIES = 5000  # cap any single series query


def _now() -> str:
    return datetime.datetime.now(datetime.UTC).isoformat()


class MetricsBus:
    """In-process fan-out of freshly recorded samples to SSE subscribers.

    Event-loop only. Per-subscriber queues are bounded; on overflow the oldest
    event is dropped so a slow client never blocks sampling (same discipline as
    the job event stream).
    """

    def __init__(self, maxsize: int = 256) -> None:
        self._maxsize = maxsize
        self._subs: set[asyncio.Queue[dict[str, Any]]] = set()

    def publish(self, kind: str, data: dict[str, Any]) -> None:
        event = {"type": kind, "data": data}
        for queue in list(self._subs):
            try:
                queue.put_nowait(event)
            except asyncio.QueueFull:
                with contextlib.suppress(asyncio.QueueEmpty):
                    queue.get_nowait()  # drop oldest
                with contextlib.suppress(asyncio.QueueFull):
                    queue.put_nowait(event)

    async def subscribe(self) -> AsyncIterator[dict[str, Any]]:
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=self._maxsize)
        self._subs.add(queue)
        try:
            while True:
                yield await queue.get()
        finally:
            self._subs.discard(queue)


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
            open_versioned(
                self._conn,
                schema=_SCHEMA,
                version=_VERSION,
                migrations=_MIGRATIONS,
                floor=_BASELINE,
                name="metrics.db",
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

    def upsert_last_verify(self, row: dict[str, Any]) -> None:
        """Upsert last-verify columns for one VM (keyed by uuid).

        Same disjoint-ownership discipline as `upsert_last_backup`: identity
        columns are set on insert only.
        """
        cols = ("uuid", "cluster", "name", *_LAST_VERIFY_COLS)
        sql = (
            f"INSERT INTO vm_state ({', '.join(cols)}) "
            f"VALUES ({', '.join('?' * len(cols))}) "
            "ON CONFLICT(uuid) DO UPDATE SET "
            + ", ".join(f"{c}=excluded.{c}" for c in _LAST_VERIFY_COLS)
        )
        with self._lock:
            self._conn.execute(sql, [row.get(c) for c in cols])
            self._conn.commit()

    def upsert_last_restore(self, row: dict[str, Any]) -> None:
        """Upsert last-restore columns for one VM (keyed by uuid).

        Same disjoint-ownership discipline as `upsert_last_backup`: identity
        columns are set on insert only.
        """
        cols = ("uuid", "cluster", "name", *_LAST_RESTORE_COLS)
        sql = (
            f"INSERT INTO vm_state ({', '.join(cols)}) "
            f"VALUES ({', '.join('?' * len(cols))}) "
            "ON CONFLICT(uuid) DO UPDATE SET "
            + ", ".join(f"{c}=excluded.{c}" for c in _LAST_RESTORE_COLS)
        )
        with self._lock:
            self._conn.execute(sql, [row.get(c) for c in cols])
            self._conn.commit()

    def upsert_last_mount(self, row: dict[str, Any]) -> None:
        """Upsert last-mount columns for one VM (keyed by uuid).

        Same disjoint-ownership discipline as `upsert_last_backup`: identity
        columns are set on insert only.
        """
        cols = ("uuid", "cluster", "name", *_LAST_MOUNT_COLS)
        sql = (
            f"INSERT INTO vm_state ({', '.join(cols)}) "
            f"VALUES ({', '.join('?' * len(cols))}) "
            "ON CONFLICT(uuid) DO UPDATE SET "
            + ", ".join(f"{c}=excluded.{c}" for c in _LAST_MOUNT_COLS)
        )
        with self._lock:
            self._conn.execute(sql, [row.get(c) for c in cols])
            self._conn.commit()

    def vm_state(
        self, cluster: str | None = None, uuid: str | None = None
    ) -> list[dict[str, Any]]:
        clauses, params = [], []
        for col, val in (("cluster", cluster), ("uuid", uuid)):
            if val is not None:
                clauses.append(f"{col} = ?")
                params.append(val)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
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
                "uuid": r["uuid"],
                "name": r["name"],
                "cluster": r["cluster"],
                "repository": r["repository"],
                "used_bytes": r["used_bytes"],
                "chains": r["chains"],
                "points": r["points"],
                "newest": r["newest"],
                "oldest": r["oldest"],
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
            [repository],
            since,
            until,
        )

    def vm_repository_series(
        self,
        uuid: str | None = None,
        *,
        repository: str | None = None,
        since: str | None = None,
        until: str | None = None,
    ) -> list[dict[str, Any]]:
        """Per-VM usage over time, optionally narrowed to one VM/repository.

        Repo-total rows (uuid NULL) are excluded — those are
        `all_repository_series`'s domain. Samples are change-deduped (a row is
        written when the value changes), so with `since` the newest sample
        before the window is prepended per (repository, VM) — the value in
        force entering the window; without it a VM with no changes in the
        window would have no points at all.
        """
        conds, params = ["uuid IS NOT NULL"], []
        for col, val in (("uuid", uuid), ("repository", repository)):
            if val is not None:
                conds.append(f"{col} = ?")
                params.append(val)
        sql = (
            "SELECT ts, uuid, repository, used_bytes, chains, points "
            f"FROM repository_samples WHERE {' AND '.join(conds)}"
        )
        # `_series` appends its own range params — hand it a copy so the anchor
        # query below still binds the bare filter params.
        rows = self._series(sql, list(params), since, until)
        if since is None:
            return rows
        anchor_sql = (
            "SELECT r.ts, r.uuid, r.repository, r.used_bytes, r.chains, r.points "
            "FROM repository_samples r JOIN ("
            "  SELECT MAX(id) AS mid FROM repository_samples"
            f"  WHERE {' AND '.join(conds)} AND ts < ?"
            "  GROUP BY repository, uuid"
            ") m ON r.id = m.mid ORDER BY r.repository, r.uuid"
        )
        with self._lock:
            anchors = self._conn.execute(anchor_sql, [*params, since]).fetchall()
        return [dict(r) for r in anchors] + rows

    def all_repository_series(
        self, *, since: str | None = None, until: str | None = None
    ) -> list[dict[str, Any]]:
        """Every repository's repo-total usage series + latest point + forecast.

        Batches what the per-repo `/metrics/repository[/forecast]` endpoints
        return, so a cross-server fleet view is one request per server (not one
        per repository). `samples` carries just ts+used_bytes (the trend line);
        `latest` carries used/total/free for the capacity summary."""
        out: list[dict[str, Any]] = []
        for latest in self.latest_repository():
            name = latest["repository"]
            samples = self.repository_series(name, since=since, until=until)
            forecast = self.repository_forecast(name)
            out.append(
                {
                    "repository": name,
                    "latest": {
                        k: latest[k]
                        for k in ("ts", "used_bytes", "total_bytes", "free_bytes")
                    },
                    "days_until_full": forecast["days_until_full"]
                    if forecast
                    else None,
                    "samples": [
                        {"ts": s["ts"], "used_bytes": s["used_bytes"]} for s in samples
                    ],
                }
            )
        return out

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
                "SELECT * FROM resource_samples WHERE job_id = ? ORDER BY ts LIMIT ?",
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
            [],
            since,
            until,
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
            self._conn.executemany(sql, [[r.get(c) for c in _HOST_COLS] for r in rows])
            self._conn.commit()

    def host_series(
        self,
        *,
        since: str | None = None,
        until: str | None = None,
        cores: bool = False,
    ) -> list[dict[str, Any]]:
        """Host scalar series (backup-server load). `cores` adds the decoded
        per-core CPU list — opt-in, it multiplies the payload by core count."""
        fields = (
            "ts, cpu_percent, mem_used_bytes, mem_total_bytes, mem_cached_bytes, "
            "swap_total_bytes, swap_used_bytes, load1, load5, load15, "
            "iowait_percent, procs_running, procs_blocked, ctxt_per_second, "
            "service_cpu_percent, service_rss_bytes, service_fds"
        )
        if cores:
            fields += ", core_percents"
        rows = self._series(
            f"SELECT {fields} FROM host_samples WHERE 1=1", [], since, until
        )
        if cores:
            for d in rows:
                try:
                    d["core_percents"] = (
                        json.loads(d["core_percents"])
                        if d.get("core_percents")
                        else None
                    )
                except (TypeError, ValueError):
                    d["core_percents"] = None
        return rows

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
        self,
        uuid: str,
        *,
        since: str | None = None,
        until: str | None = None,
        kind: str | None = None,
    ) -> list[dict[str, Any]]:
        sql = "SELECT * FROM backup_summary WHERE uuid = ?"
        params: list[Any] = [uuid]
        if kind is not None:
            # Pre-migration-3 rows have NULL kind; they were only ever backups.
            sql += " AND (kind = ? OR (? = 'backup' AND kind IS NULL))"
            params += [kind, kind]
        return self._series(sql, params, since, until)

    def recent_summaries(
        self,
        limit: int = 20,
        *,
        kind: str | None = None,
        since: str | None = None,
    ) -> list[dict[str, Any]]:
        """The most recent per-backup summaries across all VMs (newest first)."""
        sql = "SELECT * FROM backup_summary WHERE 1=1"
        params: list[Any] = []
        if kind is not None:
            sql += " AND (kind = ? OR (? = 'backup' AND kind IS NULL))"
            params += [kind, kind]
        if since is not None:
            sql += " AND ts >= ?"
            params.append(since)
        sql += " ORDER BY ts DESC LIMIT ?"
        params.append(max(1, min(limit, 500)))
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    def latest_summary_per_vm(self, kind: str = "backup") -> list[dict[str, Any]]:
        """Newest summary per VM for one job kind.

        Pre-migration-3 rows have a NULL `kind`; they were only ever written for
        backups, so NULL counts as 'backup'.
        """
        cond = "(kind = ? OR (? = 'backup' AND kind IS NULL))"
        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT b.* FROM backup_summary b
                JOIN (
                  SELECT uuid, MAX(ts) AS mts FROM backup_summary
                  WHERE {cond} GROUP BY uuid
                ) m ON b.uuid = m.uuid AND b.ts = m.mts
                WHERE {cond}
                ORDER BY b.uuid
                """,
                (kind, kind, kind, kind),
            ).fetchall()
        return [dict(r) for r in rows]

    # ---- chain_stats (compute-once per-chain facts) -------------------------

    def upsert_chain_walk(self, rows: list[dict[str, Any]]) -> None:
        """Upsert walk-owned columns for each chain (finalize columns preserved)."""
        if not rows:
            return
        cols = (*_CHAIN_KEY_COLS, *_CHAIN_WALK_COLS)
        sql = (
            f"INSERT INTO chain_stats ({', '.join(cols)}) "
            f"VALUES ({', '.join('?' * len(cols))}) "
            "ON CONFLICT(repository, uuid, rotation, chain) DO UPDATE SET "
            + ", ".join(f"{c}=excluded.{c}" for c in _CHAIN_WALK_COLS)
        )
        params = [
            [json.dumps(r.get(c)) if c in _CHAIN_JSON_COLS else r.get(c) for c in cols]
            for r in rows
        ]
        with self._lock:
            self._conn.executemany(sql, params)
            self._conn.commit()

    def upsert_chain_sizes(self, row: dict[str, Any]) -> None:
        """Upsert finalize-owned columns for one chain (walk columns preserved)."""
        cols = (*_CHAIN_KEY_COLS, *_CHAIN_SIZE_COLS)
        sql = (
            f"INSERT INTO chain_stats ({', '.join(cols)}) "
            f"VALUES ({', '.join('?' * len(cols))}) "
            "ON CONFLICT(repository, uuid, rotation, chain) DO UPDATE SET "
            + ", ".join(f"{c}=excluded.{c}" for c in _CHAIN_SIZE_COLS)
        )
        with self._lock:
            self._conn.execute(sql, [row.get(c) for c in cols])
            self._conn.commit()

    def reconcile_chains(
        self, repository: str, seen: set[tuple[str, str, str]]
    ) -> None:
        """Drop rows for chains no longer on disk in `repository`.

        `seen` is the walk's full set of (uuid, rotation, chain) for that
        repository — anything else is a deleted chain (retention/manual delete).
        """
        with self._lock:
            rows = self._conn.execute(
                "SELECT uuid, rotation, chain FROM chain_stats WHERE repository = ?",
                (repository,),
            ).fetchall()
            gone = [
                (repository, r["uuid"], r["rotation"], r["chain"])
                for r in rows
                if (r["uuid"], r["rotation"], r["chain"]) not in seen
            ]
            if gone:
                self._conn.executemany(
                    "DELETE FROM chain_stats WHERE repository = ? AND uuid = ? "
                    "AND rotation = ? AND chain = ?",
                    gone,
                )
                self._conn.commit()

    def chain_stats(
        self, uuid: str | None = None, repository: str | None = None
    ) -> tuple[list[dict[str, Any]], bool]:
        """(chain_stats rows with JSON columns decoded, truncated) — newest
        chain first; truncated=True means the cap dropped the oldest rows."""
        clauses, params = [], []
        for col, val in (("uuid", uuid), ("repository", repository)):
            if val is not None:
                clauses.append(f"{col} = ?")
                params.append(val)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM chain_stats {where} "
                "ORDER BY rotation DESC, chain DESC LIMIT ?",
                (*params, _MAX_SERIES + 1),
            ).fetchall()
        truncated = len(rows) > _MAX_SERIES
        if truncated:
            logger.warning(
                "chain_stats read truncated at %d rows (uuid=%s repository=%s)",
                _MAX_SERIES,
                uuid,
                repository,
            )
            rows = rows[:_MAX_SERIES]
        out = []
        for r in rows:
            d = dict(r)
            for c in _CHAIN_JSON_COLS:
                try:
                    d[c] = json.loads(d[c]) if d[c] else []
                except (TypeError, ValueError):
                    d[c] = []
            out.append(d)
        return out, truncated

    def get_chain(
        self, repository: str, uuid: str, rotation: str, chain: str
    ) -> dict[str, Any] | None:
        """One chain_stats row by key (JSON columns decoded), or None."""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM chain_stats WHERE repository = ? AND uuid = ? "
                "AND rotation = ? AND chain = ?",
                (repository, uuid, rotation, chain),
            ).fetchone()
        if row is None:
            return None
        d = dict(row)
        for c in _CHAIN_JSON_COLS:
            try:
                d[c] = json.loads(d[c]) if d[c] else []
            except (TypeError, ValueError):
                d[c] = []
        return d

    def chain_rollup(self, uuid: str | None = None) -> list[dict[str, Any]]:
        """Per-(repository, uuid) chain aggregates for tiles/exposition.

        `oldest_chain`/`newest_chain` are chain-folder names (the full's start
        timestamp — they sort chronologically); compression is recomputed from
        the summed byte totals, not averaged.
        """
        where, params = ("WHERE uuid = ?", [uuid]) if uuid else ("", [])
        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT repository, uuid, COUNT(*) AS chains,
                       SUM(points) AS points, SUM(size_bytes) AS size_bytes,
                       SUM(logical_bytes) AS logical_bytes,
                       SUM(stored_bytes) AS stored_bytes,
                       MIN(chain) AS oldest_chain, MAX(chain) AS newest_chain,
                       MAX(modified) AS newest_modified
                FROM chain_stats {where} GROUP BY repository, uuid ORDER BY uuid
                """,
                params,
            ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            logical, stored = d.get("logical_bytes"), d.get("stored_bytes")
            d["compression_ratio"] = logical / stored if logical and stored else None
            out.append(d)
        return out

    # ---- host detail (per-device series) -------------------------------------

    def record_host_detail(
        self,
        disks: list[dict[str, Any]],
        nets: list[dict[str, Any]],
        fs: list[dict[str, Any]],
    ) -> None:
        """Batch-insert per-device host rows (one commit for the whole tick)."""
        if not disks and not nets and not fs:
            return
        with self._lock:
            for table, cols, rows in (
                ("host_disk_samples", _HOST_DISK_COLS, disks),
                ("host_net_samples", _HOST_NET_COLS, nets),
                ("host_fs_samples", _HOST_FS_COLS, fs),
            ):
                if rows:
                    self._conn.executemany(
                        f"INSERT INTO {table} ({', '.join(cols)}) "
                        f"VALUES ({', '.join('?' * len(cols))})",
                        [[r.get(c) for c in cols] for r in rows],
                    )
            self._conn.commit()

    def host_disk_series(
        self,
        device: str | None = None,
        *,
        since: str | None = None,
        until: str | None = None,
    ) -> list[dict[str, Any]]:
        return self._device_series("host_disk_samples", "device", device, since, until)

    def host_net_series(
        self,
        iface: str | None = None,
        *,
        since: str | None = None,
        until: str | None = None,
    ) -> list[dict[str, Any]]:
        return self._device_series("host_net_samples", "iface", iface, since, until)

    def host_fs_series(
        self,
        mount: str | None = None,
        *,
        since: str | None = None,
        until: str | None = None,
    ) -> list[dict[str, Any]]:
        return self._device_series("host_fs_samples", "mount", mount, since, until)

    def _device_series(
        self,
        table: str,
        key: str,
        value: str | None,
        since: str | None,
        until: str | None,
    ) -> list[dict[str, Any]]:
        sql = f"SELECT * FROM {table} WHERE 1=1"
        params: list[Any] = []
        if value is not None:
            sql += f" AND {key} = ?"
            params.append(value)
        return self._series(sql, params, since, until)

    def latest_host(self) -> dict[str, Any] | None:
        """The newest host sample (core_percents decoded), for exposition."""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM host_samples ORDER BY id DESC LIMIT 1"
            ).fetchone()
        if row is None:
            return None
        d = dict(row)
        try:
            d["core_percents"] = (
                json.loads(d["core_percents"]) if d.get("core_percents") else None
            )
        except (TypeError, ValueError):
            d["core_percents"] = None
        return d

    def latest_host_detail(self) -> dict[str, list[dict[str, Any]]]:
        """Newest row per device/iface/mount from the detail tables."""
        out: dict[str, list[dict[str, Any]]] = {}
        with self._lock:
            for name, table, key in (
                ("disks", "host_disk_samples", "device"),
                ("nets", "host_net_samples", "iface"),
                ("fs", "host_fs_samples", "mount"),
            ):
                rows = self._conn.execute(
                    f"""
                    SELECT t.* FROM {table} t
                    JOIN (SELECT {key}, MAX(id) AS mid FROM {table} GROUP BY {key}) m
                    ON t.id = m.mid ORDER BY t.{key}
                    """
                ).fetchall()
                out[name] = [dict(r) for r in rows]
        return out

    # ---- forecast ------------------------------------------------------------

    def repository_forecast(
        self, repository: str, *, window_days: int = 90
    ) -> dict[str, Any] | None:
        """Linear growth fit over the repo-total series → bytes/day + days-to-full.

        Least squares over the last `window_days` of used-bytes points. Needs
        ≥ 2 points spanning > 1 hour; a flat/shrinking trend yields
        `days_until_full: null`. Purely derived — Prometheus users can prefer
        `predict_linear` on the exposition instead.
        """
        cutoff = (
            datetime.datetime.now(datetime.UTC) - datetime.timedelta(days=window_days)
        ).isoformat()
        rows = self.repository_series(repository, since=cutoff)
        points: list[tuple[float, int]] = []
        for r in rows:
            try:
                t = datetime.datetime.fromisoformat(r["ts"]).timestamp()
            except (TypeError, ValueError):
                continue
            if r.get("used_bytes") is not None:
                points.append((t, r["used_bytes"]))
        if len(points) < 2 or (points[-1][0] - points[0][0]) < 3600:
            return None
        n = len(points)
        mean_t = sum(t for t, _ in points) / n
        mean_u = sum(u for _, u in points) / n
        var = sum((t - mean_t) ** 2 for t, _ in points)
        if var <= 0:
            return None
        slope = sum((t - mean_t) * (u - mean_u) for t, u in points) / var  # B/s
        growth_per_day = slope * 86400.0
        last = rows[-1]
        days_until_full = None
        if growth_per_day > 0 and last.get("free_bytes") is not None:
            days_until_full = last["free_bytes"] / growth_per_day
        return {
            "repository": repository,
            "as_of": last["ts"],
            "window_days": window_days,
            "growth_bytes_per_day": growth_per_day,
            "days_until_full": days_until_full,
        }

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

    def prune(self, *, fine_before: str | None, meta_before: str | None) -> None:
        """Drop fine resource samples older than `fine_before` and repository
        samples + summaries older than `meta_before`; reclaim space. A `None`
        cutoff disables pruning that tier (retention 'keep forever')."""
        with self._lock:
            if fine_before is not None:
                for table in (
                    "resource_samples",
                    "host_samples",
                    "host_disk_samples",
                    "host_net_samples",
                    "host_fs_samples",
                ):
                    self._conn.execute(
                        f"DELETE FROM {table} WHERE ts < ?", (fine_before,)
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
