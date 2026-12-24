"""Standalone Analytics REST API Flask Blueprint.

Provides read-only traffic analytics endpoints backed directly by
``core.db.Database`` SQLite tables (``lane_metrics``, ``violations``,
``signal_events``) and protected by ``core.security.api_auth``.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any

from flask import Blueprint, Flask, Response, current_app, jsonify, request

from core.db import Database
from core.security import api_auth

analytics_bp = Blueprint("analytics", __name__, url_prefix="/api/v1/analytics")

_LANE_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

_CONGESTION_WEIGHT = 0.40
_VIOLATIONS_WEIGHT = 0.40
_SIGNAL_STABILITY_WEIGHT = 0.20


@analytics_bp.after_request
def _set_cache_headers(response: Response) -> Response:
    response.headers["Cache-Control"] = "no-store"
    return response


def register_analytics_routes(app: Flask, *, db: Database | None = None) -> Flask:
    """Register ``analytics_bp`` on ``app`` idempotently.

    When ``db`` is supplied (for example on a standalone test app), it is wired
    into ``app.extensions['traffic']`` so both the analytics endpoints and
    ``core.security.current_user()`` can access it.
    """
    if db is not None:
        traffic_ext = app.extensions.setdefault("traffic", {})
        traffic_ext.setdefault("db", db)
        traffic_ext.setdefault("system", SimpleNamespace(db=db))
    if analytics_bp.name not in app.blueprints:
        app.register_blueprint(analytics_bp)
    return app


def _get_db() -> Database:
    traffic_ext = current_app.extensions.get("traffic")
    if isinstance(traffic_ext, dict):
        system = traffic_ext.get("system")
        if system is not None and getattr(system, "db", None) is not None:
            return system.db
        if traffic_ext.get("db") is not None:
            return traffic_ext["db"]
    configured = current_app.config.get("ANALYTICS_DB")
    if configured is not None:
        return configured
    raise RuntimeError("Traffic database is not configured on this Flask application")


def _parse_bounded_int(
    name: str,
    default: int,
    *,
    min_val: int,
    max_val: int,
) -> tuple[int | None, tuple[Response, int] | None]:
    raw = request.args.get(name)
    if raw is None or raw == "":
        return default, None
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return None, (
            jsonify({"error": f"'{name}' must be an integer between {min_val} and {max_val}"}),
            400,
        )
    if value < min_val or value > max_val:
        return None, (
            jsonify({"error": f"'{name}' must be between {min_val} and {max_val}"}),
            400,
        )
    return value, None


def _parse_optional_lane() -> tuple[str | None, tuple[Response, int] | None]:
    raw = request.args.get("lane")
    if raw is None or raw == "":
        return None, None
    lane = raw.strip()
    if not lane:
        return None, (jsonify({"error": "'lane' must be a non-empty identifier"}), 400)
    if not _LANE_PATTERN.match(lane):
        return None, (
            jsonify({"error": "'lane' must be 1..64 characters of letters, digits, '_' or '-'"}),
            400,
        )
    return lane, None


def _score_to_grade(score: float) -> str:
    if score >= 90.0:
        return "A"
    if score >= 80.0:
        return "B"
    if score >= 70.0:
        return "C"
    if score >= 60.0:
        return "D"
    return "F"


def _score_to_status(score: float) -> str:
    if score >= 85.0:
        return "optimal"
    if score >= 70.0:
        return "good"
    if score >= 50.0:
        return "degraded"
    return "critical"


@analytics_bp.route("/hourly", methods=["GET"])
@api_auth
def analytics_hourly():
    """Return hourly aggregated per-lane vehicle counts and violation counts."""
    hours, err = _parse_bounded_int("hours", 24, min_val=1, max_val=720)
    if err is not None:
        return err

    lane, err = _parse_optional_lane()
    if err is not None:
        return err

    assert hours is not None
    since = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat(timespec="seconds")
    db = _get_db()

    with db._connect() as conn:
        if lane is not None:
            metric_rows = conn.execute(
                "SELECT strftime('%Y-%m-%dT%H:00:00+00:00', ts) AS hour, "
                "lane_id, AVG(vehicle_count) AS avg_vehicles, "
                "MAX(vehicle_count) AS max_vehicles, COUNT(*) AS samples "
                "FROM lane_metrics "
                "WHERE ts >= ? AND lane_id = ? "
                "GROUP BY hour, lane_id "
                "ORDER BY hour ASC, lane_id ASC",
                (since, lane),
            ).fetchall()
            violation_rows = conn.execute(
                "SELECT strftime('%Y-%m-%dT%H:00:00+00:00', ts) AS hour, "
                "COUNT(*) AS violations "
                "FROM violations "
                "WHERE ts >= ? AND lane_id = ? "
                "GROUP BY hour "
                "ORDER BY hour ASC",
                (since, lane),
            ).fetchall()
        else:
            metric_rows = conn.execute(
                "SELECT strftime('%Y-%m-%dT%H:00:00+00:00', ts) AS hour, "
                "lane_id, AVG(vehicle_count) AS avg_vehicles, "
                "MAX(vehicle_count) AS max_vehicles, COUNT(*) AS samples "
                "FROM lane_metrics "
                "WHERE ts >= ? "
                "GROUP BY hour, lane_id "
                "ORDER BY hour ASC, lane_id ASC",
                (since,),
            ).fetchall()
            violation_rows = conn.execute(
                "SELECT strftime('%Y-%m-%dT%H:00:00+00:00', ts) AS hour, "
                "COUNT(*) AS violations "
                "FROM violations "
                "WHERE ts >= ? "
                "GROUP BY hour "
                "ORDER BY hour ASC",
                (since,),
            ).fetchall()

    buckets: dict[str, dict[str, Any]] = {}
    total_samples = 0
    total_violations = 0

    for row in metric_rows:
        hour_key = row["hour"]
        if not hour_key:
            continue
        bucket = buckets.setdefault(hour_key, {"hour": hour_key, "lanes": {}, "violations": 0})
        samples = int(row["samples"])
        total_samples += samples
        bucket["lanes"][row["lane_id"]] = {
            "avg_vehicles": round(float(row["avg_vehicles"] or 0.0), 2),
            "max_vehicles": int(row["max_vehicles"] or 0),
            "samples": samples,
        }

    for row in violation_rows:
        hour_key = row["hour"]
        if not hour_key:
            continue
        bucket = buckets.setdefault(hour_key, {"hour": hour_key, "lanes": {}, "violations": 0})
        count = int(row["violations"])
        bucket["violations"] = count
        total_violations += count

    ordered_hours = [buckets[key] for key in sorted(buckets.keys())]
    return jsonify(
        {
            "window_hours": hours,
            "lane": lane,
            "since": since,
            "hours": ordered_hours,
            "totals": {
                "samples": total_samples,
                "violations": total_violations,
            },
        }
    )


@analytics_bp.route("/peak-hours", methods=["GET"])
@api_auth
def analytics_peak_hours():
    """Return ranked peak hours of day (``00``..``23``) by average vehicle volume."""
    days, err = _parse_bounded_int("days", 7, min_val=1, max_val=90)
    if err is not None:
        return err

    top, err = _parse_bounded_int("top", 5, min_val=1, max_val=24)
    if err is not None:
        return err

    assert days is not None and top is not None
    since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")
    db = _get_db()

    with db._connect() as conn:
        rows = conn.execute(
            "SELECT strftime('%H', ts) AS hour_of_day, "
            "AVG(vehicle_count) AS avg_vehicles, "
            "MAX(vehicle_count) AS max_vehicles, "
            "COUNT(*) AS samples "
            "FROM lane_metrics "
            "WHERE ts >= ? "
            "GROUP BY hour_of_day "
            "HAVING hour_of_day IS NOT NULL "
            "ORDER BY avg_vehicles DESC, max_vehicles DESC, hour_of_day ASC "
            "LIMIT ?",
            (since, top),
        ).fetchall()

    peak_hours = [
        {
            "rank": idx,
            "hour": str(row["hour_of_day"]),
            "avg_vehicles": round(float(row["avg_vehicles"] or 0.0), 2),
            "max_vehicles": int(row["max_vehicles"] or 0),
            "samples": int(row["samples"]),
        }
        for idx, row in enumerate(rows, start=1)
    ]

    return jsonify(
        {
            "window_days": days,
            "top": top,
            "since": since,
            "peak_hours": peak_hours,
        }
    )


@analytics_bp.route("/health-score", methods=["GET"])
@api_auth
def analytics_health_score():
    """Return composite intersection health score (0..100), grade, status, and factors."""
    hours, err = _parse_bounded_int("hours", 24, min_val=1, max_val=720)
    if err is not None:
        return err

    assert hours is not None
    since = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat(timespec="seconds")
    db = _get_db()

    with db._connect() as conn:
        metric_summary = conn.execute(
            "SELECT COUNT(*) AS samples, "
            "AVG(vehicle_count) AS avg_vehicles, "
            "SUM(CASE WHEN LOWER(COALESCE(density_level, '')) IN ('high', 'critical') "
            "THEN 1 ELSE 0 END) AS high_density_samples "
            "FROM lane_metrics WHERE ts >= ?",
            (since,),
        ).fetchone()
        violation_total = int(
            conn.execute("SELECT COUNT(*) FROM violations WHERE ts >= ?", (since,)).fetchone()[0]
        )
        signal_summary = conn.execute(
            "SELECT COUNT(*) AS total, "
            "SUM(CASE WHEN LOWER(COALESCE(reason, '')) LIKE '%emergency%' "
            "OR LOWER(COALESCE(reason, '')) LIKE '%override%' THEN 1 ELSE 0 END) AS overrides "
            "FROM signal_events WHERE ts >= ?",
            (since,),
        ).fetchone()

    samples = int(metric_summary["samples"] or 0)
    avg_vehicles = round(float(metric_summary["avg_vehicles"] or 0.0), 2) if samples > 0 else 0.0
    high_density_samples = int(metric_summary["high_density_samples"] or 0)
    high_density_ratio = round(high_density_samples / samples, 4) if samples > 0 else 0.0

    if samples > 0:
        congestion_penalty = min(70.0, avg_vehicles * 2.5) + (high_density_ratio * 30.0)
        congestion_score = round(max(0.0, 100.0 - congestion_penalty), 2)
    else:
        congestion_score = 100.0

    violations_per_hour = round(violation_total / hours, 4)
    violations_score = round(max(0.0, 100.0 - min(100.0, violations_per_hour * 10.0)), 2)

    signal_changes = int(signal_summary["total"] or 0)
    overrides = int(signal_summary["overrides"] or 0)
    overrides_per_hour = round(overrides / hours, 4)
    signal_stability_score = round(max(0.0, 100.0 - min(100.0, overrides_per_hour * 20.0)), 2)

    composite = round(
        max(
            0.0,
            min(
                100.0,
                _CONGESTION_WEIGHT * congestion_score
                + _VIOLATIONS_WEIGHT * violations_score
                + _SIGNAL_STABILITY_WEIGHT * signal_stability_score,
            ),
        ),
        2,
    )
    has_data = (samples > 0) or (violation_total > 0) or (signal_changes > 0)

    return jsonify(
        {
            "window_hours": hours,
            "since": since,
            "score": composite,
            "grade": _score_to_grade(composite),
            "status": _score_to_status(composite),
            "has_data": has_data,
            "factors": {
                "congestion": {
                    "score": congestion_score,
                    "weight": _CONGESTION_WEIGHT,
                    "avg_vehicles": avg_vehicles,
                    "high_density_ratio": high_density_ratio,
                    "samples": samples,
                },
                "violations": {
                    "score": violations_score,
                    "weight": _VIOLATIONS_WEIGHT,
                    "total": violation_total,
                    "per_hour": violations_per_hour,
                },
                "signal_stability": {
                    "score": signal_stability_score,
                    "weight": _SIGNAL_STABILITY_WEIGHT,
                    "signal_changes": signal_changes,
                    "overrides": overrides,
                    "overrides_per_hour": overrides_per_hour,
                },
            },
        }
    )
