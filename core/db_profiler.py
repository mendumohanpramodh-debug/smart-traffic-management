"""Lightweight SQLite query profiler and full-table-scan analyzer.

Provides three composable primitives for diagnosing SQLite performance:

* :func:`explain_query_plan` — executes ``EXPLAIN QUERY PLAN`` and detects
  unindexed full table scans (``SCAN <table>`` without ``USING INDEX`` or
  ``USING COVERING INDEX``).
* :class:`QueryProfiler` — thread-safe context manager / decorator that tracks
  per-query latency percentiles (``count``, ``avg_ms``, ``p95_ms``, ``max_ms``,
  ``slow_count``) and captures recent slow queries with redacted, truncated SQL.
* :func:`audit_standard_queries` — verifies the core queries used by
  :class:`core.db.Database` against ``EXPLAIN QUERY PLAN`` on a SQLite file.
"""

from __future__ import annotations

import math
import re
import sqlite3
import threading
import time
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from contextlib import ContextDecorator
from dataclasses import dataclass
from functools import wraps
from pathlib import Path
from typing import Any, ParamSpec, TypeVar, overload

from core.db import utc_now

P = ParamSpec("P")
T = TypeVar("T")

_EXPLAIN_PREFIX_RE = re.compile(r"^\s*EXPLAIN\s+QUERY\s+PLAN\s+", re.IGNORECASE)
_FULL_SCAN_RE = re.compile(
    r"^\s*SCAN\s+(?:TABLE\s+)?(?P<table>\"[^\"]+\"|`[^`]+`|\[[^\]]+\]|[A-Za-z_][A-Za-z0-9_]*)",
    re.IGNORECASE,
)
_INDEX_USE_RE = re.compile(r"\bUSING\s+(?:COVERING\s+)?INDEX\b", re.IGNORECASE)
_NON_TABLE_SCAN_TARGETS = frozenset({"SUBQUERY", "CONSTANT"})

# Patterns used by redact_sql to scrub inline literals and comments.
_BLOCK_COMMENT_RE = re.compile(r"/\*.*?\*/", re.DOTALL)
_LINE_COMMENT_RE = re.compile(r"--[^\r\n]*")
_HEX_LITERAL_RE = re.compile(r"\b[xX]'(?:''|[^'])*'")
_STRING_LITERAL_RE = re.compile(r"'(?:''|[^'])*'")
_NUMBER_LITERAL_RE = re.compile(r"(?<![A-Za-z0-9_])(?:\d+\.\d+|\d+)(?![A-Za-z0-9_])")
_WHITESPACE_RE = re.compile(r"\s+")

_SAMPLE_TS = "2020-01-01T00:00:00+00:00"

# Core indexed queries executed by core.db.Database.
STANDARD_QUERIES: tuple[tuple[str, str, tuple[Any, ...]], ...] = (
    (
        "get_user",
        "SELECT username, password_hash, role, active FROM users WHERE username=?",
        ("admin",),
    ),
    (
        "get_active_session",
        "SELECT s.session_id, s.username, s.created_at, s.expires_at, s.revoked_at, "
        "u.role, u.active "
        "FROM sessions s "
        "JOIN users u ON u.username = s.username "
        "WHERE s.session_id = ? "
        "AND s.revoked_at IS NULL "
        "AND s.expires_at > ? "
        "AND u.active = 1",
        ("session-hash-placeholder", _SAMPLE_TS),
    ),
    (
        "revoke_session",
        "UPDATE sessions SET revoked_at=? WHERE session_id=? AND revoked_at IS NULL",
        (_SAMPLE_TS, "session-hash-placeholder"),
    ),
    (
        "revoke_user_sessions",
        "UPDATE sessions SET revoked_at=? WHERE username=? AND revoked_at IS NULL",
        (_SAMPLE_TS, "admin"),
    ),
    (
        "purge_expired_sessions",
        "DELETE FROM sessions WHERE expires_at <= ?",
        (_SAMPLE_TS,),
    ),
    (
        "violation_count",
        "SELECT COUNT(*) FROM violations WHERE ts>=?",
        (_SAMPLE_TS,),
    ),
    (
        "summary_signal_events",
        "SELECT COUNT(*) FROM signal_events WHERE ts>=?",
        (_SAMPLE_TS,),
    ),
    (
        "summary_uploads",
        "SELECT COUNT(*) FROM uploads WHERE ts>=?",
        (_SAMPLE_TS,),
    ),
    (
        "summary_violations_by_type",
        "SELECT type, COUNT(*) AS n FROM violations WHERE ts>=? GROUP BY type ORDER BY n DESC",
        (_SAMPLE_TS,),
    ),
    (
        "summary_lane_metrics",
        "SELECT lane_id, AVG(vehicle_count) AS avg_count FROM lane_metrics WHERE ts>=? GROUP BY lane_id",
        (_SAMPLE_TS,),
    ),
    (
        "purge_violations",
        "DELETE FROM violations WHERE ts < ?",
        (_SAMPLE_TS,),
    ),
    (
        "purge_signal_events",
        "DELETE FROM signal_events WHERE ts < ?",
        (_SAMPLE_TS,),
    ),
    (
        "purge_lane_metrics",
        "DELETE FROM lane_metrics WHERE ts < ?",
        (_SAMPLE_TS,),
    ),
    (
        "purge_audit_log",
        "DELETE FROM audit_log WHERE ts < ?",
        (_SAMPLE_TS,),
    ),
)


