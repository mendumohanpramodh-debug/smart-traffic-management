"""Peak-hour, lane comparison, and congestion trend analytics over SQLite.

Queries the ``lane_metrics``, ``violations``, and ``signal_events`` tables
created by :mod:`core.db` using pure SQLite queries and returns strictly
JSON-serializable structures.
"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

CONGESTION_LEVELS: tuple[str, ...] = ("HEAVY", "CONGESTED")
_CONGESTION_SQL_LIST = ", ".join(f"'{level}'" for level in CONGESTION_LEVELS)


def _resolve_now(now: datetime | str | None) -> datetime:
    """Normalize ``now`` into a timezone-aware UTC :class:`datetime`."""
    if now is None:
        return datetime.now(timezone.utc)
    if isinstance(now, str):
        parsed = datetime.fromisoformat(now)
    elif isinstance(now, datetime):
        parsed = now
    else:
        raise TypeError("now must be a datetime, ISO-8601 string, or None")

    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _iso(dt: datetime) -> str:
    """Format a UTC datetime to match ``core.db.utc_now()``."""
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def _validate_positive(name: str, value: int | float) -> float:
    if isinstance(value, bool) or value <= 0:
        raise ValueError(f"{name} must be positive, got {value!r}")
    return float(value)


def _safe_pct_delta(current: float, previous: float) -> float | None:
    """Compute percentage change safely without division by zero or non-JSON floats.

    Returns ``0.0`` when both values are zero, ``None`` when the baseline is
    zero and ``current`` is non-zero, and the rounded percentage delta otherwise.
    """
    if previous == 0:
        return 0.0 if current == 0 else None
    return round(((current - previous) / previous) * 100.0, 2)


def _metric_delta(current: int | float, previous: int | float, *, is_int: bool = False) -> dict[str, Any]:
    diff = current - previous
    return {
        "current": int(current) if is_int else round(float(current), 2),
        "previous": int(previous) if is_int else round(float(previous), 2),
        "delta": int(diff) if is_int else round(float(diff), 2),
        "delta_pct": _safe_pct_delta(float(current), float(previous)),
    }


class TrafficAnalytics:
    """Read-only SQLite analytics over the Smart Traffic Management schema."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection | None]:
        """Yield a SQLite connection if the database file exists, else ``None``."""
        if not self.db_path.exists():
            yield None
            return
        conn = sqlite3.connect(self.db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
        finally:
            conn.close()

    @staticmethod
    def _existing_tables(conn: sqlite3.Connection) -> set[str]:
        rows = conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        return {str(row["name"]) for row in rows}

    # ------------------------------------------------------------------
    def peak_hours(
        self,
        days: int = 7,
        top_n: int = 5,
        now: datetime | str | None = None,
    ) -> list[dict[str, Any]]:
        """Rank hours of day (``"00"``..``"23"``) by average vehicle volume and congestion frequency."""
        _validate_positive("days", days)
        if isinstance(top_n, bool) or top_n < 0:
            raise ValueError(f"top_n must be >= 0, got {top_n!r}")
        if top_n == 0:
            return []

        end_dt = _resolve_now(now)
        start_dt = end_dt - timedelta(days=days)
        start_iso, end_iso = _iso(start_dt), _iso(end_dt)

        with self._connect() as conn:
            if conn is None or "lane_metrics" not in self._existing_tables(conn):
                return []

            rows = conn.execute(
                f"""
                SELECT
                    strftime('%H', ts) AS hour,
                    AVG(vehicle_count) AS avg_vehicles,
                    MAX(vehicle_count) AS peak_vehicles,
                    COUNT(*) AS sample_count,
                    SUM(
                        CASE
                            WHEN UPPER(COALESCE(density_level, '')) IN ({_CONGESTION_SQL_LIST})
                            THEN 1 ELSE 0
                        END
                    ) AS congested_samples,
                    (
                        100.0 * SUM(
                            CASE
                                WHEN UPPER(COALESCE(density_level, '')) IN ({_CONGESTION_SQL_LIST})
                                THEN 1 ELSE 0
                            END
                        ) / COUNT(*)
                    ) AS congestion_rate
                FROM lane_metrics
                WHERE ts >= ? AND ts <= ?
                  AND strftime('%H', ts) IS NOT NULL
                GROUP BY hour
                ORDER BY avg_vehicles DESC, congestion_rate DESC, hour ASC
                LIMIT ?
                """,
                (start_iso, end_iso, int(top_n)),
            ).fetchall()

        return [
            {
                "hour": str(row["hour"]),
                "avg_vehicles": round(float(row["avg_vehicles"] or 0.0), 2),
                "peak_vehicles": int(row["peak_vehicles"] or 0),
                "sample_count": int(row["sample_count"] or 0),
                "congested_samples": int(row["congested_samples"] or 0),
                "congestion_rate": round(float(row["congestion_rate"] or 0.0), 2),
            }
            for row in rows
        ]

    # ------------------------------------------------------------------
    def lane_comparison(
        self,
        hours: int = 24,
        now: datetime | str | None = None,
    ) -> list[dict[str, Any]]:
        """Compare all lanes by avg/peak vehicles, congestion %, violations, and signal switches."""
        _validate_positive("hours", hours)
        end_dt = _resolve_now(now)
        start_dt = end_dt - timedelta(hours=hours)
        start_iso, end_iso = _iso(start_dt), _iso(end_dt)

        with self._connect() as conn:
            if conn is None:
                return []
            tables = self._existing_tables(conn)
            has_metrics = "lane_metrics" in tables
            has_violations = "violations" in tables
            has_signals = "signal_events" in tables
            if not (has_metrics or has_violations or has_signals):
                return []

            metrics_cte = (
                f"""
                SELECT
                    lane_id,
                    AVG(vehicle_count) AS avg_vehicles,
                    MAX(vehicle_count) AS peak_vehicles,
                    COUNT(*) AS sample_count,
                    (
                        100.0 * SUM(
                            CASE
                                WHEN UPPER(COALESCE(density_level, '')) IN ({_CONGESTION_SQL_LIST})
                                THEN 1 ELSE 0
                            END
                        ) / COUNT(*)
                    ) AS congestion_pct
                FROM lane_metrics
                WHERE ts >= ? AND ts <= ?
                GROUP BY lane_id
                """
                if has_metrics
                else (
                    "SELECT NULL AS lane_id, 0.0 AS avg_vehicles, 0 AS peak_vehicles, "
                    "0 AS sample_count, 0.0 AS congestion_pct WHERE 0"
                )
            )
            violations_cte = (
                """
                SELECT
                    COALESCE(NULLIF(lane_id, ''), 'unknown') AS lane_id,
                    COUNT(*) AS violation_count
                FROM violations
                WHERE ts >= ? AND ts <= ?
                GROUP BY COALESCE(NULLIF(lane_id, ''), 'unknown')
                """
                if has_violations
                else "SELECT NULL AS lane_id, 0 AS violation_count WHERE 0"
            )
            signals_cte = (
                """
                SELECT
                    lane_id,
                    COUNT(*) AS signal_switches
                FROM signal_events
                WHERE ts >= ? AND ts <= ?
                GROUP BY lane_id
                """
                if has_signals
                else "SELECT NULL AS lane_id, 0 AS signal_switches WHERE 0"
            )

            params: list[Any] = []
            if has_metrics:
                params.extend([start_iso, end_iso])
            if has_violations:
                params.extend([start_iso, end_iso])
            if has_signals:
                params.extend([start_iso, end_iso])

            rows = conn.execute(
                f"""
                WITH
                    metrics_agg AS ({metrics_cte}),
                    violations_agg AS ({violations_cte}),
                    signals_agg AS ({signals_cte}),
                    all_lanes AS (
                        SELECT lane_id FROM metrics_agg
                        UNION
                        SELECT lane_id FROM violations_agg
                        UNION
                        SELECT lane_id FROM signals_agg
                    )
                SELECT
                    l.lane_id AS lane_id,
                    COALESCE(m.avg_vehicles, 0.0) AS avg_vehicles,
                    COALESCE(m.peak_vehicles, 0) AS peak_vehicles,
                    COALESCE(m.sample_count, 0) AS sample_count,
                    COALESCE(m.congestion_pct, 0.0) AS congestion_pct,
                    COALESCE(v.violation_count, 0) AS violation_count,
                    COALESCE(s.signal_switches, 0) AS signal_switches
                FROM all_lanes l
                LEFT JOIN metrics_agg m ON m.lane_id = l.lane_id
                LEFT JOIN violations_agg v ON v.lane_id = l.lane_id
                LEFT JOIN signals_agg s ON s.lane_id = l.lane_id
                WHERE l.lane_id IS NOT NULL
                ORDER BY avg_vehicles DESC, violation_count DESC, lane_id ASC
                """,
                params,
            ).fetchall()

        return [
            {
                "lane_id": str(row["lane_id"]),
                "avg_vehicles": round(float(row["avg_vehicles"]), 2),
                "peak_vehicles": int(row["peak_vehicles"]),
                "sample_count": int(row["sample_count"]),
                "congestion_pct": round(float(row["congestion_pct"]), 2),
                "violation_count": int(row["violation_count"]),
                "signal_switches": int(row["signal_switches"]),
            }
            for row in rows
        ]

    # ------------------------------------------------------------------
    def violation_hotspots(
        self,
        days: int = 7,
        now: datetime | str | None = None,
    ) -> dict[str, Any]:
        """Group violations by ``(lane, violation_type)`` and hour-of-day."""
        _validate_positive("days", days)
        end_dt = _resolve_now(now)
        start_dt = end_dt - timedelta(days=days)
        start_iso, end_iso = _iso(start_dt), _iso(end_dt)

        empty_result: dict[str, Any] = {
            "window_days": days,
            "total_violations": 0,
            "by_lane_and_type": [],
            "by_hour": [],
        }

        with self._connect() as conn:
            if conn is None or "violations" not in self._existing_tables(conn):
                return empty_result

            total_row = conn.execute(
                "SELECT COUNT(*) AS n FROM violations WHERE ts >= ? AND ts <= ?",
                (start_iso, end_iso),
            ).fetchone()
            total = int(total_row["n"]) if total_row else 0
            if total == 0:
                return empty_result

            lane_type_rows = conn.execute(
                """
                SELECT
                    COALESCE(NULLIF(lane_id, ''), 'unknown') AS lane_id,
                    type AS violation_type,
                    COUNT(*) AS count
                FROM violations
                WHERE ts >= ? AND ts <= ?
                GROUP BY COALESCE(NULLIF(lane_id, ''), 'unknown'), type
                ORDER BY count DESC, lane_id ASC, violation_type ASC
                """,
                (start_iso, end_iso),
            ).fetchall()

            hour_rows = conn.execute(
                """
                SELECT
                    strftime('%H', ts) AS hour,
                    COUNT(*) AS count
                FROM violations
                WHERE ts >= ? AND ts <= ?
                  AND strftime('%H', ts) IS NOT NULL
                GROUP BY hour
                ORDER BY count DESC, hour ASC
                """,
                (start_iso, end_iso),
            ).fetchall()

        return {
            "window_days": days,
            "total_violations": total,
            "by_lane_and_type": [
                {
                    "lane_id": str(row["lane_id"]),
                    "violation_type": str(row["violation_type"]),
                    "count": int(row["count"]),
                    "share_pct": round((int(row["count"]) / total) * 100.0, 2),
                }
                for row in lane_type_rows
            ],
            "by_hour": [
                {
                    "hour": str(row["hour"]),
                    "count": int(row["count"]),
                    "share_pct": round((int(row["count"]) / total) * 100.0, 2),
                }
                for row in hour_rows
            ],
        }

    # ------------------------------------------------------------------
    def _window_stats(
        self,
        conn: sqlite3.Connection | None,
        tables: set[str],
        start_iso: str,
        end_iso: str,
        *,
        inclusive_end: bool,
    ) -> dict[str, Any]:
        upper_op = "<=" if inclusive_end else "<"
        avg_vehicles = 0.0
        peak_vehicles = 0
        congestion_pct = 0.0
        violations = 0
        signal_switches = 0

        if conn is None:
            return {
                "avg_vehicles": avg_vehicles,
                "peak_vehicles": peak_vehicles,
                "congestion_pct": congestion_pct,
                "violations": violations,
                "signal_switches": signal_switches,
            }

        if "lane_metrics" in tables:
            row = conn.execute(
                f"""
                SELECT
                    AVG(vehicle_count) AS avg_vehicles,
                    MAX(vehicle_count) AS peak_vehicles,
                    COUNT(*) AS sample_count,
                    SUM(
                        CASE
                            WHEN UPPER(COALESCE(density_level, '')) IN ({_CONGESTION_SQL_LIST})
                            THEN 1 ELSE 0
                        END
                    ) AS congested_samples
                FROM lane_metrics
                WHERE ts >= ? AND ts {upper_op} ?
                """,
                (start_iso, end_iso),
            ).fetchone()
            if row and int(row["sample_count"] or 0) > 0:
                sample_count = int(row["sample_count"])
                congested_samples = int(row["congested_samples"] or 0)
                avg_vehicles = round(float(row["avg_vehicles"] or 0.0), 2)
                peak_vehicles = int(row["peak_vehicles"] or 0)
                congestion_pct = round((congested_samples / sample_count) * 100.0, 2)

        if "violations" in tables:
            row = conn.execute(
                f"SELECT COUNT(*) AS n FROM violations WHERE ts >= ? AND ts {upper_op} ?",
                (start_iso, end_iso),
            ).fetchone()
            violations = int(row["n"] or 0) if row else 0

        if "signal_events" in tables:
            row = conn.execute(
                f"SELECT COUNT(*) AS n FROM signal_events WHERE ts >= ? AND ts {upper_op} ?",
                (start_iso, end_iso),
            ).fetchone()
            signal_switches = int(row["n"] or 0) if row else 0

        return {
            "avg_vehicles": avg_vehicles,
            "peak_vehicles": peak_vehicles,
            "congestion_pct": congestion_pct,
            "violations": violations,
            "signal_switches": signal_switches,
        }

    def period_over_period(
        self,
        hours: int = 24,
        now: datetime | str | None = None,
    ) -> dict[str, Any]:
        """Compare the current ``hours`` window against the immediately preceding equal window."""
        _validate_positive("hours", hours)
        end_dt = _resolve_now(now)
        current_start_dt = end_dt - timedelta(hours=hours)
        prev_start_dt = current_start_dt - timedelta(hours=hours)

        current_start_iso = _iso(current_start_dt)
        current_end_iso = _iso(end_dt)
        prev_start_iso = _iso(prev_start_dt)

        with self._connect() as conn:
            tables = self._existing_tables(conn) if conn is not None else set()
            current = self._window_stats(
                conn, tables, current_start_iso, current_end_iso, inclusive_end=True
            )
            previous = self._window_stats(
                conn, tables, prev_start_iso, current_start_iso, inclusive_end=False
            )

        return {
            "window_hours": hours,
            "current_window": {"start": current_start_iso, "end": current_end_iso},
            "previous_window": {"start": prev_start_iso, "end": current_start_iso},
            "metrics": {
                "avg_vehicles": _metric_delta(current["avg_vehicles"], previous["avg_vehicles"]),
                "peak_vehicles": _metric_delta(
                    current["peak_vehicles"], previous["peak_vehicles"], is_int=True
                ),
                "congestion_pct": _metric_delta(current["congestion_pct"], previous["congestion_pct"]),
                "violations": _metric_delta(
                    current["violations"], previous["violations"], is_int=True
                ),
                "signal_switches": _metric_delta(
                    current["signal_switches"], previous["signal_switches"], is_int=True
                ),
            },
        }

    # ------------------------------------------------------------------
    def executive_report(
        self,
        hours: int = 24,
        days: int = 7,
        now: datetime | str | None = None,
    ) -> dict[str, Any]:
        """Combine all analytics into a single JSON-serializable report dictionary."""
        _validate_positive("hours", hours)
        _validate_positive("days", days)
        resolved_now = _resolve_now(now)

        return {
            "generated_at": _iso(resolved_now),
            "window_hours": hours,
            "window_days": days,
            "peak_hours": self.peak_hours(days=days, now=resolved_now),
            "lane_comparison": self.lane_comparison(hours=hours, now=resolved_now),
            "violation_hotspots": self.violation_hotspots(days=days, now=resolved_now),
            "period_over_period": self.period_over_period(hours=hours, now=resolved_now),
        }
