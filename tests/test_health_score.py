from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from core.db import Database
from core.health_score import (
    HealthScoreResult,
    compute_intersection_health,
    evaluate_database_health_score,
)


def test_score_bounds_and_result_structure():
    best = compute_intersection_health(0.0, 0.0, 0.0, emergency_events=0, worker_healthy=True)
    assert isinstance(best, HealthScoreResult)
    assert best.score == 100.0
    assert best.grade == "A"
    assert best.status == "optimal"
    assert set(best.factors.keys()) == {"congestion", "compliance", "signal_stability", "availability"}
    assert sum(f["weight"] for f in best.factors.values()) == pytest.approx(1.0)
    assert len(best.recommendations) >= 1

    # Negative inputs clamp cleanly to upper bound 100.
    clamped_high = compute_intersection_health(-5.0, -2.0, -10.0, emergency_events=-3, worker_healthy=True)
    assert clamped_high.score == 100.0

    # Extreme inputs clamp cleanly to lower bound 0.
    worst = compute_intersection_health(1000.0, 500.0, 2000.0, emergency_events=50, worker_healthy=False)
    assert worst.score == 0.0
    assert worst.grade == "F"
    assert worst.status == "critical"

    # to_dict returns a copy isolated from the original result.
    payload = best.to_dict()
    assert payload["score"] == 100.0
    assert payload["grade"] == "A"
    assert payload["status"] == "optimal"
    payload["factors"]["congestion"]["score"] = -999
    payload["recommendations"].append("mutated")
    assert best.factors["congestion"]["score"] == 100.0
    assert "mutated" not in best.recommendations


def test_nan_inputs_rejected():
    with pytest.raises(ValueError, match="NaN"):
        compute_intersection_health(float("nan"), 0.0, 0.0)
    with pytest.raises(ValueError, match="NaN"):
        compute_intersection_health(0.0, float("nan"), 0.0)
    with pytest.raises(ValueError, match="NaN"):
        compute_intersection_health(0.0, 0.0, float("nan"))


@pytest.mark.parametrize(
    ("avg_density", "violation_rate", "switches", "worker_healthy", "expected_grade", "expected_status"),
    [
        # 100.0 -> A / optimal
        (0.0, 0.0, 0.0, True, "A", "optimal"),
        # 90.0 exactly (congestion 75 -> 30, compliance 100 -> 30, stability 100 -> 20, avail 100 -> 10)
        (7.5, 0.0, 0.0, True, "A", "optimal"),
        # Just below 90 -> B / good
        (7.8, 0.0, 0.0, True, "B", "good"),
        # 80.0 exactly (congestion 50 -> 20, compliance 100 -> 30, stability 100 -> 20, avail 100 -> 10)
        (15.0, 0.0, 0.0, True, "B", "good"),
        # Just below 80 -> C / degraded
        (15.3, 0.0, 0.0, True, "C", "degraded"),
        # 70.0 exactly (congestion 25 -> 10, compliance 100 -> 30, stability 100 -> 20, avail 100 -> 10)
        (22.5, 0.0, 0.0, True, "C", "degraded"),
        # Just below 70 -> D / degraded
        (22.8, 0.0, 0.0, True, "D", "degraded"),
        # 60.0 exactly (congestion 0 -> 0, compliance 100 -> 30, stability 100 -> 20, avail 100 -> 10)
        (30.0, 0.0, 0.0, True, "D", "degraded"),
        # Just below 60 -> F / critical
        (30.0, 1.0, 0.0, True, "F", "critical"),
    ],
)
def test_grade_and_status_boundaries(
    avg_density, violation_rate, switches, worker_healthy, expected_grade, expected_status
):
    result = compute_intersection_health(
        avg_density=avg_density,
        violation_rate_per_hour=violation_rate,
        signal_switches_per_hour=switches,
        worker_healthy=worker_healthy,
    )
    assert result.grade == expected_grade
    assert result.status == expected_status
    assert 0.0 <= result.score <= 100.0


def test_monotonicity_for_congestion_violations_switches_and_emergencies():
    densities = [0.0, 2.0, 5.0, 10.0, 15.0, 25.0, 30.0, 50.0]
    density_scores = [compute_intersection_health(d, 2.0, 40.0).score for d in densities]
    assert all(a >= b for a, b in zip(density_scores, density_scores[1:]))
    assert density_scores[0] > density_scores[-1]

    violations = [0.0, 1.0, 4.0, 8.0, 15.0, 20.0, 40.0]
    violation_scores = [compute_intersection_health(5.0, v, 40.0).score for v in violations]
    assert all(a >= b for a, b in zip(violation_scores, violation_scores[1:]))
    assert violation_scores[0] > violation_scores[-1]

    switches = [0.0, 30.0, 60.0, 90.0, 120.0, 180.0, 300.0]
    switch_scores = [compute_intersection_health(5.0, 2.0, s).score for s in switches]
    assert all(a >= b for a, b in zip(switch_scores, switch_scores[1:]))
    assert switch_scores[0] > switch_scores[-1]

    emergencies = [0, 1, 3, 6, 10, 25]
    emergency_scores = [compute_intersection_health(5.0, 2.0, 60.0, emergency_events=e).score for e in emergencies]
    assert all(a >= b for a, b in zip(emergency_scores, emergency_scores[1:]))
    assert emergency_scores[0] > emergency_scores[-1]