@dataclass(frozen=True)
class PlanRow:
    """Single row returned by SQLite ``EXPLAIN QUERY PLAN``."""

    id: int
    parent: int
    notused: int
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "parent": self.parent,
            "notused": self.notused,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class QueryPlan:
    """Parsed ``EXPLAIN QUERY PLAN`` output with full-table-scan detection."""

    sql: str
    rows: tuple[PlanRow, ...]
    uses_full_scan: bool
    full_scan_tables: tuple[str, ...] = ()

    @property
    def details(self) -> list[str]:
        return [row.detail for row in self.rows]

    def to_dict(self) -> dict[str, Any]:
        return {
            "sql": self.sql,
            "rows": [row.to_dict() for row in self.rows],
            "uses_full_scan": self.uses_full_scan,
            "full_scan_tables": list(self.full_scan_tables),
        }


@dataclass(frozen=True)
class SlowQueryRecord:
    """Single slow-query observation captured by :class:`QueryProfiler`."""

    name: str
    duration_ms: float
    sql: str
    ts: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "duration_ms": self.duration_ms,
            "sql": self.sql,
            "ts": self.ts,
        }


@dataclass(frozen=True)
class AuditReport:
    """Aggregate result returned by :func:`audit_standard_queries`."""

    db_path: str
    results: dict[str, QueryPlan]
    full_scan_queries: tuple[str, ...]

    @property
    def ok(self) -> bool:
        return len(self.full_scan_queries) == 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "db_path": self.db_path,
            "ok": self.ok,
            "full_scan_queries": list(self.full_scan_queries),
            "results": {name: plan.to_dict() for name, plan in self.results.items()},
        }


def redact_sql(sql: str | None, max_length: int = 200) -> str:
    """Redact inline literals/comments from SQL and safely truncate length.

    Parameters
    ----------
    sql:
        Raw SQL statement (or ``None``).
    max_length:
        Maximum length of the returned string (must be >= 4).
    """
    if max_length < 4:
        raise ValueError("max_length must be >= 4")
    if not sql:
        return ""

    cleaned = _BLOCK_COMMENT_RE.sub(" ", sql)
    cleaned = _LINE_COMMENT_RE.sub(" ", cleaned)
    cleaned = _HEX_LITERAL_RE.sub("X'?'", cleaned)
    cleaned = _STRING_LITERAL_RE.sub("'?'", cleaned)
    cleaned = _NUMBER_LITERAL_RE.sub("?", cleaned)
    cleaned = _WHITESPACE_RE.sub(" ", cleaned).strip()

    if len(cleaned) <= max_length:
        return cleaned
    return cleaned[: max_length - 3].rstrip() + "..."


def _extract_plan_row(raw: Any) -> PlanRow:
    if isinstance(raw, Mapping):
        return PlanRow(
            id=int(raw["id"]),
            parent=int(raw["parent"]),
            notused=int(raw["notused"]),
            detail=str(raw["detail"]),
        )
    return PlanRow(
        id=int(raw[0]),
        parent=int(raw[1]),
        notused=int(raw[2]),
        detail=str(raw[3]),
    )


def _detect_full_scan_table(detail: str) -> str | None:
    if _INDEX_USE_RE.search(detail):
        return None
    match = _FULL_SCAN_RE.match(detail)
    if not match:
        return None
    table = match.group("table").strip('"`[]')
    if table.upper() in _NON_TABLE_SCAN_TARGETS:
        return None
    return table


