"""Deterministic Intersection Health Score calculator for dashboards and SLA reporting.

Computes a bounded ``0..100`` composite health score from four transparent,
weighted operational dimensions:

- **Congestion** (40%): average vehicle density per lane.
- **Compliance** (30%): hourly violation rate.
- **Signal stability** (20%): hourly signal switching cadence and emergency
  preemptions.
- **System availability** (10%): live processing worker health.

Also provides :func:`evaluate_database_health_score` to evaluate the score
directly from ``core/db.py``'s SQLite schema (``lane_metrics``, ``violations``,
and ``signal_events``).
"""

from __future__ import annotations

import math
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

# Transparent factor weights (must sum to 1.0).
WEIGHT_CONGESTION = 0.40
WEIGHT_COMPLIANCE = 0.30
WEIGHT_SIGNAL_STABILITY = 0.20
WEIGHT_AVAILABILITY = 0.10

# Domain-calibrated saturation thresholds.
# Aligned with detection/traffic_density.py (>25 vehicles/lane = CONGESTED).
MAX_AVG_DENSITY = 30.0
MAX_VIOLATION_RATE_PER_HOUR = 20.0
NORMAL_SIGNAL_SWITCHES_PER_HOUR = 60.0
MAX_EXCESS_SIGNAL_SWITCHES_PER_HOUR = 120.0
EMERGENCY_EVENT_PENALTY = 5.0


