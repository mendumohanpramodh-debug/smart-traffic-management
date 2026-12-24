"""Lightweight, production-grade SQLite schema migration framework.

Provides deterministic, ordered, checksum-verified SQLite schema migrations with
atomic per-migration transactions and clean rollback on SQL errors.
"""

from __future__ import annotations

import hashlib
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Sequence

SCHEMA_MIGRATIONS_DDL = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    checksum TEXT NOT NULL,
    applied_at TEXT NOT NULL
);
"""


class MigrationError(Exception):
    """Base exception for all schema migration errors."""


class MigrationValidationError(MigrationError):
    """Raised when a migration definition or registry is invalid."""


class ChecksumMismatchError(MigrationError):
    """Raised when an applied migration's checksum does not match the registry."""

    def __init__(
        self,
        version: int,
        expected: str | None,
        actual: str | None,
        message: str | None = None,
    ) -> None:
        self.version = version
        self.expected = expected
        self.actual = actual
        if message is None:
            message = (
                f"Checksum mismatch for migration version {version}: "
                f"expected {expected!r}, found {actual!r}"
            )
        super().__init__(message)


class MigrationExecutionError(MigrationError):
    """Raised when executing a migration fails and the transaction is rolled back."""

    def __init__(
        self,
        version: int,
        name: str,
        original_error: Exception,
    ) -> None:
        self.version = version
        self.name = name
        self.original_error = original_error
        super().__init__(
            f"Migration {version} ({name}) failed and was rolled back: {original_error}"
        )


def compute_checksum(sql: str) -> str:
    """Compute the SHA-256 hex digest for a migration SQL payload."""
    return hashlib.sha256(sql.encode("utf-8")).hexdigest()


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _strip_leading_comments_and_whitespace(text: str) -> str:
    """Return text with leading whitespace and SQL comments removed."""
    i = 0
    n = len(text)
    while i < n:
        if text[i].isspace():
            i += 1
        elif text.startswith("--", i):
            nl = text.find("\n", i + 2)
            if nl == -1:
                return ""
            i = nl + 1
        elif text.startswith("/*", i):
            end = text.find("*/", i + 2)
            if end == -1:
                return ""
            i = end + 2
        else:
            break
    return text[i:]


def _split_sql_statements(sql: str) -> list[str]:
    """Split a SQL script into executable statements without implicit commits.

    Respects single/double-quoted literals, bracket/backtick identifiers,
    ``--`` line comments, ``/* */`` block comments, and ``BEGIN ... END`` blocks
    via :func:`sqlite3.complete_statement`.
    """
    statements: list[str] = []
    buf: list[str] = []
    i = 0
    n = len(sql)
    in_single = False
    in_double = False
    in_bracket = False
    in_backtick = False
    in_line_comment = False
    in_block_comment = False

    while i < n:
        ch = sql[i]
        nxt = sql[i + 1] if i + 1 < n else ""

        if in_line_comment:
            buf.append(ch)
            if ch == "\n":
                in_line_comment = False
            i += 1
            continue

        if in_block_comment:
            buf.append(ch)
            if ch == "*" and nxt == "/":
                buf.append(nxt)
                in_block_comment = False
                i += 2
            else:
                i += 1
            continue

        if in_single:
            buf.append(ch)
            if ch == "'":
                if nxt == "'":
                    buf.append(nxt)
                    i += 2
                    continue
                in_single = False
            i += 1
            continue

        if in_double:
            buf.append(ch)
            if ch == '"':
                if nxt == '"':
                    buf.append(nxt)
                    i += 2
                    continue
                in_double = False
            i += 1
            continue

        if in_bracket:
            buf.append(ch)
            if ch == "]":
                in_bracket = False
            i += 1
            continue

        if in_backtick:
            buf.append(ch)
            if ch == "`":
                if nxt == "`":
                    buf.append(nxt)
                    i += 2
                    continue
                in_backtick = False
            i += 1
            continue

        # Not inside any quote or comment
        if ch == "-" and nxt == "-":
            buf.append("--")
            in_line_comment = True
            i += 2
            continue
        if ch == "/" and nxt == "*":
            buf.append("/*")
            in_block_comment = True
            i += 2
            continue
        if ch == "'":
            buf.append(ch)
            in_single = True
            i += 1
            continue
        if ch == '"':
            buf.append(ch)
            in_double = True
            i += 1
            continue
        if ch == "[":
            buf.append(ch)
            in_bracket = True
            i += 1
            continue
        if ch == "`":
            buf.append(ch)
            in_backtick = True
            i += 1
            continue

        buf.append(ch)
        if ch == ";":
            candidate = "".join(buf)
            if sqlite3.complete_statement(candidate):
                cleaned = _strip_leading_comments_and_whitespace(candidate).strip()
                if cleaned:
                    statements.append(cleaned)
                buf.clear()
        i += 1

    trailing = _strip_leading_comments_and_whitespace("".join(buf)).strip()
    if trailing:
        statements.append(trailing)

    return statements


