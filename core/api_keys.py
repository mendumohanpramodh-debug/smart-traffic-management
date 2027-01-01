"""SQLite-backed scoped API key management store for headless integrations.

Keys are generated with ``secrets.token_urlsafe(32)`` prefixed with ``stm_``
and stored exclusively as SHA-256 hex digests.  The raw key is returned once at
creation time and never persisted or logged.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import secrets
import sqlite3
import threading
import uuid
import weakref
from collections.abc import Iterable
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

KEY_PREFIX = "stm_"
KEY_TOKEN_BYTES = 32
KEY_DISPLAY_PREFIX_LEN = 12
_DUMMY_HASH = hashlib.sha256(b"stm_dummy_constant_time_sentinel").hexdigest()

SCHEMA = """
CREATE TABLE IF NOT EXISTS api_keys (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    key_prefix TEXT NOT NULL,
    key_hash TEXT NOT NULL UNIQUE,
    scopes_json TEXT NOT NULL,
    created_by TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT,
    revoked_at TEXT,
    last_used_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_api_keys_key_prefix ON api_keys(key_prefix);
CREATE INDEX IF NOT EXISTS idx_api_keys_key_hash ON api_keys(key_hash);
CREATE INDEX IF NOT EXISTS idx_api_keys_revoked_at ON api_keys(revoked_at);
"""


def _hash_key(raw_key: str) -> str:
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()


def _normalize_now(now: datetime | str | float | int | None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if isinstance(now, datetime):
        if now.tzinfo is None:
            return now.replace(tzinfo=timezone.utc)
        return now.astimezone(timezone.utc)
    if isinstance(now, (int, float)) and not isinstance(now, bool):
        return datetime.fromtimestamp(float(now), tz=timezone.utc)
    if isinstance(now, str):
        parsed = datetime.fromisoformat(now)
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    raise ValueError("now must be a datetime, ISO string, Unix timestamp, or None")


def _to_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


def _parse_iso(ts: str | None) -> datetime | None:
    if not ts:
        return None
    parsed = datetime.fromisoformat(ts)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _normalize_scopes(scopes: Iterable[str]) -> list[str]:
    if scopes is None or isinstance(scopes, (str, bytes)):
        raise ValueError("scopes must be an iterable of non-empty strings")
    result: list[str] = []
    seen: set[str] = set()
    for item in scopes:
        if not isinstance(item, str):
            raise ValueError("each scope must be a string")
        cleaned = item.strip()
        if not cleaned:
            raise ValueError("scope values must be non-empty strings")
        if cleaned not in seen:
            seen.add(cleaned)
            result.append(cleaned)
    return result


def _row_to_metadata(row: sqlite3.Row, *, last_used_at: str | None = None) -> dict[str, Any]:
    return {
        "id": row["id"],
        "name": row["name"],
        "key_prefix": row["key_prefix"],
        "scopes": json.loads(row["scopes_json"]),
        "created_by": row["created_by"],
        "created_at": row["created_at"],
        "expires_at": row["expires_at"],
        "revoked_at": row["revoked_at"],
        "last_used_at": last_used_at if last_used_at is not None else row["last_used_at"],
    }


class _ManagedConnection:
    """Weak-referenceable wrapper that closes its SQLite connection on cleanup."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn
        self.closed = False

    def close(self) -> None:
        if not self.closed:
            self.closed = True
            try:
                self.conn.close()
            except sqlite3.Error:
                pass

    def __del__(self) -> None:
        self.close()


class APIKeyStore:
    """Thread-safe SQLite store for scoped API keys."""

    def __init__(self, db_path: str | Path) -> None:
        self._is_memory = str(db_path) == ":memory:"
        self.db_path = Path(db_path) if not self._is_memory else Path(":memory:")
        if not self._is_memory:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._local = threading.local()
        self._connections: weakref.WeakSet[_ManagedConnection] = weakref.WeakSet()
        self._memory_conn: _ManagedConnection | None = None
        self._init_schema()

    def _open_connection(self) -> sqlite3.Connection:
        target = ":memory:" if self._is_memory else str(self.db_path)
        conn = sqlite3.connect(target, timeout=10.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=10000")
        conn.execute("PRAGMA foreign_keys=ON")
        if not self._is_memory:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
        return conn

    def _get_connection(self) -> sqlite3.Connection:
        if self._is_memory:
            if self._memory_conn is None or self._memory_conn.closed:
                self._memory_conn = _ManagedConnection(self._open_connection())
            return self._memory_conn.conn

        managed: _ManagedConnection | None = getattr(self._local, "managed", None)
        if managed is not None and not managed.closed:
            return managed.conn

        conn = self._open_connection()
        managed = _ManagedConnection(conn)
        self._local.managed = managed
        with self._lock:
            self._connections.add(managed)
        return conn

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            conn = self._get_connection()
            with conn:
                yield conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(SCHEMA)

    def close(self) -> None:
        lock = getattr(self, "_lock", None)
        if lock is None:
            return
        with lock:
            if self._memory_conn is not None:
                self._memory_conn.close()
                self._memory_conn = None
            connections = list(self._connections)
            self._connections.clear()
        for managed in connections:
            managed.close()
        local = getattr(self, "_local", None)
        if local is not None:
            local.managed = None

    def __enter__(self) -> APIKeyStore:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass

    def create_key(
        self,
        name: str,
        scopes: Iterable[str],
        *,
        created_by: str = "system",
        ttl_seconds: float | int | None = None,
        now: datetime | str | float | int | None = None,
    ) -> dict[str, Any]:
        """Generate a new API key, persist only its SHA-256 hash, and return metadata + raw key once."""
        if not isinstance(name, str) or not name.strip():
            raise ValueError("name must be a non-empty string")
        clean_name = name.strip()

        clean_scopes = _normalize_scopes(scopes)

        if not isinstance(created_by, str) or not created_by.strip():
            clean_created_by = "system"
        else:
            clean_created_by = created_by.strip()

        expires_delta: timedelta | None = None
        if ttl_seconds is not None:
            if isinstance(ttl_seconds, bool) or not isinstance(ttl_seconds, (int, float)):
                raise ValueError("ttl_seconds must be a positive number")
            ttl_val = float(ttl_seconds)
            if math.isnan(ttl_val) or math.isinf(ttl_val) or ttl_val <= 0:
                raise ValueError("ttl_seconds must be a positive number")
            expires_delta = timedelta(seconds=ttl_val)

        created_dt = _normalize_now(now)
        created_at = _to_iso(created_dt)
        expires_at = _to_iso(created_dt + expires_delta) if expires_delta is not None else None

        key_id = uuid.uuid4().hex
        raw_key = f"{KEY_PREFIX}{secrets.token_urlsafe(KEY_TOKEN_BYTES)}"
        key_prefix = raw_key[:KEY_DISPLAY_PREFIX_LEN]
        key_hash = _hash_key(raw_key)
        scopes_json = json.dumps(clean_scopes)

        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO api_keys (
                    id, name, key_prefix, key_hash, scopes_json,
                    created_by, created_at, expires_at, revoked_at, last_used_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL)
                """,
                (
                    key_id,
                    clean_name,
                    key_prefix,
                    key_hash,
                    scopes_json,
                    clean_created_by,
                    created_at,
                    expires_at,
                ),
            )

        return {
            "id": key_id,
            "name": clean_name,
            "key_prefix": key_prefix,
            "scopes": clean_scopes,
            "created_by": clean_created_by,
            "created_at": created_at,
            "expires_at": expires_at,
            "revoked_at": None,
            "last_used_at": None,
            "api_key": raw_key,
        }

    def verify_key(
        self,
        raw_key: str,
        *,
        required_scope: str | None = None,
        now: datetime | str | float | int | None = None,
    ) -> dict[str, Any] | None:
        """Verify a raw API key in constant time, enforcing expiry, revocation, and scope.

        Updates ``last_used_at`` and returns key metadata (without hash/raw key) on success,
        or returns ``None`` on any failure.
        """
        if not isinstance(raw_key, str) or not raw_key or not raw_key.startswith(KEY_PREFIX):
            hmac.compare_digest(_hash_key(raw_key if isinstance(raw_key, str) else ""), _DUMMY_HASH)
            return None

        if required_scope is not None:
            if not isinstance(required_scope, str) or not required_scope.strip():
                return None
            required_scope = required_scope.strip()

        candidate_hash = _hash_key(raw_key)
        prefix = raw_key[:KEY_DISPLAY_PREFIX_LEN]
        now_dt = _normalize_now(now)

        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT id, name, key_prefix, key_hash, scopes_json,
                       created_by, created_at, expires_at, revoked_at, last_used_at
                FROM api_keys
                WHERE key_prefix = ?
                """,
                (prefix,),
            ).fetchall()

            matched_row: sqlite3.Row | None = None
            for row in rows:
                if hmac.compare_digest(row["key_hash"], candidate_hash):
                    matched_row = row
                    break

            if matched_row is None:
                hmac.compare_digest(candidate_hash, _DUMMY_HASH)
                return None

            if matched_row["revoked_at"] is not None:
                return None

            expires_dt = _parse_iso(matched_row["expires_at"])
            if expires_dt is not None and now_dt >= expires_dt:
                return None

            scopes = json.loads(matched_row["scopes_json"])
            if required_scope is not None:
                if required_scope not in scopes and "*" not in scopes:
                    return None

            used_at = _to_iso(now_dt)
            conn.execute(
                "UPDATE api_keys SET last_used_at = ? WHERE id = ?",
                (used_at, matched_row["id"]),
            )
            return _row_to_metadata(matched_row, last_used_at=used_at)

    def list_keys(self, include_revoked: bool = False) -> list[dict[str, Any]]:
        """Return metadata for all API keys (never hashes or raw keys)."""
        query = (
            """
            SELECT id, name, key_prefix, scopes_json, created_by,
                   created_at, expires_at, revoked_at, last_used_at
            FROM api_keys
            ORDER BY created_at DESC, id DESC
            """
            if include_revoked
            else """
            SELECT id, name, key_prefix, scopes_json, created_by,
                   created_at, expires_at, revoked_at, last_used_at
            FROM api_keys
            WHERE revoked_at IS NULL
            ORDER BY created_at DESC, id DESC
            """
        )
        with self._connect() as conn:
            rows = conn.execute(query).fetchall()
        return [_row_to_metadata(row) for row in rows]

    def get_key(self, key_id: str) -> dict[str, Any] | None:
        """Return metadata for a single API key by ID (never hashes or raw keys)."""
        if not isinstance(key_id, str) or not key_id:
            return None
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT id, name, key_prefix, scopes_json, created_by,
                       created_at, expires_at, revoked_at, last_used_at
                FROM api_keys
                WHERE id = ?
                """,
                (key_id,),
            ).fetchone()
        return _row_to_metadata(row) if row is not None else None

    def revoke_key(
        self,
        key_id: str,
        *,
        now: datetime | str | float | int | None = None,
    ) -> bool:
        """Revoke an active API key by ID. Returns True if revoked, False if not found or already revoked."""
        if not isinstance(key_id, str) or not key_id:
            return False
        revoked_at = _to_iso(_normalize_now(now))
        with self._connect() as conn:
            cursor = conn.execute(
                "UPDATE api_keys SET revoked_at = ? WHERE id = ? AND revoked_at IS NULL",
                (revoked_at, key_id),
            )
            return cursor.rowcount > 0
