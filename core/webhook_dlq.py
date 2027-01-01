"""Standalone SQLite-backed Dead-Letter Queue (DLQ) for failed webhook deliveries.

This module uses only the Python standard library and stores failed webhook
deliveries in a local SQLite database configured in WAL mode.  All SQL queries
are parameterized and concurrent access across threads is serialized cleanly.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import threading
import time
from typing import Any
import weakref

VALID_STATUSES: frozenset[str] = frozenset({"pending", "succeeded", "dead"})
_ORDERED_STATUSES: tuple[str, ...] = ("pending", "succeeded", "dead")

SCHEMA = """
CREATE TABLE IF NOT EXISTS webhook_dlq (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    delivery_id TEXT NOT NULL,
    endpoint_id TEXT NOT NULL,
    url TEXT NOT NULL,
    event_type TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    last_error TEXT NOT NULL DEFAULT '',
    status_code INTEGER,
    attempts INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('pending', 'succeeded', 'dead')),
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    next_retry_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_webhook_dlq_status_retry
    ON webhook_dlq(status, next_retry_at, id);
CREATE INDEX IF NOT EXISTS idx_webhook_dlq_status_updated
    ON webhook_dlq(status, updated_at);
CREATE INDEX IF NOT EXISTS idx_webhook_dlq_delivery_id
    ON webhook_dlq(delivery_id);
