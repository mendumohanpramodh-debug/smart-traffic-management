"""Hourly and daily traffic metrics rollup engine for fast historical reporting.

Pre-aggregates raw ``lane_metrics`` and ``violations`` rows into idempotent
``hourly_lane_rollups`` and ``daily_lane_rollups`` tables keyed by
``(bucket_start, lane)``.
"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

ROLLUP_SCHEMA = """
CREATE TABLE IF NOT EXISTS hourly_lane_rollups (
    bucket_start TEXT NOT NULL,
    lane TEXT NOT NULL,
    sample_count INTEGER NOT NULL DEFAULT 0,
    avg_vehicles REAL NOT NULL DEFAULT 0.0,
    max_vehicles INTEGER NOT NULL DEFAULT 0,
    min_vehicles INTEGER NOT NULL DEFAULT 0,
    avg_density REAL NOT NULL DEFAULT 0.0,
    congested_samples INTEGER NOT NULL DEFAULT 0,
    violations_count INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (bucket_start, lane)
);
CREATE INDEX IF NOT EXISTS idx_hourly_lane_rollups_lane_bucket
    ON hourly_lane_rollups(lane, bucket_start);

CREATE TABLE IF NOT EXISTS daily_lane_rollups (
    bucket_start TEXT NOT NULL,
    lane TEXT NOT NULL,
    sample_count INTEGER NOT NULL DEFAULT 0,
    avg_vehicles REAL NOT NULL DEFAULT 0.0,
    max_vehicles INTEGER NOT NULL DEFAULT 0,
    min_vehicles INTEGER NOT NULL DEFAULT 0,
    avg_density REAL NOT NULL DEFAULT 0.0,
    congested_samples INTEGER NOT NULL DEFAULT 0,
    violations_count INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (bucket_start, lane)
);
CREATE INDEX IF NOT EXISTS idx_daily_lane_rollups_lane_bucket
    ON daily_lane_rollups(lane, bucket_start);