@dataclass(frozen=True)
class HealthScoreResult:
    """Deterministic output of an intersection health evaluation."""

    score: float
    grade: str
    status: str
    factors: dict[str, dict[str, Any]]
    recommendations: list[str]

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable copy of the health score result."""
        return {
            "score": self.score,
            "grade": self.grade,
            "status": self.status,
            "factors": {key: dict(value) for key, value in self.factors.items()},
            "recommendations": list(self.recommendations),
        }


def _clamp(value: float, low: float = 0.0, high: float = 100.0) -> float:
    return max(low, min(high, value))


def _non_negative_float(value: float, name: str) -> float:
    number = float(value)
    if math.isnan(number):
        raise ValueError(f"{name} must not be NaN")
    return max(0.0, number)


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
    if score >= 90.0:
        return "optimal"
    if score >= 80.0:
        return "good"
    if score >= 60.0:
        return "degraded"
    return "critical"


def _build_recommendations(
    *,
    congestion_score: float,
    compliance_score: float,
    stability_score: float,
    emergency_events: int,
    worker_healthy: bool,
) -> list[str]:
    recommendations: list[str] = []

    if not worker_healthy:
        recommendations.append(
            "Inspect live video worker health and restart the processing service to restore full monitoring availability."
        )

    if congestion_score < 50.0:
        recommendations.append(
            "Extend adaptive max-green durations or trigger manual priority on congested approaches to clear vehicle queues."
        )
    elif congestion_score < 75.0:
        recommendations.append(
            "Monitor approaching lane queues and review adaptive signal timing thresholds for peak-hour flow."
        )

    if compliance_score < 50.0:
        recommendations.append(
            "High violation rate detected; audit stop-line calibration, review evidence snapshots, and escalate enforcement."
        )
    elif compliance_score < 80.0:
        recommendations.append(
            "Review recent violation logs and verify yellow/all-red clearance intervals on affected approaches."
        )

    if stability_score < 70.0:
        recommendations.append(
            "Reduce signal phase thrashing by increasing min_green duration or reviewing adaptive switch sensitivity."
        )

    if emergency_events > 0:
        recommendations.append(
            "Review emergency preemption events to confirm timely return to normal signal phasing."
        )

    if not recommendations:
        recommendations.append(
            "Intersection operating within nominal SLA targets; maintain current signal timing configuration."
        )

    return recommendations


def compute_intersection_health(
    avg_density: float,
    violation_rate_per_hour: float,
    signal_switches_per_hour: float,
    emergency_events: int = 0,
    worker_healthy: bool = True,
) -> HealthScoreResult:
    """Compute a deterministic Intersection Health Score in ``0..100``.

    Parameters
    ----------
    avg_density:
        Mean vehicle count per lane over the evaluation window.
    violation_rate_per_hour:
        Average traffic violations recorded per hour.
    signal_switches_per_hour:
        Average signal state transitions recorded per hour.
    emergency_events:
        Number of emergency preemption events in the evaluation window.
    worker_healthy:
        Whether the live video/inference worker is healthy.
    """
    density = _non_negative_float(avg_density, "avg_density")
    violation_rate = _non_negative_float(violation_rate_per_hour, "violation_rate_per_hour")
    switches_rate = _non_negative_float(signal_switches_per_hour, "signal_switches_per_hour")
    emergencies = max(0, int(emergency_events))
    healthy = bool(worker_healthy)

    congestion_score = _clamp(100.0 * (1.0 - density / MAX_AVG_DENSITY))
    compliance_score = _clamp(100.0 * (1.0 - violation_rate / MAX_VIOLATION_RATE_PER_HOUR))

    excess_switches = max(0.0, switches_rate - NORMAL_SIGNAL_SWITCHES_PER_HOUR)
    switch_penalty = (excess_switches / MAX_EXCESS_SIGNAL_SWITCHES_PER_HOUR) * 100.0
    emergency_penalty = emergencies * EMERGENCY_EVENT_PENALTY
    stability_score = _clamp(100.0 - switch_penalty - emergency_penalty)

    availability_score = 100.0 if healthy else 0.0

    raw_score = (
        congestion_score * WEIGHT_CONGESTION
        + compliance_score * WEIGHT_COMPLIANCE
        + stability_score * WEIGHT_SIGNAL_STABILITY
        + availability_score * WEIGHT_AVAILABILITY
    )
    score = round(_clamp(raw_score), 2)
    grade = _score_to_grade(score)
    status = _score_to_status(score)

    factors: dict[str, dict[str, Any]] = {
        "congestion": {
            "score": round(congestion_score, 2),
            "weight": WEIGHT_CONGESTION,
            "weighted_score": round(congestion_score * WEIGHT_CONGESTION, 2),
            "avg_density": round(density, 2),
        },
        "compliance": {
            "score": round(compliance_score, 2),
            "weight": WEIGHT_COMPLIANCE,
            "weighted_score": round(compliance_score * WEIGHT_COMPLIANCE, 2),
            "violation_rate_per_hour": round(violation_rate, 2),
        },
        "signal_stability": {
            "score": round(stability_score, 2),
            "weight": WEIGHT_SIGNAL_STABILITY,
            "weighted_score": round(stability_score * WEIGHT_SIGNAL_STABILITY, 2),
            "signal_switches_per_hour": round(switches_rate, 2),
            "emergency_events": emergencies,
        },
        "availability": {
            "score": round(availability_score, 2),
            "weight": WEIGHT_AVAILABILITY,
            "weighted_score": round(availability_score * WEIGHT_AVAILABILITY, 2),
            "worker_healthy": healthy,
        },
    }

    recommendations = _build_recommendations(
        congestion_score=congestion_score,
        compliance_score=compliance_score,
        stability_score=stability_score,
        emergency_events=emergencies,
        worker_healthy=healthy,
    )

    return HealthScoreResult(
        score=score,
        grade=grade,
        status=status,
        factors=factors,
        recommendations=recommendations,
    )


def _normalize_utc(now: datetime | str | None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if isinstance(now, str):
        parsed = datetime.fromisoformat(now)
    elif isinstance(now, datetime):
        parsed = now
    else:
        raise TypeError("now must be None, a datetime, or an ISO-8601 string")
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def evaluate_database_health_score(
    db_path: str | Path,
    hours: float = 24,
    now: datetime | str | None = None,
    *,
    worker_healthy: bool = True,
) -> HealthScoreResult:
    """Evaluate the intersection health score from a ``core/db.py`` SQLite database.

    Queries ``lane_metrics``, ``violations``, and ``signal_events`` within the
    inclusive UTC window ``[now - hours, now]``. Returns nominal zero-activity
    defaults when the database file or expected tables are empty/absent.
    """
    hours_f = float(hours)
    if not math.isfinite(hours_f) or hours_f <= 0.0:
        raise ValueError("hours must be a positive finite number")

    end_dt = _normalize_utc(now)
    since_dt = end_dt - timedelta(hours=hours_f)
    since_iso = since_dt.isoformat(timespec="seconds")
    end_iso = end_dt.isoformat(timespec="seconds")

    path = Path(db_path)
    if not path.exists():
        return compute_intersection_health(
            avg_density=0.0,
            violation_rate_per_hour=0.0,
            signal_switches_per_hour=0.0,
            emergency_events=0,
            worker_healthy=worker_healthy,
        )

    avg_density = 0.0
    violation_count = 0
    signal_switches = 0
    emergency_events = 0

    with closing(sqlite3.connect(str(path), timeout=10)) as conn:
        tables = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }

        if "lane_metrics" in tables:
            row = conn.execute(
                "SELECT AVG(vehicle_count) FROM lane_metrics WHERE ts >= ? AND ts <= ?",
                (since_iso, end_iso),
            ).fetchone()
            if row is not None and row[0] is not None:
                avg_density = float(row[0])

        if "violations" in tables:
            row = conn.execute(
                "SELECT COUNT(*) FROM violations WHERE ts >= ? AND ts <= ?",
                (since_iso, end_iso),
            ).fetchone()
            if row is not None and row[0] is not None:
                violation_count = int(row[0])

        if "signal_events" in tables:
            row = conn.execute(
                "SELECT COUNT(*) FROM signal_events WHERE ts >= ? AND ts <= ?",
                (since_iso, end_iso),
            ).fetchone()
            if row is not None and row[0] is not None:
                signal_switches = int(row[0])

            em_row = conn.execute(
                "SELECT COUNT(*) FROM signal_events "
                "WHERE ts >= ? AND ts <= ? AND LOWER(COALESCE(reason, '')) LIKE '%emergency%'",
                (since_iso, end_iso),
            ).fetchone()
            if em_row is not None and em_row[0] is not None:
                emergency_events = int(em_row[0])

    return compute_intersection_health(
        avg_density=avg_density,
        violation_rate_per_hour=violation_count / hours_f,
        signal_switches_per_hour=signal_switches / hours_f,
        emergency_events=emergency_events,
        worker_healthy=worker_healthy,
    )