"""

SenderFn = Callable[[dict[str, Any]], tuple[bool, int | None, str | None]]


def _resolve_now(now: float | int | datetime | None) -> float:
    if now is None:
        return time.time()
    if isinstance(now, datetime):
        if now.tzinfo is None:
            return now.replace(tzinfo=timezone.utc).timestamp()
        return now.timestamp()
    return float(now)


def _serialize_payload(payload: Any) -> str:
    if isinstance(payload, str):
        try:
            json.loads(payload)
            return payload
        except json.JSONDecodeError:
            return json.dumps(payload)
    return json.dumps(payload, sort_keys=True, default=str)


def _deserialize_payload(payload_json: str) -> Any:
    try:
        return json.loads(payload_json)
    except json.JSONDecodeError:
        return payload_json


def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    payload_json = row["payload_json"]
    return {
        "id": row["id"],
        "delivery_id": row["delivery_id"],
        "endpoint_id": row["endpoint_id"],
        "url": row["url"],
        "event_type": row["event_type"],
        "payload_json": payload_json,
        "payload": _deserialize_payload(payload_json),
        "last_error": row["last_error"],
        "status_code": row["status_code"],
        "attempts": row["attempts"],
        "max_attempts": row["max_attempts"],
        "status": row["status"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "next_retry_at": row["next_retry_at"],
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


class WebhookDLQ:
    """Thread-safe SQLite-backed Dead-Letter Queue for failed webhook deliveries."""

    def __init__(
        self,
        db_path: str | Path,
        *,
        max_replay_attempts: int = 5,
        base_backoff_seconds: float = 30.0,
        max_backoff_seconds: float = 3600.0,
    ) -> None:
        if max_replay_attempts < 1:
            raise ValueError("max_replay_attempts must be >= 1")
        if base_backoff_seconds < 0:
            raise ValueError("base_backoff_seconds must be >= 0")
        if max_backoff_seconds < 0:
            raise ValueError("max_backoff_seconds must be >= 0")

        self._is_memory = str(db_path) == ":memory:"
        self.db_path: str | Path = ":memory:" if self._is_memory else Path(db_path)
        if not self._is_memory:
            assert isinstance(self.db_path, Path)
            self.db_path.parent.mkdir(parents=True, exist_ok=True)

        self.max_replay_attempts = int(max_replay_attempts)
        self.base_backoff_seconds = float(base_backoff_seconds)
        self.max_backoff_seconds = float(max_backoff_seconds)

        self._lock = threading.RLock()
        self._local = threading.local()
        self._conn_lock = threading.Lock()
        self._connections: weakref.WeakSet[_ManagedConnection] = weakref.WeakSet()
        self._shared_memory_conn: _ManagedConnection | None = None

        self._init_db()

    def _open_connection(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=30.0,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA synchronous=NORMAL")
        if not self._is_memory:
            conn.execute("PRAGMA journal_mode=WAL")
        return conn

    def _get_connection(self) -> sqlite3.Connection:
        if self._is_memory:
            with self._conn_lock:
                if self._shared_memory_conn is None or self._shared_memory_conn.closed:
                    managed = _ManagedConnection(self._open_connection())
                    self._shared_memory_conn = managed
                    self._connections.add(managed)
                return self._shared_memory_conn.conn

        managed: _ManagedConnection | None = getattr(self._local, "managed", None)
        if managed is not None and not managed.closed:
            return managed.conn

        conn = self._open_connection()
        managed = _ManagedConnection(conn)
        self._local.managed = managed
        with self._conn_lock:
            self._connections.add(managed)
        return conn

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = self._get_connection()
        with conn:
            yield conn

    def _init_db(self) -> None:
        with self._lock:
            with self._connect() as conn:
                if not self._is_memory:
                    conn.execute("PRAGMA journal_mode=WAL")
                conn.executescript(SCHEMA)

    def close(self) -> None:
        """Close all managed SQLite connections associated with this DLQ."""
        conn_lock = getattr(self, "_conn_lock", None)
        if conn_lock is None:
            return
        with conn_lock:
            connections = list(self._connections)
            self._connections.clear()
            self._shared_memory_conn = None
        for managed in connections:
            managed.close()
        local = getattr(self, "_local", None)
        if local is not None:
            local.managed = None

    def __enter__(self) -> WebhookDLQ:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass

    def _compute_backoff(self, attempts: int) -> float:
        exponent = max(0, attempts - 1)
        delay = self.base_backoff_seconds * (2**exponent)
        return min(self.max_backoff_seconds, float(delay))

    def enqueue(
        self,
        delivery_id: str,
        endpoint_id: str,
        url: str,
        event_type: str,
        payload: Any,
        *,
        error: str = "",
        status_code: int | None = None,
        now: float | int | datetime | None = None,
        next_retry_at: float | int | datetime | None = None,
    ) -> dict[str, Any]:
        """Enqueue a failed webhook delivery for future replay."""
        ts = _resolve_now(now)
        retry_ts = ts if next_retry_at is None else _resolve_now(next_retry_at)
        payload_json = _serialize_payload(payload)
        last_error = "" if error is None else str(error)

        with self._lock:
            with self._connect() as conn:
                cur = conn.execute(
                    """
                    INSERT INTO webhook_dlq (
                        delivery_id,
                        endpoint_id,
                        url,
                        event_type,
                        payload_json,
                        last_error,
                        status_code,
                        attempts,
                        max_attempts,
                        status,
                        created_at,
                        updated_at,
                        next_retry_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        str(delivery_id),
                        str(endpoint_id),
                        str(url),
                        str(event_type),
                        payload_json,
                        last_error,
                        status_code,
                        0,
                        self.max_replay_attempts,
                        "pending",
                        ts,
                        ts,
                        retry_ts,
                    ),
                )
                row = conn.execute(
                    "SELECT * FROM webhook_dlq WHERE id = ?",
                    (cur.lastrowid,),
                ).fetchone()
                assert row is not None
                return _row_to_dict(row)

    def list_entries(
        self,
        *,
        status: str | None = "pending",
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """List DLQ entries filtered by status (or all statuses when status is None)."""
        if limit < 0:
            raise ValueError("limit must be >= 0")
        if status is not None and status not in VALID_STATUSES:
            raise ValueError(f"Invalid status {status!r}; expected one of {sorted(VALID_STATUSES)}")
        if limit == 0:
            return []

        with self._lock:
            with self._connect() as conn:
                if status is None:
                    rows = conn.execute(
                        """
                        SELECT * FROM webhook_dlq
                        ORDER BY next_retry_at ASC, id ASC
                        LIMIT ?
                        """,
                        (int(limit),),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        """
                        SELECT * FROM webhook_dlq
                        WHERE status = ?
                        ORDER BY next_retry_at ASC, id ASC
                        LIMIT ?
                        """,
                        (status, int(limit)),
                    ).fetchall()
                return [_row_to_dict(row) for row in rows]

    def replay_batch(
        self,
        sender_fn: SenderFn,
        *,
        limit: int = 20,
        now: float | int | datetime | None = None,
    ) -> dict[str, int]:
        """Replay up to ``limit`` due pending entries using ``sender_fn``.

        ``sender_fn(entry)`` must return ``(ok, status_code, error)``.
        """
        if limit < 0:
            raise ValueError("limit must be >= 0")

        summary = {
            "processed": 0,
            "succeeded": 0,
            "rescheduled": 0,
            "dead": 0,
        }
        if limit == 0:
            return summary

        ts = _resolve_now(now)

        with self._lock:
            with self._connect() as conn:
                rows = conn.execute(
                    """
                    SELECT * FROM webhook_dlq
                    WHERE status = 'pending' AND next_retry_at <= ?
                    ORDER BY next_retry_at ASC, id ASC
                    LIMIT ?
                    """,
                    (ts, int(limit)),
                ).fetchall()

            entries = [_row_to_dict(row) for row in rows]
            if not entries:
                return summary

            updates: list[tuple[Any, ...]] = []
            for entry in entries:
                summary["processed"] += 1
                try:
                    ok, status_code, error = sender_fn(entry)
                except Exception as exc:
                    ok = False
                    status_code = None
                    error = f"{type(exc).__name__}: {exc}"

                new_attempts = int(entry["attempts"]) + 1
                err_msg = "" if error is None else str(error)

                if ok:
                    summary["succeeded"] += 1
                    updates.append(
                        (
                            "succeeded",
                            new_attempts,
                            status_code,
                            err_msg,
                            ts,
                            entry["next_retry_at"],
                            entry["id"],
                        )
                    )
                elif new_attempts >= int(entry["max_attempts"]):
                    summary["dead"] += 1
                    updates.append(
                        (
                            "dead",
                            new_attempts,
                            status_code,
                            err_msg,
                            ts,
                            ts,
                            entry["id"],
                        )
                    )
                else:
                    backoff = self._compute_backoff(new_attempts)
                    summary["rescheduled"] += 1
                    updates.append(
                        (
                            "pending",
                            new_attempts,
                            status_code,
                            err_msg,
                            ts,
                            ts + backoff,
                            entry["id"],
                        )
                    )

            with self._connect() as conn:
                conn.executemany(
                    """
                    UPDATE webhook_dlq
                    SET status = ?,
                        attempts = ?,
                        status_code = ?,
                        last_error = ?,
                        updated_at = ?,
                        next_retry_at = ?
                    WHERE id = ?
                    """,
                    updates,
                )

        return summary

    def purge(
        self,
        *,
        older_than_seconds: float,
        statuses: Iterable[str] = ("succeeded", "dead"),
        now: float | int | datetime | None = None,
    ) -> int:
        """Delete entries in ``statuses`` whose ``updated_at`` is older than the cutoff."""
        if older_than_seconds < 0:
            raise ValueError("older_than_seconds must be >= 0")

        status_tuple = tuple(statuses)
        if not status_tuple:
            return 0
        invalid = [s for s in status_tuple if s not in VALID_STATUSES]
        if invalid:
            raise ValueError(f"Invalid statuses {invalid!r}; expected subset of {sorted(VALID_STATUSES)}")

        ts = _resolve_now(now)
        cutoff = ts - float(older_than_seconds)
        placeholders = ", ".join("?" for _ in status_tuple)

        with self._lock:
            with self._connect() as conn:
                cur = conn.execute(
                    f"DELETE FROM webhook_dlq WHERE status IN ({placeholders}) AND updated_at <= ?",
                    (*status_tuple, cutoff),
                )
                return int(cur.rowcount)

    def stats(self) -> dict[str, int]:
        """Return entry counts grouped by status."""
        counts = {status: 0 for status in _ORDERED_STATUSES}
        with self._lock:
            with self._connect() as conn:
                rows = conn.execute(
                    "SELECT status, COUNT(*) AS cnt FROM webhook_dlq GROUP BY status"
                ).fetchall()
        for row in rows:
            status = row["status"]
            if status in counts:
                counts[status] = int(row["cnt"])
        return counts