def explain_query_plan(
    conn: sqlite3.Connection,
    sql: str,
    params: Sequence[Any] | Mapping[str, Any] = (),
) -> QueryPlan:
    """Run ``EXPLAIN QUERY PLAN`` on *sql* and flag unindexed full table scans.

    Detects ``SCAN <table_name>`` (and legacy ``SCAN TABLE <table_name>``) rows
    that do not include ``USING INDEX`` or ``USING COVERING INDEX``.
    """
    stripped = sql.strip()
    if not stripped:
        raise ValueError("sql must be a non-empty query string")

    explain_sql = stripped if _EXPLAIN_PREFIX_RE.match(stripped) else f"EXPLAIN QUERY PLAN {stripped}"
    raw_rows = conn.execute(explain_sql, params).fetchall()
    parsed_rows = tuple(_extract_plan_row(row) for row in raw_rows)

    full_scan_tables: list[str] = []
    for row in parsed_rows:
        table = _detect_full_scan_table(row.detail)
        if table is not None and table not in full_scan_tables:
            full_scan_tables.append(table)

    return QueryPlan(
        sql=_EXPLAIN_PREFIX_RE.sub("", stripped),
        rows=parsed_rows,
        uses_full_scan=bool(full_scan_tables),
        full_scan_tables=tuple(full_scan_tables),
    )


def _percentile(ordered: Sequence[float], pct: float) -> float:
    """Nearest-rank percentile over a non-empty ascending sequence."""
    idx = min(len(ordered) - 1, max(0, math.ceil(pct * len(ordered)) - 1))
    return float(ordered[idx])


class _QueryBucket:
    __slots__ = ("count", "slow_count", "samples")

    def __init__(self, max_samples: int) -> None:
        self.count = 0
        self.slow_count = 0
        self.samples: deque[float] = deque(maxlen=max_samples)

    def add(self, duration_ms: float, is_slow: bool) -> None:
        self.count += 1
        if is_slow:
            self.slow_count += 1
        self.samples.append(duration_ms)

    def summarize(self) -> dict[str, Any]:
        ordered = sorted(self.samples)
        if not ordered:
            return {
                "count": self.count,
                "avg_ms": 0.0,
                "p95_ms": 0.0,
                "max_ms": 0.0,
                "slow_count": self.slow_count,
            }
        return {
            "count": self.count,
            "avg_ms": float(sum(ordered) / len(ordered)),
            "p95_ms": _percentile(ordered, 0.95),
            "max_ms": float(ordered[-1]),
            "slow_count": self.slow_count,
        }


class _ProfileContext(ContextDecorator):
    """Context manager and decorator bound to a :class:`QueryProfiler`."""

    def __init__(self, profiler: QueryProfiler, name: str, sql: str | None = None) -> None:
        self._profiler = profiler
        self._name = name
        self._sql = sql
        self._local = threading.local()

    def __enter__(self) -> _ProfileContext:
        stack: list[float] | None = getattr(self._local, "starts", None)
        if stack is None:
            stack = []
            self._local.starts = stack
        stack.append(time.perf_counter())
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        stack: list[float] = self._local.starts
        started = stack.pop()
        elapsed_ms = max(0.0, (time.perf_counter() - started) * 1000.0)
        self._profiler.record(self._name, elapsed_ms, sql=self._sql)