def test_unhealthy_worker_penalty_and_recommendation():
    healthy = compute_intersection_health(6.0, 2.0, 50.0, emergency_events=0, worker_healthy=True)
    unhealthy = compute_intersection_health(6.0, 2.0, 50.0, emergency_events=0, worker_healthy=False)

    assert healthy.score - unhealthy.score == pytest.approx(10.0)
    assert healthy.factors["availability"]["score"] == 100.0
    assert unhealthy.factors["availability"]["score"] == 0.0
    assert unhealthy.factors["availability"]["worker_healthy"] is False
    assert any("worker" in rec.lower() for rec in unhealthy.recommendations)


def test_empty_and_missing_database_defaults(tmp_path):
    # Non-existent DB path should not create a file and should return clean defaults.
    missing_path = tmp_path / "does_not_exist.db"
    missing_result = evaluate_database_health_score(missing_path, hours=24)
    assert not missing_path.exists()
    assert missing_result.score == 100.0
    assert missing_result.grade == "A"
    assert missing_result.status == "optimal"

    # Initialized empty SQLite DB using core/db.py's schema.
    db_path = tmp_path / "empty.db"
    db = Database(db_path)
    db.close()

    empty_result = evaluate_database_health_score(db_path, hours=24)
    assert empty_result.score == 100.0
    assert empty_result.grade == "A"
    assert empty_result.status == "optimal"
    assert empty_result.factors["congestion"]["avg_density"] == 0.0
    assert empty_result.factors["compliance"]["violation_rate_per_hour"] == 0.0
    assert empty_result.factors["signal_stability"]["signal_switches_per_hour"] == 0.0
    assert empty_result.factors["signal_stability"]["emergency_events"] == 0


def test_populated_sqlite_database_evaluation_and_window_filtering(tmp_path):
    db_path = tmp_path / "traffic.db"
    db = Database(db_path)

    now = datetime(2026, 6, 15, 12, 0, 0, tzinfo=timezone.utc)
    in_window_ts = (now - timedelta(minutes=30)).isoformat(timespec="seconds")
    out_of_window_ts = (now - timedelta(hours=5)).isoformat(timespec="seconds")

    # Populate lane_metrics, violations, and signal_events directly via Database + timestamps.
    with db._connect() as conn:
        # In-window lane_metrics: counts 10 and 20 -> avg_density = 15.0
        conn.execute(
            "INSERT INTO lane_metrics (ts, lane_id, vehicle_count, density_level) VALUES (?,?,?,?)",
            (in_window_ts, "north", 10, "MODERATE"),
        )
        conn.execute(
            "INSERT INTO lane_metrics (ts, lane_id, vehicle_count, density_level) VALUES (?,?,?,?)",
            (in_window_ts, "south", 20, "HEAVY"),
        )
        # Out-of-window lane_metrics (should be ignored for hours=2).
        conn.execute(
            "INSERT INTO lane_metrics (ts, lane_id, vehicle_count, density_level) VALUES (?,?,?,?)",
            (out_of_window_ts, "east", 100, "CONGESTED"),
        )

        # In-window violations: 10 violations over 2 hours -> 5.0 / hour
        for i in range(10):
            conn.execute(
                "INSERT INTO violations (ts, camera_id, lane_id, type) VALUES (?,?,?,?)",
                (in_window_ts, "cam-1", "north", "RED_LIGHT" if i % 2 == 0 else "FOOTPATH"),
            )
        # Out-of-window violation (should be ignored).
        conn.execute(
            "INSERT INTO violations (ts, camera_id, lane_id, type) VALUES (?,?,?,?)",
            (out_of_window_ts, "cam-1", "west", "RED_LIGHT"),
        )

        # In-window signal_events: 180 switches over 2 hours -> 90.0 / hour, with 2 emergency events.
        for i in range(180):
            reason = "emergency: ambulance" if i < 2 else "adaptive demand"
            conn.execute(
                "INSERT INTO signal_events (ts, lane_id, previous_state, new_state, reason, duration) "
                "VALUES (?,?,?,?,?,?)",
                (in_window_ts, "north", "RED", "GREEN", reason, 15.0),
            )
        # Out-of-window emergency signal event (should be ignored).
        conn.execute(
            "INSERT INTO signal_events (ts, lane_id, previous_state, new_state, reason, duration) "
            "VALUES (?,?,?,?,?,?)",
            (out_of_window_ts, "south", "RED", "GREEN", "emergency priority", 30.0),
        )
    db.close()

    result = evaluate_database_health_score(db_path, hours=2, now=now)
    expected = compute_intersection_health(
        avg_density=15.0,
        violation_rate_per_hour=5.0,
        signal_switches_per_hour=90.0,
        emergency_events=2,
        worker_healthy=True,
    )

    assert result == expected
    assert result.factors["congestion"]["avg_density"] == 15.0
    assert result.factors["compliance"]["violation_rate_per_hour"] == 5.0
    assert result.factors["signal_stability"]["signal_switches_per_hour"] == 90.0
    assert result.factors["signal_stability"]["emergency_events"] == 2
    assert any("emergency" in rec.lower() for rec in result.recommendations)

    # ISO string `now` produces the exact same deterministic result.
    result_from_iso = evaluate_database_health_score(db_path, hours=2, now=now.isoformat(timespec="seconds"))
    assert result_from_iso == result

    # Unhealthy worker flag propagates through DB evaluation.
    unhealthy_result = evaluate_database_health_score(db_path, hours=2, now=now, worker_healthy=False)
    assert result.score - unhealthy_result.score == pytest.approx(10.0)


def test_evaluate_database_invalid_hours(tmp_path):
    db_path = tmp_path / "traffic.db"
    with pytest.raises(ValueError, match="hours"):
        evaluate_database_health_score(db_path, hours=0)
    with pytest.raises(ValueError, match="hours"):
        evaluate_database_health_score(db_path, hours=-4)
