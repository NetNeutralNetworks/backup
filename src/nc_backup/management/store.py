"""Server-side state for the management gateway (SQLite).

Holds only what must not live in the browser. The signed session cookie is
readable by the client (Starlette signs, it does not encrypt), so the OAuth
refresh token — a long-lived credential — is kept here instead, keyed by an
opaque session id the cookie carries. The refresh token never leaves the
gateway.

Disposable like the backend's read-models (SPEC §14): losing this DB only forces
active OAuth users to re-authenticate; nothing here is a source of truth.
"""

from __future__ import annotations

import pathlib
import sqlite3
import threading
from datetime import datetime, timezone

from ..store import open_versioned

_SCHEMA = """
    CREATE TABLE IF NOT EXISTS oauth_tokens (
      sid TEXT PRIMARY KEY,
      refresh_token TEXT NOT NULL,
      updated_at TEXT NOT NULL
    );
"""
# open_versioned invariant: len(_MIGRATIONS) == _VERSION - _BASELINE. A fresh DB
# executes _SCHEMA directly and jumps to _VERSION; later columns/tables are added
# as deltas appended to _MIGRATIONS with _VERSION bumped.
_VERSION = 1
_BASELINE = 1
_MIGRATIONS: tuple[str, ...] = ()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class GatewayStore:
    """Tiny SQLite store for gateway server-side session state."""

    def __init__(self, path: pathlib.Path | str) -> None:
        self.path = pathlib.Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        with self._lock:
            open_versioned(
                self._conn,
                schema=_SCHEMA,
                version=_VERSION,
                migrations=_MIGRATIONS,
                floor=_BASELINE,
                name="management.db",
            )

    def put_refresh_token(self, sid: str, refresh_token: str) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO oauth_tokens (sid, refresh_token, updated_at) "
                "VALUES (?, ?, ?) ON CONFLICT(sid) DO UPDATE SET "
                "refresh_token = excluded.refresh_token, "
                "updated_at = excluded.updated_at",
                (sid, refresh_token, _now()),
            )
            self._conn.commit()

    def get_refresh_token(self, sid: str) -> str | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT refresh_token FROM oauth_tokens WHERE sid = ?", (sid,)
            ).fetchone()
        return row["refresh_token"] if row else None

    def delete_session(self, sid: str) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM oauth_tokens WHERE sid = ?", (sid,))
            self._conn.commit()

    def prune_before(self, cutoff_iso: str) -> None:
        """Drop refresh tokens untouched since `cutoff_iso` (dead sessions)."""
        with self._lock:
            self._conn.execute(
                "DELETE FROM oauth_tokens WHERE updated_at < ?", (cutoff_iso,)
            )
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()