def audit_standard_queries(db_path: str | Path) -> AuditReport:
    """Check core :class:`core.db.Database` queries against ``EXPLAIN QUERY PLAN``.

    Opens the SQLite database at *db_path*, runs :func:`explain_query_plan` for
    each query in :data:`STANDARD_QUERIES`, and closes the connection cleanly.
    """
    path = Path(db_path)
    if not path.exists():
        raise FileNotFoundError(f"Database file not found: {path}")

    conn = sqlite3.connect(str(path), timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        results: dict[str, QueryPlan] = {}
        full_scan_queries: list[str] = []
        for name, sql, params in STANDARD_QUERIES:
            plan = explain_query_plan(conn, sql, params)
            results[name] = plan
            if plan.uses_full_scan:
                full_scan_queries.append(name)
    finally:
        conn.close()

    return AuditReport(
        db_path=str(path),
        results=results,
        full_scan_queries=tuple(full_scan_queries),
    )


class QueryProfiler:
    """Thread-safe SQLite query latency profiler and slow-query tracker.

    Supports usage as:
    * a named context manager: ``with profiler.profile("summary", sql=...): ...``
      or ``with profiler("summary", sql=...): ...``
    * a bare context manager: ``with profiler: ...``
    * a decorator: ``@profiler`` or ``@profiler("summary", sql=...)``
    * a direct recorder: ``profiler.record("summary", 12.5, sql=...)``
    """

    def __init__(
        self,
        slow_threshold_ms: float = 50.0,
        max_samples: int = 500,
        *,
        max_slow_queries: int = 100,
        max_sql_length: int = 200,
    ) -> None:
        if slow_threshold_ms < 0:
            raise ValueError("slow_threshold_ms must be >= 0")
        if max_samples < 1:
            raise ValueError("max_samples must be >= 1")
        if max_slow_queries < 1:
            raise ValueError("max_slow_queries must be >= 1")
        if max_sql_length < 4:
            raise ValueError("max_sql_length must be >= 4")

        self.slow_threshold_ms = float(slow_threshold_ms)
        self.max_samples = int(max_samples)
        self.max_slow_queries = int(max_slow_queries)
        self.max_sql_length = int(max_sql_length)

        self._lock = threading.Lock()
        self._buckets: dict[str, _QueryBucket] = {}
        self._slow_queries: deque[SlowQueryRecord] = deque(maxlen=self.max_slow_queries)
        self._local = threading.local()

    def profile(self, name: str, sql: str | None = None) -> _ProfileContext:
        """Return a reusable context manager / decorator recording under *name*."""
        if not name or not name.strip():
            raise ValueError("query name must be non-empty")
        return _ProfileContext(self, name, sql=sql)

    @overload
    def __call__(self, target: Callable[P, T], *, sql: str | None = None) -> Callable[P, T]: ...

    @overload
    def __call__(self, target: str, *, sql: str | None = None) -> _ProfileContext: ...

    def __call__(
        self,
        target: str | Callable[P, T],
        *,
        sql: str | None = None,
    ) -> _ProfileContext | Callable[P, T]:
        """Use as ``@profiler``, ``@profiler("name")``, or ``with profiler("name"):``."""
        if isinstance(target, str):
            return self.profile(target, sql=sql)

        if callable(target):
            query_name = getattr(target, "__qualname__", None) or getattr(target, "__name__", "callable")

            @wraps(target)
            def wrapper(*args: P.args, **kwargs: P.kwargs) -> T:
                started = time.perf_counter()
                try:
                    return target(*args, **kwargs)
                finally:
                    elapsed_ms = max(0.0, (time.perf_counter() - started) * 1000.0)
                    self.record(query_name, elapsed_ms, sql=sql)

            return wrapper

        raise TypeError("QueryProfiler must be called with a query name (str) or a callable")

    def __enter__(self) -> QueryProfiler:
        stack: list[float] | None = getattr(self._local, "starts", None)
        if stack is None:
            stack = []
            self._local.starts = stack
        stack.append(time.perf_counter())
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        stack: list[float] = self._local.starts
        started = stack.pop()
        elapsed_ms = max(0.0, (time.perf_counter() - started) * 1000.0)
        self.record("default", elapsed_ms)

    def record(self, name: str, duration_ms: float, *, sql: str | None = None) -> None:
        """Record a single query execution latency in milliseconds."""
        if not name or not name.strip():
            raise ValueError("query name must be non-empty")
        duration = float(duration_ms)
        if duration < 0:
            raise ValueError("duration_ms must be >= 0")

        is_slow = duration >= self.slow_threshold_ms
        slow_entry: SlowQueryRecord | None = None
        if is_slow:
            slow_entry = SlowQueryRecord(
                name=name,
                duration_ms=duration,
                sql=redact_sql(sql, max_length=self.max_sql_length),
                ts=utc_now(),
            )

        with self._lock:
            bucket = self._buckets.get(name)
            if bucket is None:
                bucket = _QueryBucket(self.max_samples)
                self._buckets[name] = bucket
            bucket.add(duration, is_slow)
            if slow_entry is not None:
                self._slow_queries.append(slow_entry)

    def stats(self, name: str | None = None) -> dict[str, Any] | None:
        """Return latency stats for all queries, or for a single *name*."""
        with self._lock:
            if name is not None:
                bucket = self._buckets.get(name)
                return bucket.summarize() if bucket is not None else None
            return {query_name: bucket.summarize() for query_name, bucket in self._buckets.items()}

    def slow_queries(self, limit: int | None = None) -> list[dict[str, Any]]:
        """Return recent slow queries (newest first) with redacted SQL."""
        with self._lock:
            records = list(reversed(self._slow_queries))
        if limit is not None:
            records = records[: max(0, int(limit))]
        return [record.to_dict() for record in records]

    def snapshot(self) -> dict[str, Any]:
        """Return a JSON-serializable snapshot of profiler stats and slow queries."""
        with self._lock:
            queries = {name: bucket.summarize() for name, bucket in self._buckets.items()}
            slow = [record.to_dict() for record in reversed(self._slow_queries)]
        return {
            "slow_threshold_ms": self.slow_threshold_ms,
            "max_samples": self.max_samples,
            "queries": queries,
            "slow_queries": slow,
        }

    def reset(self) -> None:
        """Clear all recorded latency buckets and slow-query history."""
        with self._lock:
            self._buckets.clear()
            self._slow_queries.clear()

    audit_standard_queries = staticmethod(audit_standard_queries)
