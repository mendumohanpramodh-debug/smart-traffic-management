"""SQLite persistence layer.

Uses thread-local managed SQLite connections so the module is safe to use from
Flask request threads and the video worker at the same time without leaking
file descriptors.  WAL mode keeps readers from blocking the writer.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
import weakref
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

SCHEMA = """
CREATE TABLE IF NOT EXISTS violations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    camera_id TEXT,
    lane_id TEXT,
    type TEXT NOT NULL,
    vehicle_class TEXT,
    confidence REAL,
    bbox TEXT,
    details TEXT,
    snapshot TEXT
);
CREATE INDEX IF NOT EXISTS idx_violations_ts ON violations(ts);
CREATE INDEX IF NOT EXISTS idx_violations_ts_type ON violations(ts, type);

CREATE TABLE IF NOT EXISTS signal_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    lane_id TEXT NOT NULL,
    previous_state TEXT,
    new_state TEXT NOT NULL,
    reason TEXT,
    duration REAL
);
CREATE INDEX IF NOT EXISTS idx_signal_events_ts ON signal_events(ts);

CREATE TABLE IF NOT EXISTS lane_metrics (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    lane_id TEXT NOT NULL,
    vehicle_count INTEGER NOT NULL,
    density_level TEXT
);
CREATE INDEX IF NOT EXISTS idx_lane_metrics_ts ON lane_metrics(ts);
CREATE INDEX IF NOT EXISTS idx_lane_metrics_ts_lane_count ON lane_metrics(ts, lane_id, vehicle_count);

CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    username TEXT,
    role TEXT,
    action TEXT NOT NULL,
    detail TEXT,
    ip TEXT
);
CREATE INDEX IF NOT EXISTS idx_audit_ts ON audit_log(ts);

CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS uploads (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    filename TEXT NOT NULL,
    original_name TEXT,
    frames INTEGER,
    detections INTEGER,
    violations INTEGER,
    output_path TEXT,
    username TEXT
);
CREATE INDEX IF NOT EXISTS idx_uploads_ts ON uploads(ts);
"""


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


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


def _copy_summary(data: dict[str, Any]) -> dict[str, Any]:
    return {
        "window_hours": data["window_hours"],
        "violations": data["violations"],
        "signal_changes": data["signal_changes"],
        "uploads": data["uploads"],
        "violations_by_type": dict(data["violations_by_type"]),
        "average_lane_counts": dict(data["average_lane_counts"]),
    }


class Database:
    def __init__(self, path: str | Path, *, summary_cache_ttl: float = 2.0):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._local = threading.local()
        self._conn_lock = threading.Lock()
        self._connections: weakref.WeakSet[_ManagedConnection] = weakref.WeakSet()
        self._cache_lock = threading.Lock()
        self._summary_cache: dict[int, tuple[float, dict[str, Any]]] = {}
        self._summary_cache_version = 0
        self._summary_cache_ttl = float(summary_cache_ttl)
        self._init()

    def _get_connection(self) -> sqlite3.Connection:
        managed: _ManagedConnection | None = getattr(self._local, "managed", None)
        if managed is not None and not managed.closed:
            return managed.conn
        conn = sqlite3.connect(self.path, timeout=10, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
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

    def close(self) -> None:
        conn_lock = getattr(self, "_conn_lock", None)
        if conn_lock is None:
            return
        with conn_lock:
            connections = list(self._connections)
            self._connections.clear()
        for managed in connections:
            managed.close()
        local = getattr(self, "_local", None)
        if local is not None:
            local.managed = None

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass

    def _init(self) -> None:
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(SCHEMA)

    def _invalidate_summary_cache(self) -> None:
        with self._cache_lock:
            self._summary_cache_version += 1
            self._summary_cache.clear()

    def ping(self) -> bool:
        try:
            with self._connect() as conn:
                conn.execute("SELECT 1").fetchone()
            return True
        except Exception:
            return False

    # -- writes ---------------------------------------------------------
    def log_violation(
        self,
        violation_type: str,
        *,
        lane_id: str | None = None,
        vehicle_class: str | None = None,
        confidence: float | None = None,
        bbox: list | None = None,
        details: dict | None = None,
        snapshot: str | None = None,
        camera_id: str = "cam-1",
    ) -> int:
        with self._connect() as conn:
            cur = conn.execute(
                "INSERT INTO violations (ts, camera_id, lane_id, type, vehicle_class, "
                "confidence, bbox, details, snapshot) VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    utc_now(),
                    camera_id,
                    lane_id,
                    violation_type,
                    vehicle_class,
                    confidence,
                    json.dumps(bbox) if bbox is not None else None,
                    json.dumps(details or {}),
                    snapshot,
                ),
            )
            lastrowid = int(cur.lastrowid)
        self._invalidate_summary_cache()
        return lastrowid

    def log_signal_event(
        self,
        lane_id: str,
        new_state: str,
        *,
        previous_state: str | None = None,
        reason: str = "",
        duration: float | None = None,
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO signal_events (ts, lane_id, previous_state, new_state, reason, duration) "
                "VALUES (?,?,?,?,?,?)",
                (utc_now(), lane_id, previous_state, new_state, reason, duration),
            )
        self._invalidate_summary_cache()

    def log_lane_metrics(self, lane_counts: dict[str, int], levels: dict[str, str]) -> None:
        ts = utc_now()
        rows = [(ts, lane, int(count), levels.get(lane, "")) for lane, count in lane_counts.items()]
        if not rows:
            return
        with self._connect() as conn:
            conn.executemany(
                "INSERT INTO lane_metrics (ts, lane_id, vehicle_count, density_level) VALUES (?,?,?,?)",
                rows,
            )
        self._invalidate_summary_cache()

    def audit(self, username: str | None, role: str | None, action: str, detail: str = "", ip: str = "") -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO audit_log (ts, username, role, action, detail, ip) VALUES (?,?,?,?,?,?)",
                (utc_now(), username, role, action, detail, ip),
            )

    def log_upload(self, **kwargs: Any) -> int:
        fields = ("filename", "original_name", "frames", "detections", "violations", "output_path", "username")
        values = [kwargs.get(f) for f in fields]
        with self._connect() as conn:
            cur = conn.execute(
                f"INSERT INTO uploads (ts, {', '.join(fields)}) VALUES (?, {', '.join('?' for _ in fields)})",
                [utc_now(), *values],
            )
            lastrowid = int(cur.lastrowid)
        self._invalidate_summary_cache()
        return lastrowid

    # -- users ----------------------------------------------------------
    def create_user(self, username: str, password_hash: str, role: str = "viewer") -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO users (username, password_hash, role, created_at) VALUES (?,?,?,?)",
                (username, password_hash, role, utc_now()),
            )

    def get_user(self, username: str) -> dict | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT username, password_hash, role, active FROM users WHERE username=?",
                (username,),
            ).fetchone()
        return dict(row) if row else None

    def list_users(self) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute("SELECT id, username, role, active, created_at FROM users ORDER BY id").fetchall()
        return [dict(r) for r in rows]

    def set_user_active(self, username: str, active: bool) -> bool:
        with self._connect() as conn:
            cur = conn.execute("UPDATE users SET active=? WHERE username=?", (1 if active else 0, username))
            return cur.rowcount > 0

    # -- reads ----------------------------------------------------------
    def recent_violations(self, limit: int = 50) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id, ts, lane_id, type, vehicle_class, confidence, snapshot "
                "FROM violations ORDER BY id DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
        return [dict(r) for r in rows]

    def recent_signals(self, limit: int = 50) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id, ts, lane_id, previous_state, new_state, reason, duration "
                "FROM signal_events ORDER BY id DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
        return [dict(r) for r in rows]

    def recent_audit(self, limit: int = 50) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id, ts, username, role, action, detail, ip FROM audit_log ORDER BY id DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
        return [dict(r) for r in rows]

    def recent_uploads(self, limit: int = 20) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id, ts, filename, original_name, frames, detections, violations, output_path, username "
                "FROM uploads ORDER BY id DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
        return [dict(r) for r in rows]

    def summary(self, hours: int = 24) -> dict:
        now = time.monotonic()
        with self._cache_lock:
            cached = self._summary_cache.get(hours)
            if cached is not None and now < cached[0]:
                return _copy_summary(cached[1])
            version = self._summary_cache_version

        since = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat(timespec="seconds")
        with self._connect() as conn:
            signals = conn.execute("SELECT COUNT(*) FROM signal_events WHERE ts>=?", (since,)).fetchone()[0]
            uploads = conn.execute("SELECT COUNT(*) FROM uploads WHERE ts>=?", (since,)).fetchone()[0]
            by_type = conn.execute(
                "SELECT type, COUNT(*) AS n FROM violations WHERE ts>=? GROUP BY type ORDER BY n DESC",
                (since,),
            ).fetchall()
            by_lane = conn.execute(
                "SELECT lane_id, AVG(vehicle_count) AS avg_count FROM lane_metrics WHERE ts>=? GROUP BY lane_id",
                (since,),
            ).fetchall()

        violations_by_type = {r["type"]: r["n"] for r in by_type}
        result = {
            "window_hours": hours,
            "violations": sum(violations_by_type.values()),
            "signal_changes": signals,
            "uploads": uploads,
            "violations_by_type": violations_by_type,
            "average_lane_counts": {r["lane_id"]: round(r["avg_count"] or 0, 2) for r in by_lane},
        }

        if self._summary_cache_ttl > 0:
            with self._cache_lock:
                if self._summary_cache_version == version:
                    self._summary_cache[hours] = (time.monotonic() + self._summary_cache_ttl, result)

        return _copy_summary(result)

    def purge_older_than(self, days: int = 90) -> int:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")
        removed = 0
        with self._connect() as conn:
            for table in ("violations", "signal_events", "lane_metrics", "audit_log"):
                cur = conn.execute(f"DELETE FROM {table} WHERE ts < ?", (cutoff,))
                removed += cur.rowcount
        self._invalidate_summary_cache()
        return removed