"""

# Numeric density scale aligned with detection.traffic_density.LEVELS.
DENSITY_SCORES: dict[str, float] = {
    "CLEAR": 0.0,
    "LIGHT": 0.25,
    "MODERATE": 0.5,
    "MEDIUM": 0.5,
    "HEAVY": 0.75,
    "CONGESTED": 1.0,
}

CONGESTED_LEVELS: frozenset[str] = frozenset({"CONGESTED"})

_ROLLUP_COLUMNS = (
    "bucket_start",
    "lane",
    "sample_count",
    "avg_vehicles",
    "max_vehicles",
    "min_vehicles",
    "avg_density",
    "congested_samples",
    "violations_count",
    "updated_at",
)


def _parse_utc(value: datetime | str | None) -> datetime:
    """Normalize a datetime, ISO-8601 string, or None to a UTC-aware datetime."""
    if value is None:
        return datetime.now(timezone.utc)
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
    if isinstance(value, str):
        text = value.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        dt = datetime.fromisoformat(text)
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    raise TypeError(f"Unsupported timestamp type: {type(value).__name__}")


def _try_parse_utc(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return _parse_utc(value)
    except (TypeError, ValueError):
        return None


def _truncate_hour(dt: datetime) -> datetime:
    return dt.astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0)


def _truncate_day(dt: datetime) -> datetime:
    return dt.astimezone(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)


def _format_ts(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def _density_to_score(density_level: str | None) -> float:
    if not density_level:
        return 0.0
    normalized = str(density_level).strip().upper()
    if normalized in DENSITY_SCORES:
        return DENSITY_SCORES[normalized]
    try:
        return float(normalized)
    except ValueError:
        return 0.0


def _is_congested(density_level: str | None) -> bool:
    if not density_level:
        return False
    return str(density_level).strip().upper() in CONGESTED_LEVELS


def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "bucket_start": str(row["bucket_start"]),
        "lane": str(row["lane"]),
        "sample_count": int(row["sample_count"]),
        "avg_vehicles": float(row["avg_vehicles"]),
        "max_vehicles": int(row["max_vehicles"]),
        "min_vehicles": int(row["min_vehicles"]),
        "avg_density": float(row["avg_density"]),
        "congested_samples": int(row["congested_samples"]),
        "violations_count": int(row["violations_count"]),
        "updated_at": str(row["updated_at"]),
    }


class RollupEngine:
    """Computes and queries hourly and daily per-lane traffic rollups."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        if str(db_path) != ":memory:":
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.ensure_schema()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    @staticmethod
    def _table_exists(conn: sqlite3.Connection, table_name: str) -> bool:
        row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
            (table_name,),
        ).fetchone()
        return row is not None

    def ensure_schema(self) -> None:
        """Idempotently create the hourly and daily rollup tables and indexes."""
        with self._connect() as conn:
            if str(self.db_path) != ":memory:":
                conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(ROLLUP_SCHEMA)

    def _compute_rollups(
        self,
        *,
        target_table: str,
        truncate_fn,
        window_delta: timedelta,
        now: datetime | str | None = None,
    ) -> int:
        now_dt = _parse_utc(now)
        since_bucket = truncate_fn(now_dt - window_delta)
        # Buffer the SQL pre-filter by 1 day so non-UTC ISO offsets near the
        # boundary are never excluded before exact UTC filtering in Python.
        sql_since = _format_ts(since_bucket - timedelta(days=1))
        updated_at = _format_ts(now_dt)

        # Accumulators keyed by (bucket_start_iso, lane).
        buckets: dict[tuple[str, str], dict[str, Any]] = {}

        with self._connect() as conn:
            if self._table_exists(conn, "lane_metrics"):
                metric_rows = conn.execute(
                    "SELECT ts, lane_id, vehicle_count, density_level "
                    "FROM lane_metrics WHERE ts >= ?",
                    (sql_since,),
                ).fetchall()
                for row in metric_rows:
                    row_dt = _try_parse_utc(row["ts"])
                    if row_dt is None or row_dt < since_bucket or row_dt > now_dt:
                        continue
                    lane = row["lane_id"]
                    if not lane:
                        continue
                    bucket_start = _format_ts(truncate_fn(row_dt))
                    key = (bucket_start, str(lane))
                    count = int(row["vehicle_count"])
                    density_score = _density_to_score(row["density_level"])
                    congested = 1 if _is_congested(row["density_level"]) else 0

                    acc = buckets.get(key)
                    if acc is None:
                        buckets[key] = {
                            "sample_count": 1,
                            "vehicles_sum": count,
                            "max_vehicles": count,
                            "min_vehicles": count,
                            "density_sum": density_score,
                            "congested_samples": congested,
                            "violations_count": 0,
                        }
                    else:
                        acc["sample_count"] += 1
                        acc["vehicles_sum"] += count
                        if count > acc["max_vehicles"]:
                            acc["max_vehicles"] = count
                        if count < acc["min_vehicles"]:
                            acc["min_vehicles"] = count
                        acc["density_sum"] += density_score
                        acc["congested_samples"] += congested

            if self._table_exists(conn, "violations"):
                violation_rows = conn.execute(
                    "SELECT ts, lane_id FROM violations WHERE ts >= ?",
                    (sql_since,),
                ).fetchall()
                for row in violation_rows:
                    row_dt = _try_parse_utc(row["ts"])
                    if row_dt is None or row_dt < since_bucket or row_dt > now_dt:
                        continue
                    lane = row["lane_id"]
                    if not lane:
                        continue
                    bucket_start = _format_ts(truncate_fn(row_dt))
                    key = (bucket_start, str(lane))
                    acc = buckets.get(key)
                    if acc is None:
                        buckets[key] = {
                            "sample_count": 0,
                            "vehicles_sum": 0,
                            "max_vehicles": 0,
                            "min_vehicles": 0,
                            "density_sum": 0.0,
                            "congested_samples": 0,
                            "violations_count": 1,
                        }
                    else:
                        acc["violations_count"] += 1

            if not buckets:
                return 0

            records = []
            for (bucket_start, lane), acc in sorted(buckets.items()):
                samples = acc["sample_count"]
                if samples > 0:
                    avg_vehicles = round(acc["vehicles_sum"] / samples, 4)
                    avg_density = round(acc["density_sum"] / samples, 4)
                    max_vehicles = acc["max_vehicles"]
                    min_vehicles = acc["min_vehicles"]
                else:
                    avg_vehicles = 0.0
                    avg_density = 0.0
                    max_vehicles = 0
                    min_vehicles = 0

                records.append(
                    (
                        bucket_start,
                        lane,
                        samples,
                        avg_vehicles,
                        max_vehicles,
                        min_vehicles,
                        avg_density,
                        acc["congested_samples"],
                        acc["violations_count"],
                        updated_at,
                    )
                )

            placeholders = ", ".join("?" for _ in _ROLLUP_COLUMNS)
            cols = ", ".join(_ROLLUP_COLUMNS)
            conn.executemany(
                f"INSERT OR REPLACE INTO {target_table} ({cols}) VALUES ({placeholders})",
                records,
            )
            return len(records)

    def compute_hourly(
        self,
        since_hours: int = 48,
        now: datetime | str | None = None,
    ) -> int:
        """Compute and upsert hourly per-lane rollups for the last ``since_hours``."""
        if since_hours < 0:
            raise ValueError("since_hours must be non-negative")
        return self._compute_rollups(
            target_table="hourly_lane_rollups",
            truncate_fn=_truncate_hour,
            window_delta=timedelta(hours=since_hours),
            now=now,
        )

    def compute_daily(
        self,
        since_days: int = 30,
        now: datetime | str | None = None,
    ) -> int:
        """Compute and upsert daily per-lane rollups for the last ``since_days``."""
        if since_days < 0:
            raise ValueError("since_days must be non-negative")
        return self._compute_rollups(
            target_table="daily_lane_rollups",
            truncate_fn=_truncate_day,
            window_delta=timedelta(days=since_days),
            now=now,
        )

    def _query_rollups(
        self,
        *,
        source_table: str,
        truncate_fn,
        window_delta: timedelta,
        lane: str | None = None,
        now: datetime | str | None = None,
    ) -> list[dict[str, Any]]:
        now_dt = _parse_utc(now)
        since_bucket = _format_ts(truncate_fn(now_dt - window_delta))
        until_bucket = _format_ts(truncate_fn(now_dt))
        cols = ", ".join(_ROLLUP_COLUMNS)

        with self._connect() as conn:
            if lane is not None:
                rows = conn.execute(
                    f"SELECT {cols} FROM {source_table} "
                    "WHERE lane = ? AND bucket_start >= ? AND bucket_start <= ? "
                    "ORDER BY bucket_start ASC, lane ASC",
                    (lane, since_bucket, until_bucket),
                ).fetchall()
            else:
                rows = conn.execute(
                    f"SELECT {cols} FROM {source_table} "
                    "WHERE bucket_start >= ? AND bucket_start <= ? "
                    "ORDER BY bucket_start ASC, lane ASC",
                    (since_bucket, until_bucket),
                ).fetchall()

        return [_row_to_dict(r) for r in rows]

    def query_hourly(
        self,
        lane: str | None = None,
        hours: int = 24,
        now: datetime | str | None = None,
    ) -> list[dict[str, Any]]:
        """Query hourly rollups as clean JSON-ready dicts."""
        if hours < 0:
            raise ValueError("hours must be non-negative")
        return self._query_rollups(
            source_table="hourly_lane_rollups",
            truncate_fn=_truncate_hour,
            window_delta=timedelta(hours=hours),
            lane=lane,
            now=now,
        )

    def query_daily(
        self,
        lane: str | None = None,
        days: int = 7,
        now: datetime | str | None = None,
    ) -> list[dict[str, Any]]:
        """Query daily rollups as clean JSON-ready dicts."""
        if days < 0:
            raise ValueError("days must be non-negative")
        return self._query_rollups(
            source_table="daily_lane_rollups",
            truncate_fn=_truncate_day,
            window_delta=timedelta(days=days),
            lane=lane,
            now=now,
        )