@dataclass(frozen=True)
class Migration:
    """An immutable, versioned SQLite schema migration."""

    version: int
    name: str
    sql: str

    def __post_init__(self) -> None:
        if isinstance(self.version, bool) or not isinstance(self.version, int) or self.version < 1:
            raise MigrationValidationError(
                f"Migration version must be a positive integer, got {self.version!r}"
            )
        if not isinstance(self.name, str) or not self.name.strip():
            raise MigrationValidationError("Migration name must be a non-empty string")
        if not isinstance(self.sql, str) or not self.sql.strip():
            raise MigrationValidationError("Migration sql must be a non-empty string")
        if not _split_sql_statements(self.sql):
            raise MigrationValidationError("Migration sql must contain at least one SQL statement")

    @property
    def checksum(self) -> str:
        """SHA-256 hex digest of this migration's SQL."""
        return compute_checksum(self.sql)


_V1_BASELINE_SQL = """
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

_V2_COMPOSITE_INDEXES_SQL = """
CREATE INDEX IF NOT EXISTS idx_lane_metrics_lane_ts ON lane_metrics(lane_id, ts);
CREATE INDEX IF NOT EXISTS idx_violations_type_ts ON violations(type, ts);
CREATE INDEX IF NOT EXISTS idx_violations_lane_ts ON violations(lane_id, ts);
CREATE INDEX IF NOT EXISTS idx_signal_events_lane_ts ON signal_events(lane_id, ts);
CREATE INDEX IF NOT EXISTS idx_audit_username_ts ON audit_log(username, ts);
"""

MIGRATIONS: tuple[Migration, ...] = (
    Migration(
        version=1,
        name="baseline_core_schema",
        sql=_V1_BASELINE_SQL,
    ),
    Migration(
        version=2,
        name="composite_query_indexes",
        sql=_V2_COMPOSITE_INDEXES_SQL,
    ),
)


def _validate_registry(migrations: Sequence[Migration]) -> tuple[Migration, ...]:
    validated: list[Migration] = []
    seen_versions: set[int] = set()
    prev_version = 0
    for item in migrations:
        if not isinstance(item, Migration):
            raise MigrationValidationError(
                f"Registry entries must be Migration instances, got {type(item).__name__}"
            )
        if item.version in seen_versions:
            raise MigrationValidationError(f"Duplicate migration version: {item.version}")
        if item.version < prev_version:
            raise MigrationValidationError(
                f"Migrations must be ordered by ascending version: "
                f"version {item.version} follows {prev_version}"
            )
        seen_versions.add(item.version)
        prev_version = item.version
        validated.append(item)
    return tuple(validated)


def _is_memory_db(target: str | Path) -> bool:
    s = str(target)
    return s == ":memory:" or s.startswith("file::memory:") or "mode=memory" in s


class MigrationRunner:
    """Applies and verifies ordered SQLite schema migrations."""

    def __init__(
        self,
        db_path_or_conn: str | Path | sqlite3.Connection,
        migrations: Sequence[Migration] = MIGRATIONS,
    ) -> None:
        self._migrations: tuple[Migration, ...] = _validate_registry(migrations)
        self._by_version: dict[int, Migration] = {m.version: m for m in self._migrations}

        self._external_conn: sqlite3.Connection | None = None
        self._owned_conn: sqlite3.Connection | None = None
        self._db_path: Path | None = None

        if isinstance(db_path_or_conn, sqlite3.Connection):
            self._external_conn = db_path_or_conn
        elif _is_memory_db(db_path_or_conn):
            raw = str(db_path_or_conn)
            uri = raw.startswith("file:")
            conn = sqlite3.connect(raw, isolation_level=None, uri=uri)
            conn.execute("PRAGMA foreign_keys=ON")
            self._owned_conn = conn
        else:
            path = Path(db_path_or_conn)
            path.parent.mkdir(parents=True, exist_ok=True)
            self._db_path = path

    @property
    def migrations(self) -> tuple[Migration, ...]:
        """The ordered tuple of registered migrations."""
        return self._migrations

    def close(self) -> None:
        """Close any connection owned by this runner (never closes caller-owned connections)."""
        if self._owned_conn is not None:
            try:
                self._owned_conn.close()
            except sqlite3.Error:
                pass
            self._owned_conn = None

    def __enter__(self) -> MigrationRunner:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        if self._external_conn is not None:
            yield self._external_conn
            return
        if self._owned_conn is not None:
            yield self._owned_conn
            return
        assert self._db_path is not None
        conn = sqlite3.connect(self._db_path, timeout=10, isolation_level=None)
        try:
            conn.execute("PRAGMA foreign_keys=ON")
            yield conn
        finally:
            conn.close()

    @staticmethod
    def _tracking_table_exists(conn: sqlite3.Connection) -> bool:
        row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_migrations'"
        ).fetchone()
        return row is not None

    @staticmethod
    def _ensure_tracking_table(conn: sqlite3.Connection) -> None:
        conn.execute(SCHEMA_MIGRATIONS_DDL)

    def _read_applied(self, conn: sqlite3.Connection) -> list[dict[str, Any]]:
        if not self._tracking_table_exists(conn):
            return []
        rows = conn.execute(
            "SELECT version, name, checksum, applied_at "
            "FROM schema_migrations ORDER BY version ASC"
        ).fetchall()
        return [
            {
                "version": int(row[0]),
                "name": str(row[1]),
                "checksum": str(row[2]),
                "applied_at": str(row[3]),
            }
            for row in rows
        ]

    def current_version(self) -> int:
        """Return the highest applied migration version, or 0 if none applied."""
        with self._connection() as conn:
            if not self._tracking_table_exists(conn):
                return 0
            row = conn.execute("SELECT COALESCE(MAX(version), 0) FROM schema_migrations").fetchone()
            return int(row[0]) if row is not None else 0

    def applied(self) -> list[dict[str, Any]]:
        """Return metadata dicts for all applied migrations ordered by version."""
        with self._connection() as conn:
            return self._read_applied(conn)

    def pending(self) -> list[Migration]:
        """Return registered migrations that have not yet been applied."""
        with self._connection() as conn:
            applied_versions = {entry["version"] for entry in self._read_applied(conn)}
        return [m for m in self._migrations if m.version not in applied_versions]

    def verify_checksums(self) -> bool:
        """Verify SHA-256 checksums of all applied migrations against the registry.

        Raises :class:`ChecksumMismatchError` if any applied migration has drifted
        or is missing from the registry. Returns ``True`` when all checksums match.
        """
        with self._connection() as conn:
            return self._verify_checksums_conn(conn)

    def _verify_checksums_conn(self, conn: sqlite3.Connection) -> bool:
        for entry in self._read_applied(conn):
            version = entry["version"]
            actual = entry["checksum"]
            registered = self._by_version.get(version)
            if registered is None:
                raise ChecksumMismatchError(
                    version=version,
                    expected=None,
                    actual=actual,
                    message=(
                        f"Applied migration version {version} ({entry['name']}) "
                        "is not present in the migration registry"
                    ),
                )
            expected = registered.checksum
            if actual != expected:
                raise ChecksumMismatchError(
                    version=version,
                    expected=expected,
                    actual=actual,
                )
        return True

    def apply_all(self, dry_run: bool = False) -> list[Migration]:
        """Apply all pending migrations atomically in ascending version order.

        When ``dry_run=True``, verifies checksums and returns the list of pending
        migrations without modifying the database.
        """
        with self._connection() as conn:
            self._verify_checksums_conn(conn)
            applied_versions = {entry["version"] for entry in self._read_applied(conn)}
            to_apply = [m for m in self._migrations if m.version not in applied_versions]

            if dry_run:
                return to_apply

            self._ensure_tracking_table(conn)
            if not to_apply:
                return []

            executed: list[Migration] = []
            for migration in to_apply:
                self._apply_one(conn, migration)
                executed.append(migration)
            return executed

    def _apply_one(self, conn: sqlite3.Connection, migration: Migration) -> None:
        statements = _split_sql_statements(migration.sql)
        savepoint = f"migration_v{migration.version}"
        conn.execute(f"SAVEPOINT {savepoint}")
        try:
            for stmt in statements:
                conn.execute(stmt)
            conn.execute(
                "INSERT INTO schema_migrations (version, name, checksum, applied_at) "
                "VALUES (?, ?, ?, ?)",
                (migration.version, migration.name, migration.checksum, _utc_now()),
            )
            conn.execute(f"RELEASE SAVEPOINT {savepoint}")
        except Exception as exc:
            try:
                conn.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
                conn.execute(f"RELEASE SAVEPOINT {savepoint}")
            except sqlite3.Error:
                pass
            raise MigrationExecutionError(migration.version, migration.name, exc) from exc


__all__ = [
    "ChecksumMismatchError",
    "MIGRATIONS",
    "Migration",
    "MigrationError",
    "MigrationExecutionError",
    "MigrationRunner",
    "MigrationValidationError",
    "SCHEMA_MIGRATIONS_DDL",
    "compute_checksum",
]
