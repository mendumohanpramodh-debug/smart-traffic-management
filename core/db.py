"""SQLite persistence layer.

Every write opens a short-lived connection so the module is safe to use from
Flask request threads and the video worker at the same time.  WAL mode keeps
readers from blocking the writer.
"""

from __future__ import annotations

import hashlib
import json
import secrets
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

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
"""


def _hash_session_id(session_id: str) -> str:
    return hashlib.sha256(session_id.encode("utf-8")).hexdigest()


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Database:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._init()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def _init(self) -> None:
        with self._connect() as conn:
            conn.executescript(SCHEMA)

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
            return int(cur.lastrowid)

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
            return int(cur.lastrowid)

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

    def get_upload_by_output_name(self, name: str) -> dict | None:
        if not name or name in (".", "..") or "/" in name or "\\" in name:
            return None
        basename = Path(name).name
        if not basename or basename != name:
            return None
        escaped = basename.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id, ts, filename, original_name, frames, detections, violations, output_path, username "
                "FROM uploads "
                "WHERE output_path = ? OR output_path LIKE ? ESCAPE '\\' OR output_path LIKE ? ESCAPE '\\' "
                "ORDER BY id DESC",
                (basename, f"%/{escaped}", f"%\\{escaped}"),
            ).fetchall()
        for row in rows:
            stored_path = row["output_path"] or ""
            if (
                stored_path == basename
                or stored_path.endswith(f"/{basename}")
                or stored_path.endswith(f"\\{basename}")
            ):
                return dict(row)
        return None

    def violation_count(self, hours: int = 24) -> int:
        since = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat(timespec="seconds")
        with self._connect() as conn:
            row = conn.execute("SELECT COUNT(*) FROM violations WHERE ts>=?", (since,)).fetchone()
        return int(row[0]) if row else 0

    def summary(self, hours: int = 24) -> dict:
        since = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat(timespec="seconds")
        with self._connect() as conn:
            violations = conn.execute("SELECT COUNT(*) FROM violations WHERE ts>=?", (since,)).fetchone()[0]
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
        return {
            "window_hours": hours,
            "violations": violations,
            "signal_changes": signals,
            "uploads": uploads,
            "violations_by_type": {r["type"]: r["n"] for r in by_type},
            "average_lane_counts": {r["lane_id"]: round(r["avg_count"] or 0, 2) for r in by_lane},
        }

    def purge_older_than(self, days: int = 90) -> int:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")
        now = utc_now()
        removed = 0
        with self._connect() as conn:
            for table in ("violations", "signal_events", "lane_metrics", "audit_log"):
                cur = conn.execute(f"DELETE FROM {table} WHERE ts < ?", (cutoff,))
                removed += cur.rowcount
            cur = conn.execute("DELETE FROM sessions WHERE expires_at <= ?", (now,))
            removed += cur.rowcount
        return removed
