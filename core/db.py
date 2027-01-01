"""SQLite persistence layer.

Uses thread-local managed SQLite connections so the module is safe to use from
Flask request threads and the video worker at the same time without leaking
file descriptors.  WAL mode keeps readers from blocking the writer.
"""

from __future__ import annotations

import hashlib
import json
import secrets
import sqlite3
import threading
import time
import weakref
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

VALID_VIOLATION_STATUSES = ("pending", "confirmed", "false_positive")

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
    snapshot TEXT,
    status TEXT NOT NULL DEFAULT 'pending',
    reviewed_by TEXT,
    reviewed_at TEXT,
    notes TEXT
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

CREATE TABLE IF NOT EXISTS sessions (
    session_id TEXT PRIMARY KEY,
    username TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    revoked_at TEXT,
    FOREIGN KEY (username) REFERENCES users(username) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_sessions_username ON sessions(username);
CREATE INDEX IF NOT EXISTS idx_sessions_expires_at ON sessions(expires_at);

CREATE TABLE IF NOT EXISTS hourly_lane_metrics (
    hour_ts TEXT NOT NULL,
    lane_id TEXT NOT NULL,
    vehicle_count_sum INTEGER NOT NULL DEFAULT 0,
    sample_count INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (hour_ts, lane_id)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS hourly_violations (
    hour_ts TEXT NOT NULL,
    type TEXT NOT NULL,
    violation_count INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (hour_ts, type)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS hourly_signal_events (
    hour_ts TEXT PRIMARY KEY,
    event_count INTEGER NOT NULL DEFAULT 0
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS hourly_uploads (
    hour_ts TEXT PRIMARY KEY,
    upload_count INTEGER NOT NULL DEFAULT 0
) WITHOUT ROWID;

CREATE TRIGGER IF NOT EXISTS trg_violations_after_update
AFTER UPDATE OF ts, type ON violations
WHEN OLD.ts != NEW.ts OR OLD.type != NEW.type
BEGIN
    UPDATE hourly_violations
    SET violation_count = violation_count - 1
    WHERE hour_ts = substr(OLD.ts, 1, 13) || ':00:00+00:00'
      AND type = OLD.type;
    DELETE FROM hourly_violations
    WHERE hour_ts = substr(OLD.ts, 1, 13) || ':00:00+00:00'
      AND type = OLD.type
      AND violation_count <= 0;
    INSERT INTO hourly_violations (hour_ts, type, violation_count)
    VALUES (substr(NEW.ts, 1, 13) || ':00:00+00:00', NEW.type, 1)
    ON CONFLICT(hour_ts, type) DO UPDATE
    SET violation_count = violation_count + 1;
END;

CREATE TRIGGER IF NOT EXISTS trg_signal_events_after_update
AFTER UPDATE OF ts ON signal_events
WHEN OLD.ts != NEW.ts
BEGIN
    UPDATE hourly_signal_events
    SET event_count = event_count - 1
    WHERE hour_ts = substr(OLD.ts, 1, 13) || ':00:00+00:00';
    DELETE FROM hourly_signal_events
    WHERE hour_ts = substr(OLD.ts, 1, 13) || ':00:00+00:00'
      AND event_count <= 0;
    INSERT INTO hourly_signal_events (hour_ts, event_count)
    VALUES (substr(NEW.ts, 1, 13) || ':00:00+00:00', 1)
    ON CONFLICT(hour_ts) DO UPDATE
    SET event_count = event_count + 1;
END;

CREATE TRIGGER IF NOT EXISTS trg_uploads_after_update
AFTER UPDATE OF ts ON uploads
WHEN OLD.ts != NEW.ts
BEGIN
    UPDATE hourly_uploads
    SET upload_count = upload_count - 1
    WHERE hour_ts = substr(OLD.ts, 1, 13) || ':00:00+00:00';
    DELETE FROM hourly_uploads
    WHERE hour_ts = substr(OLD.ts, 1, 13) || ':00:00+00:00'
      AND upload_count <= 0;
    INSERT INTO hourly_uploads (hour_ts, upload_count)
    VALUES (substr(NEW.ts, 1, 13) || ':00:00+00:00', 1)
    ON CONFLICT(hour_ts) DO UPDATE
    SET upload_count = upload_count + 1;
END;

CREATE TRIGGER IF NOT EXISTS trg_lane_metrics_after_update
AFTER UPDATE OF ts, lane_id, vehicle_count ON lane_metrics
WHEN OLD.ts != NEW.ts OR OLD.lane_id != NEW.lane_id OR OLD.vehicle_count != NEW.vehicle_count
BEGIN
    UPDATE hourly_lane_metrics
    SET vehicle_count_sum = vehicle_count_sum - OLD.vehicle_count,
        sample_count = sample_count - 1
    WHERE hour_ts = substr(OLD.ts, 1, 13) || ':00:00+00:00'
      AND lane_id = OLD.lane_id;
    DELETE FROM hourly_lane_metrics
    WHERE hour_ts = substr(OLD.ts, 1, 13) || ':00:00+00:00'
      AND lane_id = OLD.lane_id
      AND sample_count <= 0;
    INSERT INTO hourly_lane_metrics (hour_ts, lane_id, vehicle_count_sum, sample_count)
    VALUES (substr(NEW.ts, 1, 13) || ':00:00+00:00', NEW.lane_id, NEW.vehicle_count, 1)
    ON CONFLICT(hour_ts, lane_id) DO UPDATE
    SET vehicle_count_sum = vehicle_count_sum + excluded.vehicle_count_sum,
        sample_count = sample_count + excluded.sample_count;
END;

CREATE TABLE IF NOT EXISTS webhook_rules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    url TEXT NOT NULL,
    events TEXT NOT NULL,
    secret TEXT NOT NULL DEFAULT '',
    cooldown_seconds INTEGER NOT NULL DEFAULT 60,
    enabled INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS webhook_deliveries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    rule_id INTEGER,
    rule_name TEXT NOT NULL,
    event_type TEXT NOT NULL,
    target_url TEXT NOT NULL,
    status TEXT NOT NULL,
    http_status INTEGER,
    attempts INTEGER NOT NULL DEFAULT 1,
    error TEXT,
    duration_ms INTEGER,
    FOREIGN KEY (rule_id) REFERENCES webhook_rules(id) ON DELETE SET NULL
);
CREATE INDEX IF NOT EXISTS idx_webhook_deliveries_ts ON webhook_deliveries(ts);
CREATE INDEX IF NOT EXISTS idx_webhook_deliveries_rule_id ON webhook_deliveries(rule_id);
"""


def _hash_session_id(session_id: str) -> str:
    return hashlib.sha256(session_id.encode("utf-8")).hexdigest()


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _hour_bucket(ts: str) -> str:
    return f"{ts[:13]}:00:00+00:00"


def _next_hour_bucket(ts: str) -> str:
    dt = datetime.fromisoformat(_hour_bucket(ts)) + timedelta(hours=1)
    return dt.isoformat(timespec="seconds")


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
            self._migrate_violations(conn)
            self._backfill_rollups(conn)

    def _migrate_violations(self, conn: sqlite3.Connection) -> None:
        """Idempotently add review workflow columns and indexes to existing databases."""
        existing = {row["name"] for row in conn.execute("PRAGMA table_info(violations)").fetchall()}
        migrations = (
            ("status", "ALTER TABLE violations ADD COLUMN status TEXT NOT NULL DEFAULT 'pending'"),
            ("reviewed_by", "ALTER TABLE violations ADD COLUMN reviewed_by TEXT"),
            ("reviewed_at", "ALTER TABLE violations ADD COLUMN reviewed_at TEXT"),
            ("notes", "ALTER TABLE violations ADD COLUMN notes TEXT"),
        )
        for column, ddl in migrations:
            if column not in existing:
                conn.execute(ddl)
        conn.execute("UPDATE violations SET status = 'pending' WHERE status IS NULL OR status = ''")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_violations_status_ts ON violations(status, ts)")

    def _backfill_rollups(self, conn: sqlite3.Connection) -> None:
        """Idempotently populate hourly rollup tables when upgrading an existing DB."""
        if (
            conn.execute("SELECT 1 FROM hourly_lane_metrics LIMIT 1").fetchone() is None
            and conn.execute("SELECT 1 FROM lane_metrics LIMIT 1").fetchone() is not None
        ):
            conn.execute(
                "INSERT INTO hourly_lane_metrics (hour_ts, lane_id, vehicle_count_sum, sample_count) "
                "SELECT substr(ts, 1, 13) || ':00:00+00:00' AS hour_ts, lane_id, "
                "SUM(vehicle_count), COUNT(*) "
                "FROM lane_metrics GROUP BY hour_ts, lane_id "
                "ON CONFLICT(hour_ts, lane_id) DO NOTHING"
            )
        if (
            conn.execute("SELECT 1 FROM hourly_violations LIMIT 1").fetchone() is None
            and conn.execute("SELECT 1 FROM violations LIMIT 1").fetchone() is not None
        ):
            conn.execute(
                "INSERT INTO hourly_violations (hour_ts, type, violation_count) "
                "SELECT substr(ts, 1, 13) || ':00:00+00:00' AS hour_ts, type, COUNT(*) "
                "FROM violations GROUP BY hour_ts, type "
                "ON CONFLICT(hour_ts, type) DO NOTHING"
            )
        if (
            conn.execute("SELECT 1 FROM hourly_signal_events LIMIT 1").fetchone() is None
            and conn.execute("SELECT 1 FROM signal_events LIMIT 1").fetchone() is not None
        ):
            conn.execute(
                "INSERT INTO hourly_signal_events (hour_ts, event_count) "
                "SELECT substr(ts, 1, 13) || ':00:00+00:00' AS hour_ts, COUNT(*) "
                "FROM signal_events GROUP BY hour_ts "
                "ON CONFLICT(hour_ts) DO NOTHING"
            )
        if (
            conn.execute("SELECT 1 FROM hourly_uploads LIMIT 1").fetchone() is None
            and conn.execute("SELECT 1 FROM uploads LIMIT 1").fetchone() is not None
        ):
            conn.execute(
                "INSERT INTO hourly_uploads (hour_ts, upload_count) "
                "SELECT substr(ts, 1, 13) || ':00:00+00:00' AS hour_ts, COUNT(*) "
                "FROM uploads GROUP BY hour_ts "
                "ON CONFLICT(hour_ts) DO NOTHING"
            )

    def rebuild_rollups(self) -> None:
        """Atomically rebuild all hourly rollup tables from raw rows."""
        with self._connect() as conn:
            conn.execute("DELETE FROM hourly_lane_metrics")
            conn.execute(
                "INSERT INTO hourly_lane_metrics (hour_ts, lane_id, vehicle_count_sum, sample_count) "
                "SELECT substr(ts, 1, 13) || ':00:00+00:00' AS hour_ts, lane_id, "
                "SUM(vehicle_count), COUNT(*) "
                "FROM lane_metrics GROUP BY hour_ts, lane_id"
            )
            conn.execute("DELETE FROM hourly_violations")
            conn.execute(
                "INSERT INTO hourly_violations (hour_ts, type, violation_count) "
                "SELECT substr(ts, 1, 13) || ':00:00+00:00' AS hour_ts, type, COUNT(*) "
                "FROM violations GROUP BY hour_ts, type"
            )
            conn.execute("DELETE FROM hourly_signal_events")
            conn.execute(
                "INSERT INTO hourly_signal_events (hour_ts, event_count) "
                "SELECT substr(ts, 1, 13) || ':00:00+00:00' AS hour_ts, COUNT(*) "
                "FROM signal_events GROUP BY hour_ts"
            )
            conn.execute("DELETE FROM hourly_uploads")
            conn.execute(
                "INSERT INTO hourly_uploads (hour_ts, upload_count) "
                "SELECT substr(ts, 1, 13) || ':00:00+00:00' AS hour_ts, COUNT(*) "
                "FROM uploads GROUP BY hour_ts"
            )
        self._invalidate_summary_cache()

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
        ts = utc_now()
        hour_ts = _hour_bucket(ts)
        with self._connect() as conn:
            cur = conn.execute(
                "INSERT INTO violations (ts, camera_id, lane_id, type, vehicle_class, "
                "confidence, bbox, details, snapshot) VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    ts,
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
            conn.execute(
                "INSERT INTO hourly_violations (hour_ts, type, violation_count) VALUES (?, ?, 1) "
                "ON CONFLICT(hour_ts, type) DO UPDATE SET violation_count = violation_count + 1",
                (hour_ts, violation_type),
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
        ts = utc_now()
        hour_ts = _hour_bucket(ts)
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO signal_events (ts, lane_id, previous_state, new_state, reason, duration) "
                "VALUES (?,?,?,?,?,?)",
                (ts, lane_id, previous_state, new_state, reason, duration),
            )
            conn.execute(
                "INSERT INTO hourly_signal_events (hour_ts, event_count) VALUES (?, 1) "
                "ON CONFLICT(hour_ts) DO UPDATE SET event_count = event_count + 1",
                (hour_ts,),
            )
        self._invalidate_summary_cache()

    def log_lane_metrics(self, lane_counts: dict[str, int], levels: dict[str, str]) -> None:
        ts = utc_now()
        rows = [(ts, lane, int(count), levels.get(lane, "")) for lane, count in lane_counts.items()]
        if not rows:
            return
        hour_ts = _hour_bucket(ts)
        rollup_rows = [(hour_ts, lane, int(count)) for lane, count in lane_counts.items()]
        with self._connect() as conn:
            conn.executemany(
                "INSERT INTO lane_metrics (ts, lane_id, vehicle_count, density_level) VALUES (?,?,?,?)",
                rows,
            )
            conn.executemany(
                "INSERT INTO hourly_lane_metrics (hour_ts, lane_id, vehicle_count_sum, sample_count) "
                "VALUES (?, ?, ?, 1) "
                "ON CONFLICT(hour_ts, lane_id) DO UPDATE SET "
                "vehicle_count_sum = vehicle_count_sum + excluded.vehicle_count_sum, "
                "sample_count = sample_count + excluded.sample_count",
                rollup_rows,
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
        ts = utc_now()
        hour_ts = _hour_bucket(ts)
        with self._connect() as conn:
            cur = conn.execute(
                f"INSERT INTO uploads (ts, {', '.join(fields)}) VALUES (?, {', '.join('?' for _ in fields)})",
                [ts, *values],
            )
            conn.execute(
                "INSERT INTO hourly_uploads (hour_ts, upload_count) VALUES (?, 1) "
                "ON CONFLICT(hour_ts) DO UPDATE SET upload_count = upload_count + 1",
                (hour_ts,),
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
            if cur.rowcount > 0 and not active:
                conn.execute(
                    "UPDATE sessions SET revoked_at=? WHERE username=? AND revoked_at IS NULL",
                    (utc_now(), username),
                )
            return cur.rowcount > 0

    # -- sessions -------------------------------------------------------
    def create_session(self, username: str, ttl: int | float | timedelta = 8 * 3600) -> str:
        raw_sid = secrets.token_urlsafe(32)
        now = datetime.now(timezone.utc)
        delta = ttl if isinstance(ttl, timedelta) else timedelta(seconds=float(ttl))
        created_at = now.isoformat(timespec="seconds")
        expires_at = (now + delta).isoformat(timespec="seconds")
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO sessions (session_id, username, created_at, expires_at, revoked_at) "
                "VALUES (?,?,?,?,NULL)",
                (_hash_session_id(raw_sid), username, created_at, expires_at),
            )
        return raw_sid

    def get_active_session(self, session_id: str | None) -> dict | None:
        if not session_id or not isinstance(session_id, str):
            return None
        with self._connect() as conn:
            row = conn.execute(
                "SELECT s.session_id, s.username, s.created_at, s.expires_at, s.revoked_at, "
                "u.role, u.active "
                "FROM sessions s "
                "JOIN users u ON u.username = s.username "
                "WHERE s.session_id = ? "
                "AND s.revoked_at IS NULL "
                "AND s.expires_at > ? "
                "AND u.active = 1",
                (_hash_session_id(session_id), utc_now()),
            ).fetchone()
        return dict(row) if row else None

    def revoke_session(self, session_id: str | None) -> bool:
        if not session_id or not isinstance(session_id, str):
            return False
        with self._connect() as conn:
            cur = conn.execute(
                "UPDATE sessions SET revoked_at=? WHERE session_id=? AND revoked_at IS NULL",
                (utc_now(), _hash_session_id(session_id)),
            )
            return cur.rowcount > 0

    def revoke_user_sessions(self, username: str) -> int:
        with self._connect() as conn:
            cur = conn.execute(
                "UPDATE sessions SET revoked_at=? WHERE username=? AND revoked_at IS NULL",
                (utc_now(), username),
            )
            return cur.rowcount

    def purge_expired_sessions(self) -> int:
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM sessions WHERE expires_at <= ?", (utc_now(),))
            return cur.rowcount

    # -- webhooks & alert deliveries ------------------------------------
    @staticmethod
    def _decode_webhook_rule(row: sqlite3.Row) -> dict:
        item = dict(row)
        try:
            events = json.loads(item.get("events") or "[]")
            if not isinstance(events, list):
                events = []
        except (TypeError, ValueError):
            events = []
        item["events"] = [str(e) for e in events]
        item["enabled"] = bool(item.get("enabled", 1))
        item["cooldown_seconds"] = int(item.get("cooldown_seconds", 60))
        return item

    def create_webhook_rule(
        self,
        name: str,
        url: str,
        events: list[str],
        *,
        secret: str = "",
        cooldown_seconds: int = 60,
        enabled: bool = True,
    ) -> dict:
        now = utc_now()
        with self._connect() as conn:
            cur = conn.execute(
                "INSERT INTO webhook_rules (name, url, events, secret, cooldown_seconds, enabled, created_at, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (
                    name,
                    url,
                    json.dumps(list(events)),
                    secret or "",
                    max(0, int(cooldown_seconds)),
                    1 if enabled else 0,
                    now,
                    now,
                ),
            )
            rule_id = int(cur.lastrowid)
            row = conn.execute(
                "SELECT id, name, url, events, secret, cooldown_seconds, enabled, created_at, updated_at "
                "FROM webhook_rules WHERE id = ?",
                (rule_id,),
            ).fetchone()
        return self._decode_webhook_rule(row)

    def get_webhook_rule(self, rule_id: int) -> dict | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT id, name, url, events, secret, cooldown_seconds, enabled, created_at, updated_at "
                "FROM webhook_rules WHERE id = ?",
                (int(rule_id),),
            ).fetchone()
        return self._decode_webhook_rule(row) if row else None

    def list_webhook_rules(self, *, enabled_only: bool = False) -> list[dict]:
        sql = (
            "SELECT id, name, url, events, secret, cooldown_seconds, enabled, created_at, updated_at "
            "FROM webhook_rules"
        )
        if enabled_only:
            sql += " WHERE enabled = 1"
        sql += " ORDER BY id DESC"
        with self._connect() as conn:
            rows = conn.execute(sql).fetchall()
        return [self._decode_webhook_rule(r) for r in rows]

    def update_webhook_rule(
        self,
        rule_id: int,
        *,
        name: str | None = None,
        url: str | None = None,
        events: list[str] | None = None,
        secret: str | None = None,
        cooldown_seconds: int | None = None,
        enabled: bool | None = None,
    ) -> dict | None:
        updates: list[str] = []
        params: list[Any] = []
        if name is not None:
            updates.append("name = ?")
            params.append(name)
        if url is not None:
            updates.append("url = ?")
            params.append(url)
        if events is not None:
            updates.append("events = ?")
            params.append(json.dumps(list(events)))
        if secret is not None:
            updates.append("secret = ?")
            params.append(secret)
        if cooldown_seconds is not None:
            updates.append("cooldown_seconds = ?")
            params.append(max(0, int(cooldown_seconds)))
        if enabled is not None:
            updates.append("enabled = ?")
            params.append(1 if enabled else 0)
        if not updates:
            return self.get_webhook_rule(rule_id)

        updates.append("updated_at = ?")
        params.append(utc_now())
        params.append(int(rule_id))

        with self._connect() as conn:
            cur = conn.execute(
                f"UPDATE webhook_rules SET {', '.join(updates)} WHERE id = ?",
                params,
            )
            if cur.rowcount == 0:
                return None
            row = conn.execute(
                "SELECT id, name, url, events, secret, cooldown_seconds, enabled, created_at, updated_at "
                "FROM webhook_rules WHERE id = ?",
                (int(rule_id),),
            ).fetchone()
        return self._decode_webhook_rule(row) if row else None

    def delete_webhook_rule(self, rule_id: int) -> bool:
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM webhook_rules WHERE id = ?", (int(rule_id),))
            return cur.rowcount > 0

    def log_webhook_delivery(
        self,
        rule_id: int | None,
        rule_name: str,
        event_type: str,
        target_url: str,
        status: str,
        *,
        http_status: int | None = None,
        attempts: int = 1,
        error: str = "",
        duration_ms: int | None = None,
    ) -> int:
        with self._connect() as conn:
            cur = conn.execute(
                "INSERT INTO webhook_deliveries "
                "(ts, rule_id, rule_name, event_type, target_url, status, http_status, attempts, error, duration_ms) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    utc_now(),
                    int(rule_id) if rule_id is not None else None,
                    rule_name,
                    event_type,
                    target_url,
                    status,
                    int(http_status) if http_status is not None else None,
                    max(1, int(attempts)),
                    (error or "")[:500] or None,
                    int(duration_ms) if duration_ms is not None else None,
                ),
            )
            return int(cur.lastrowid)

    def recent_webhook_deliveries(self, limit: int = 50, *, rule_id: int | None = None) -> list[dict]:
        sql = (
            "SELECT id, ts, rule_id, rule_name, event_type, target_url, status, "
            "http_status, attempts, error, duration_ms "
            "FROM webhook_deliveries"
        )
        params: list[Any] = []
        if rule_id is not None:
            sql += " WHERE rule_id = ?"
            params.append(int(rule_id))
        sql += " ORDER BY id DESC LIMIT ?"
        params.append(int(limit))
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    # -- reads ----------------------------------------------------------
    def get_violation(self, violation_id: int) -> dict | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT id, ts, camera_id, lane_id, type, vehicle_class, confidence, "
                "bbox, details, snapshot, status, reviewed_by, reviewed_at, notes "
                "FROM violations WHERE id = ?",
                (int(violation_id),),
            ).fetchone()
        return dict(row) if row else None

    def recent_violations(self, limit: int = 50) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id, ts, camera_id, lane_id, type, vehicle_class, confidence, "
                "snapshot, status, reviewed_by, reviewed_at, notes "
                "FROM violations ORDER BY id DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
        return [dict(r) for r in rows]

    def query_violations(
        self,
        *,
        violation_type: str | None = None,
        lane_id: str | None = None,
        status: str | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        min_confidence: float | None = None,
        limit: int | None = 25,
        offset: int = 0,
    ) -> tuple[list[dict], int]:
        clauses: list[str] = []
        params: list[Any] = []
        if violation_type:
            clauses.append("UPPER(type) = UPPER(?)")
            params.append(violation_type)
        if lane_id:
            clauses.append("lane_id = ?")
            params.append(lane_id)
        if status:
            clauses.append("status = ?")
            params.append(status)
        if date_from:
            clauses.append("ts >= ?")
            params.append(date_from)
        if date_to:
            clauses.append("ts <= ?")
            params.append(date_to)
        if min_confidence is not None:
            clauses.append("confidence >= ?")
            params.append(float(min_confidence))

        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        select_sql = (
            "SELECT id, ts, camera_id, lane_id, type, vehicle_class, confidence, "
            "snapshot, status, reviewed_by, reviewed_at, notes "
            f"FROM violations{where} ORDER BY id DESC"
        )
        select_params = list(params)
        if limit is not None:
            select_sql += " LIMIT ? OFFSET ?"
            select_params.extend([int(limit), max(0, int(offset))])

        with self._connect() as conn:
            total_row = conn.execute(f"SELECT COUNT(*) FROM violations{where}", params).fetchone()
            total = int(total_row[0]) if total_row else 0
            if total == 0 or (limit is not None and max(0, int(offset)) >= total):
                return [], total
            rows = conn.execute(select_sql, select_params).fetchall()
        return [dict(r) for r in rows], total

    def review_violation(
        self,
        violation_id: int,
        *,
        status: str,
        reviewed_by: str,
        notes: str | None = None,
    ) -> dict | None:
        if status not in VALID_VIOLATION_STATUSES:
            raise ValueError(f"invalid violation status: {status!r}")
        now = utc_now()
        with self._connect() as conn:
            if notes is None:
                cur = conn.execute(
                    "UPDATE violations SET status = ?, reviewed_by = ?, reviewed_at = ? WHERE id = ?",
                    (status, reviewed_by, now, int(violation_id)),
                )
            else:
                cleaned_notes = notes.strip() or None
                cur = conn.execute(
                    "UPDATE violations SET status = ?, reviewed_by = ?, reviewed_at = ?, notes = ? WHERE id = ?",
                    (status, reviewed_by, now, cleaned_notes, int(violation_id)),
                )
            if cur.rowcount == 0:
                return None
            row = conn.execute(
                "SELECT id, ts, camera_id, lane_id, type, vehicle_class, confidence, "
                "snapshot, status, reviewed_by, reviewed_at, notes "
                "FROM violations WHERE id = ?",
                (int(violation_id),),
            ).fetchone()
        return dict(row) if row else None

    def bulk_review_violations(
        self,
        violation_ids: list[int],
        *,
        status: str,
        reviewed_by: str,
        notes: str | None = None,
    ) -> list[int]:
        if status not in VALID_VIOLATION_STATUSES:
            raise ValueError(f"invalid violation status: {status!r}")
        unique_ids: list[int] = []
        seen: set[int] = set()
        for raw_id in violation_ids:
            vid = int(raw_id)
            if vid > 0 and vid not in seen:
                seen.add(vid)
                unique_ids.append(vid)
        if not unique_ids:
            return []
        placeholders = ",".join("?" for _ in unique_ids)
        now = utc_now()
        with self._connect() as conn:
            existing_rows = conn.execute(
                f"SELECT id FROM violations WHERE id IN ({placeholders}) ORDER BY id",
                unique_ids,
            ).fetchall()
            matched_ids = [int(r["id"]) for r in existing_rows]
            if not matched_ids:
                return []
            matched_placeholders = ",".join("?" for _ in matched_ids)
            if notes is None:
                conn.execute(
                    f"UPDATE violations SET status = ?, reviewed_by = ?, reviewed_at = ? "
                    f"WHERE id IN ({matched_placeholders})",
                    [status, reviewed_by, now, *matched_ids],
                )
            else:
                cleaned_notes = notes.strip() or None
                conn.execute(
                    f"UPDATE violations SET status = ?, reviewed_by = ?, reviewed_at = ?, notes = ? "
                    f"WHERE id IN ({matched_placeholders})",
                    [status, reviewed_by, now, cleaned_notes, *matched_ids],
                )
        return matched_ids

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

    def violation_count(self, hours: int = 24) -> int:
        since = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat(timespec="seconds")
        with self._connect() as conn:
            row = conn.execute("SELECT COUNT(*) FROM violations WHERE ts>=?", (since,)).fetchone()
        return int(row[0]) if row else 0

    def event_counts(self, hours: int = 24) -> dict[str, int]:
        """Return 24h violation and signal_event counts in a single SQL query."""
        since = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat(timespec="seconds")
        with self._connect() as conn:
            row = conn.execute(
                "SELECT "
                "(SELECT COUNT(*) FROM violations WHERE ts>=?) AS violations, "
                "(SELECT COUNT(*) FROM signal_events WHERE ts>=?) AS signal_changes",
                (since, since),
            ).fetchone()
        violations = int(row["violations"]) if row else 0
        signal_changes = int(row["signal_changes"]) if row else 0
        return {
            "window_hours": hours,
            "violations": violations,
            "signal_changes": signal_changes,
        }

    @staticmethod
    def _bucket_sql(bucket_seconds: int) -> str:
        if bucket_seconds <= 60:
            return "substr(ts, 1, 16) || ':00+00:00'"
        if bucket_seconds <= 300:
            return "substr(ts, 1, 14) || printf('%02d', (CAST(substr(ts, 15, 2) AS INTEGER) / 5) * 5) || ':00+00:00'"
        if bucket_seconds <= 900:
            return "substr(ts, 1, 14) || printf('%02d', (CAST(substr(ts, 15, 2) AS INTEGER) / 15) * 15) || ':00+00:00'"
        if bucket_seconds <= 3600:
            return "substr(ts, 1, 13) || ':00:00+00:00'"
        if bucket_seconds <= 21600:
            return "substr(ts, 1, 11) || printf('%02d', (CAST(substr(ts, 12, 2) AS INTEGER) / 6) * 6) || ':00:00+00:00'"
        return "substr(ts, 1, 10) || 'T00:00:00+00:00'"

    def lane_metrics_history(
        self,
        start_iso: str,
        end_iso: str,
        bucket_seconds: int,
        *,
        lanes: list[str] | None = None,
    ) -> dict[str, Any]:
        """Return bucketed per-lane vehicle counts and peak-hour summary for [start_iso, end_iso]."""
        bucket_expr = self._bucket_sql(bucket_seconds)
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT {bucket_expr} AS bucket_ts, lane_id, "
                "SUM(vehicle_count) AS sum_count, "
                "MAX(vehicle_count) AS max_count, "
                "COUNT(*) AS samples "
                "FROM lane_metrics "
                "WHERE ts >= ? AND ts <= ? "
                "GROUP BY bucket_ts, lane_id "
                "ORDER BY bucket_ts ASC, lane_id ASC",
                (start_iso, end_iso),
            ).fetchall()

            hourly_rows = None
            if bucket_seconds > 3600 and rows:
                hourly_rows = conn.execute(
                    "SELECT substr(ts, 1, 13) || ':00:00+00:00' AS hour_ts, lane_id, "
                    "SUM(vehicle_count) AS sum_count, "
                    "MAX(vehicle_count) AS max_count, "
                    "COUNT(*) AS samples "
                    "FROM lane_metrics "
                    "WHERE ts >= ? AND ts <= ? "
                    "GROUP BY hour_ts, lane_id "
                    "ORDER BY hour_ts ASC, lane_id ASC",
                    (start_iso, end_iso),
                ).fetchall()

        discovered_lanes: list[str] = list(lanes or [])
        seen_lanes = set(discovered_lanes)
        buckets_map: dict[str, dict[str, float]] = {}
        series: dict[str, list[dict[str, Any]]] = {lane: [] for lane in discovered_lanes}

        lane_totals: dict[str, list[float]] = {}  # lane -> [sum_count, samples, max_count]
        hourly_acc: dict[str, dict[str, list[float]]] = {}  # hour_ts -> lane -> [sum_count, samples, max_count]
        total_samples = 0

        for r in rows:
            bucket_ts = r["bucket_ts"]
            lane_id = r["lane_id"]
            sum_count = float(r["sum_count"] or 0)
            max_count = int(r["max_count"] or 0)
            samples = int(r["samples"] or 0)
            avg_count = round(sum_count / samples, 2) if samples else 0.0
            total_samples += samples

            if lane_id not in seen_lanes:
                seen_lanes.add(lane_id)
                discovered_lanes.append(lane_id)
                series[lane_id] = []

            series[lane_id].append(
                {
                    "ts": bucket_ts,
                    "avg": avg_count,
                    "max": max_count,
                    "samples": samples,
                }
            )
            buckets_map.setdefault(bucket_ts, {})[lane_id] = avg_count

            acc = lane_totals.get(lane_id)
            if acc is None:
                lane_totals[lane_id] = [sum_count, float(samples), float(max_count)]
            else:
                acc[0] += sum_count
                acc[1] += samples
                if max_count > acc[2]:
                    acc[2] = float(max_count)

            if hourly_rows is None:
                hour_ts = f"{bucket_ts[:13]}:00:00+00:00"
                h_lane = hourly_acc.setdefault(hour_ts, {}).get(lane_id)
                if h_lane is None:
                    hourly_acc[hour_ts][lane_id] = [sum_count, float(samples), float(max_count)]
                else:
                    h_lane[0] += sum_count
                    h_lane[1] += samples
                    if max_count > h_lane[2]:
                        h_lane[2] = float(max_count)

        if hourly_rows is not None:
            for r in hourly_rows:
                hour_ts = r["hour_ts"]
                lane_id = r["lane_id"]
                hourly_acc.setdefault(hour_ts, {})[lane_id] = [
                    float(r["sum_count"] or 0),
                    float(r["samples"] or 0),
                    float(r["max_count"] or 0),
                ]

        buckets: list[dict[str, Any]] = []
        for bucket_ts in sorted(buckets_map.keys()):
            counts = {lane: buckets_map[bucket_ts].get(lane, 0.0) for lane in discovered_lanes}
            buckets.append(
                {
                    "ts": bucket_ts,
                    "counts": counts,
                    "total": round(sum(counts.values()), 2),
                }
            )

        peak_hour: dict[str, Any] | None = None
        lane_peak_hour: dict[str, tuple[str, float]] = {}

        for hour_ts in sorted(hourly_acc.keys()):
            lane_avgs: dict[str, float] = {}
            hour_max_total = 0
            for lane_id, (s_val, n_val, m_val) in hourly_acc[hour_ts].items():
                avg_val = round(s_val / n_val, 2) if n_val else 0.0
                lane_avgs[lane_id] = avg_val
                hour_max_total += int(m_val)
                prev = lane_peak_hour.get(lane_id)
                if prev is None or avg_val > prev[1]:
                    lane_peak_hour[lane_id] = (hour_ts, avg_val)

            hour_avg_total = round(sum(lane_avgs.values()), 2)
            if peak_hour is None or hour_avg_total > peak_hour["avg_total"]:
                peak_hour = {
                    "hour": hour_ts,
                    "avg_total": hour_avg_total,
                    "max_total": hour_max_total,
                    "by_lane": lane_avgs,
                }

        by_lane_summary: dict[str, dict[str, Any]] = {}
        for lane_id in discovered_lanes:
            acc = lane_totals.get(lane_id)
            if not acc:
                continue
            p_hour, p_avg = lane_peak_hour.get(lane_id, (None, 0.0))
            by_lane_summary[lane_id] = {
                "avg_count": round(acc[0] / acc[1], 2) if acc[1] else 0.0,
                "max_count": int(acc[2]),
                "peak_hour": p_hour,
                "peak_hour_avg": p_avg,
                "samples": int(acc[1]),
            }

        return {
            "lanes": discovered_lanes,
            "buckets": buckets,
            "series": series,
            "summary": {
                "total_samples": total_samples,
                "peak_hour": peak_hour,
                "by_lane": by_lane_summary,
            },
        }

    def signal_events_in_range(
        self,
        start_iso: str,
        end_iso: str,
        *,
        limit: int = 50,
    ) -> tuple[list[dict], int]:
        """Return signal transition rows (newest first) and total count within [start_iso, end_iso]."""
        with self._connect() as conn:
            total = int(
                conn.execute(
                    "SELECT COUNT(*) FROM signal_events WHERE ts >= ? AND ts <= ?",
                    (start_iso, end_iso),
                ).fetchone()[0]
            )
            rows = conn.execute(
                "SELECT id, ts, lane_id, previous_state, new_state, reason, duration "
                "FROM signal_events "
                "WHERE ts >= ? AND ts <= ? "
                "ORDER BY ts DESC, id DESC LIMIT ?",
                (start_iso, end_iso, int(limit)),
            ).fetchall()
        return [dict(r) for r in rows], total

    def iter_lane_metrics(
        self,
        start_iso: str,
        end_iso: str,
        *,
        max_rows: int = 100_000,
        batch_size: int = 1000,
    ) -> Iterator[tuple[Any, ...]]:
        """Stream lane_metrics rows in bounded batches for CSV export."""
        conn = self._get_connection()
        cur = conn.execute(
            "SELECT ts, lane_id, vehicle_count, density_level "
            "FROM lane_metrics "
            "WHERE ts >= ? AND ts <= ? "
            "ORDER BY ts ASC, id ASC LIMIT ?",
            (start_iso, end_iso, int(max_rows)),
        )
        try:
            while True:
                batch = cur.fetchmany(batch_size)
                if not batch:
                    break
                for row in batch:
                    yield (row["ts"], row["lane_id"], row["vehicle_count"], row["density_level"])
        finally:
            cur.close()

    def iter_signal_events(
        self,
        start_iso: str,
        end_iso: str,
        *,
        max_rows: int = 100_000,
        batch_size: int = 1000,
    ) -> Iterator[tuple[Any, ...]]:
        """Stream signal_events rows in bounded batches for CSV export."""
        conn = self._get_connection()
        cur = conn.execute(
            "SELECT ts, lane_id, previous_state, new_state, reason, duration "
            "FROM signal_events "
            "WHERE ts >= ? AND ts <= ? "
            "ORDER BY ts ASC, id ASC LIMIT ?",
            (start_iso, end_iso, int(max_rows)),
        )
        try:
            while True:
                batch = cur.fetchmany(batch_size)
                if not batch:
                    break
                for row in batch:
                    yield (
                        row["ts"],
                        row["lane_id"],
                        row["previous_state"],
                        row["new_state"],
                        row["reason"],
                        row["duration"],
                    )
        finally:
            cur.close()

    def summary(self, hours: int = 24) -> dict:
        now = time.monotonic()
        with self._cache_lock:
            cached = self._summary_cache.get(hours)
            if cached is not None and now < cached[0]:
                return _copy_summary(cached[1])
            version = self._summary_cache_version

        since_dt = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(hours=hours)
        since = since_dt.isoformat(timespec="seconds")
        has_partial_hour = since_dt.minute != 0 or since_dt.second != 0
        if has_partial_hour:
            first_full_hour = (
                since_dt.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
            ).isoformat(timespec="seconds")
        else:
            first_full_hour = since

        with self._connect() as conn:
            signals = int(
                conn.execute(
                    "SELECT COALESCE(SUM(event_count), 0) FROM hourly_signal_events WHERE hour_ts >= ?",
                    (first_full_hour,),
                ).fetchone()[0]
            )
            uploads = int(
                conn.execute(
                    "SELECT COALESCE(SUM(upload_count), 0) FROM hourly_uploads WHERE hour_ts >= ?",
                    (first_full_hour,),
                ).fetchone()[0]
            )
            violation_counts: dict[str, int] = {}
            for row in conn.execute(
                "SELECT type, SUM(violation_count) AS n FROM hourly_violations "
                "WHERE hour_ts >= ? GROUP BY type",
                (first_full_hour,),
            ).fetchall():
                violation_counts[row["type"]] = int(row["n"])

            lane_totals: dict[str, list[int]] = {}
            for row in conn.execute(
                "SELECT lane_id, SUM(vehicle_count_sum) AS total_count, SUM(sample_count) AS n "
                "FROM hourly_lane_metrics WHERE hour_ts >= ? GROUP BY lane_id",
                (first_full_hour,),
            ).fetchall():
                lane_totals[row["lane_id"]] = [int(row["total_count"]), int(row["n"])]

            if has_partial_hour:
                signals += int(
                    conn.execute(
                        "SELECT COUNT(*) FROM signal_events WHERE ts >= ? AND ts < ?",
                        (since, first_full_hour),
                    ).fetchone()[0]
                )
                uploads += int(
                    conn.execute(
                        "SELECT COUNT(*) FROM uploads WHERE ts >= ? AND ts < ?",
                        (since, first_full_hour),
                    ).fetchone()[0]
                )
                for row in conn.execute(
                    "SELECT type, COUNT(*) AS n FROM violations WHERE ts >= ? AND ts < ? GROUP BY type",
                    (since, first_full_hour),
                ).fetchall():
                    violation_counts[row["type"]] = violation_counts.get(row["type"], 0) + int(row["n"])

                for row in conn.execute(
                    "SELECT lane_id, SUM(vehicle_count) AS total_count, COUNT(*) AS n "
                    "FROM lane_metrics WHERE ts >= ? AND ts < ? GROUP BY lane_id",
                    (since, first_full_hour),
                ).fetchall():
                    lane_id = row["lane_id"]
                    if lane_id in lane_totals:
                        lane_totals[lane_id][0] += int(row["total_count"])
                        lane_totals[lane_id][1] += int(row["n"])
                    else:
                        lane_totals[lane_id] = [int(row["total_count"]), int(row["n"])]

        violations_by_type = dict(
            sorted(
                ((vtype, count) for vtype, count in violation_counts.items() if count > 0),
                key=lambda item: (-item[1], item[0]),
            )
        )
        average_lane_counts = {
            lane_id: round(total_count / sample_count, 2)
            for lane_id, (total_count, sample_count) in lane_totals.items()
            if sample_count > 0
        }
        result = {
            "window_hours": hours,
            "violations": sum(violations_by_type.values()),
            "signal_changes": signals,
            "uploads": uploads,
            "violations_by_type": violations_by_type,
            "average_lane_counts": average_lane_counts,
        }

        if self._summary_cache_ttl > 0:
            with self._cache_lock:
                if self._summary_cache_version == version:
                    self._summary_cache[hours] = (time.monotonic() + self._summary_cache_ttl, result)

        return _copy_summary(result)

    def purge_older_than(self, days: int = 90) -> int:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")
        cutoff_hour = _hour_bucket(cutoff)
        next_cutoff_hour = _next_hour_bucket(cutoff)
        now = utc_now()
        removed = 0
        snapshot_paths: list[str] = []
        with self._connect() as conn:
            snap_rows = conn.execute(
                "SELECT snapshot FROM violations WHERE ts < ? AND snapshot IS NOT NULL AND snapshot != ''",
                (cutoff,),
            ).fetchall()
            snapshot_paths = [str(r["snapshot"]) for r in snap_rows if r["snapshot"]]
            for table in ("violations", "signal_events", "lane_metrics", "audit_log", "uploads", "webhook_deliveries"):
                cur = conn.execute(f"DELETE FROM {table} WHERE ts < ?", (cutoff,))
                removed += cur.rowcount

            conn.execute("DELETE FROM hourly_violations WHERE hour_ts < ?", (cutoff_hour,))
            conn.execute("DELETE FROM hourly_signal_events WHERE hour_ts < ?", (cutoff_hour,))
            conn.execute("DELETE FROM hourly_lane_metrics WHERE hour_ts < ?", (cutoff_hour,))
            conn.execute("DELETE FROM hourly_uploads WHERE hour_ts < ?", (cutoff_hour,))

            if cutoff != cutoff_hour:
                conn.execute("DELETE FROM hourly_violations WHERE hour_ts = ?", (cutoff_hour,))
                conn.execute(
                    "INSERT INTO hourly_violations (hour_ts, type, violation_count) "
                    "SELECT ?, type, COUNT(*) FROM violations WHERE ts >= ? AND ts < ? GROUP BY type",
                    (cutoff_hour, cutoff_hour, next_cutoff_hour),
                )
                conn.execute("DELETE FROM hourly_signal_events WHERE hour_ts = ?", (cutoff_hour,))
                conn.execute(
                    "INSERT INTO hourly_signal_events (hour_ts, event_count) "
                    "SELECT ?, COUNT(*) FROM signal_events WHERE ts >= ? AND ts < ? HAVING COUNT(*) > 0",
                    (cutoff_hour, cutoff_hour, next_cutoff_hour),
                )
                conn.execute("DELETE FROM hourly_lane_metrics WHERE hour_ts = ?", (cutoff_hour,))
                conn.execute(
                    "INSERT INTO hourly_lane_metrics (hour_ts, lane_id, vehicle_count_sum, sample_count) "
                    "SELECT ?, lane_id, SUM(vehicle_count), COUNT(*) "
                    "FROM lane_metrics WHERE ts >= ? AND ts < ? GROUP BY lane_id",
                    (cutoff_hour, cutoff_hour, next_cutoff_hour),
                )
                conn.execute("DELETE FROM hourly_uploads WHERE hour_ts = ?", (cutoff_hour,))
                conn.execute(
                    "INSERT INTO hourly_uploads (hour_ts, upload_count) "
                    "SELECT ?, COUNT(*) FROM uploads WHERE ts >= ? AND ts < ? HAVING COUNT(*) > 0",
                    (cutoff_hour, cutoff_hour, next_cutoff_hour),
                )

            cur = conn.execute("DELETE FROM sessions WHERE expires_at <= ?", (now,))
            removed += cur.rowcount
        for raw_path in snapshot_paths:
            try:
                snap_file = Path(raw_path)
                if snap_file.is_file():
                    snap_file.unlink(missing_ok=True)
            except OSError:
                pass
        self._invalidate_summary_cache()
        return removed
