"""Server-side state for the gateway (SQLite).

Every signed-in session is a row here, and the row is authoritative: the
session cookie carries only its opaque id (Starlette signs the cookie but does
not encrypt it, and a copy of it can't be revoked). Logout deletes the row, so
every copy of the cookie dies with it. The row also holds what must not reach
the browser, such as the OAuth refresh token.

Disposable like the backend's read-models (SPEC §14): losing this DB only forces
signed-in users to sign in again; nothing here is a source of truth.
"""

from __future__ import annotations

import pathlib
import sqlite3
import threading
from typing import Any

from ..store import open_db, prepare_private_db
from ..util import utcnow_iso as _now

_SESSIONS = """
    CREATE TABLE IF NOT EXISTS auth_sessions (
      sid TEXT PRIMARY KEY,
      mechanism TEXT NOT NULL,       -- local | oidc
      username TEXT NOT NULL,        -- audited + asserted (oidc: "email (sub …)")
      display TEXT,                  -- oidc: shown in the UI
      role TEXT NOT NULL,
      account TEXT,                  -- local: stamp of the account signed in as
      sub TEXT,                      -- oidc: the subject every refresh must keep
      refresh_token TEXT,            -- oidc: never sent to the browser
      token_expires_at INTEGER,      -- oidc: access-token expiry (epoch s)
      retry_at INTEGER NOT NULL DEFAULT 0,  -- oidc: next refresh try, IdP down
      created_at INTEGER NOT NULL,   -- sign-in time (epoch s), absolute lifetime
      last_seen INTEGER NOT NULL     -- last request (epoch s), idle timeout
    );
"""
_SCHEMA = (
    _SESSIONS
    + """
    CREATE TABLE IF NOT EXISTS auth_audit (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      ts TEXT NOT NULL,
      event TEXT NOT NULL,      -- login.success | login.failure | logout | session.revoked | fleet.config.write | servers.*
      actor TEXT,               -- username / email (attempted, on failure)
      role TEXT,                -- role assigned on a successful login
      mechanism TEXT NOT NULL,  -- local | oidc
      detail TEXT
    );
    CREATE INDEX IF NOT EXISTS idx_auth_audit_ts ON auth_audit(ts);
"""
)
# open_versioned invariant: len(_MIGRATIONS) == _VERSION - _BASELINE. A fresh DB
# executes _SCHEMA directly and jumps to _VERSION; later columns/tables are added
# as deltas appended to _MIGRATIONS with _VERSION bumped.
_VERSION = 3
_BASELINE = 1
_MIGRATIONS: tuple[str, ...] = (
    # v1 → v2: gateway auth-audit log.
    """
    CREATE TABLE IF NOT EXISTS auth_audit (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      ts TEXT NOT NULL,
      event TEXT NOT NULL,
      actor TEXT,
      role TEXT,
      mechanism TEXT NOT NULL,
      detail TEXT
    );
    CREATE INDEX IF NOT EXISTS idx_auth_audit_ts ON auth_audit(ts);
    """,
    # v2 → v3: server-side sessions replace bare refresh tokens (sign in again).
    "DROP TABLE IF EXISTS oauth_tokens;" + _SESSIONS,
)

# Columns update_session may set, and all a new session may set (column names
# are interpolated into SQL, so both are closed lists).
_MUTABLE = frozenset(
    {"role", "refresh_token", "token_expires_at", "retry_at", "last_seen"}
)
_COLUMNS = _MUTABLE | {
    "mechanism",
    "username",
    "display",
    "account",
    "sub",
    "created_at",
}


class GatewayStore:
    """Tiny SQLite store for gateway server-side session state."""

    def __init__(self, path: pathlib.Path | str) -> None:
        self.path = pathlib.Path(path)
        self._lock = threading.Lock()
        prepare_private_db(self.path)
        self._conn = open_db(
            self.path,
            schema=_SCHEMA,
            version=_VERSION,
            migrations=_MIGRATIONS,
            floor=_BASELINE,
            name="gateway.db",
        )

    def create_session(self, sid: str, **fields: Any) -> None:
        if not fields.keys() <= _COLUMNS:
            raise ValueError(f"unknown session fields: {fields.keys() - _COLUMNS}")
        cols = ("sid", *fields)
        with self._lock:
            self._conn.execute(
                f"INSERT INTO auth_sessions ({', '.join(cols)}) "
                f"VALUES ({', '.join('?' * len(cols))})",
                (sid, *fields.values()),
            )
            self._conn.commit()

    def get_session(self, sid: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM auth_sessions WHERE sid = ?", (sid,)
            ).fetchone()
        return dict(row) if row else None

    def update_session(self, sid: str, **fields: Any) -> None:
        if not fields.keys() <= _MUTABLE:
            raise ValueError(f"immutable session fields: {fields.keys() - _MUTABLE}")
        with self._lock:
            self._conn.execute(
                f"UPDATE auth_sessions SET {', '.join(f'{k} = ?' for k in fields)} "
                "WHERE sid = ?",
                (*fields.values(), sid),
            )
            self._conn.commit()

    def delete_session(self, sid: str) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM auth_sessions WHERE sid = ?", (sid,))
            self._conn.commit()

    def prune_sessions(self, *, created_before: int, seen_before: int) -> None:
        """Drop sessions past their absolute lifetime or idle timeout."""
        with self._lock:
            self._conn.execute(
                "DELETE FROM auth_sessions WHERE created_at < ? OR last_seen < ?",
                (created_before, seen_before),
            )
            self._conn.commit()

    def retain_sessions(self, accounts: set[str]) -> int:
        """Drop every session whose account stamp isn't in `accounts` (settings
        it was granted under no longer hold). Returns how many went."""
        marks = ", ".join("?" * len(accounts))
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM auth_sessions WHERE account IS NULL"
                + (f" OR account NOT IN ({marks})" if accounts else " OR 1"),
                tuple(accounts),
            )
            self._conn.commit()
        return cur.rowcount

    def record_auth(
        self,
        event: str,
        *,
        actor: str | None = None,
        role: str | None = None,
        mechanism: str = "local",
        detail: str | None = None,
    ) -> None:
        """Append one gateway auth-audit row (best-effort; never raises)."""
        try:
            with self._lock:
                self._conn.execute(
                    "INSERT INTO auth_audit (ts, event, actor, role, mechanism, detail) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (_now(), event, actor, role, mechanism, detail),
                )
                self._conn.commit()
        except sqlite3.Error:  # auditing must never break the auth path
            pass

    def list_auth_audit(self, *, limit: int = 100) -> list[dict[str, Any]]:
        """Gateway auth-audit rows, newest first."""
        limit = max(1, min(limit, 1000))
        with self._lock:
            rows = self._conn.execute(
                "SELECT ts, event, actor, role, mechanism, detail "
                "FROM auth_audit ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(r) for r in rows]

    def close(self) -> None:
        with self._lock:
            self._conn.close()
