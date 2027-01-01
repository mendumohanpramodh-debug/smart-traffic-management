from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from core.analytics import TrafficAnalytics
from core.db import Database


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def _insert_metric(conn: sqlite3.Connection, ts: datetime, lane_id: str, count: int, level: str) -> None:
    conn.execute(
        "INSERT INTO lane_metrics (ts, lane_id, vehicle_count, density_level) VALUES (?,?,?,?)",
        (_iso(ts), lane_id, count, level),
    )


def _insert_violation(
    conn: sqlite3.Connection,
    ts: datetime,
    lane_id: str | None,
    violation_type: str,
    vehicle_class: str = "car",
) -> None:
    conn.execute(
        "INSERT INTO violations (ts, camera_id, lane_id, type, vehicle_class, confidence, bbox, details, snapshot) "
        "VALUES (?,?,?,?,?,?,?,?,?)",
        (_iso(ts), "cam-1", lane_id, violation_type, vehicle_class, 0.9, None, "{}", None),
    )


def _insert_signal(
    conn: sqlite3.Connection,
    ts: datetime,
    lane_id: str,
    new_state: str = "GREEN",
    previous_state: str = "RED",
    duration: float = 12.0,
) -> None:
    conn.execute(
        "INSERT INTO signal_events (ts, lane_id, previous_state, new_state, reason, duration) "
        "VALUES (?,?,?,?,?,?)",
        (_iso(ts), lane_id, previous_state, new_state, "adaptive", duration),
    )


def _assert_strict_json(payload: object) -> None:
    encoded = json.dumps(payload, allow_nan=False)
    decoded = json.loads(encoded)
    assert decoded == payload


def test_empty_database_edge_cases(tmp_path: Path) -> None:
    db_path = tmp_path / "empty.db"
    db = Database(db_path)
    db.close()

    now = datetime(2026, 6, 15, 12, 0, 0, tzinfo=timezone.utc)
    analytics = TrafficAnalytics(db_path)

    assert analytics.peak_hours(days=7, top_n=5, now=now) == []
    assert analytics.lane_comparison(hours=24, now=now) == []
    assert analytics.violation_hotspots(days=7, now=now) == {
        "window_days": 7,
        "total_violations": 0,
        "by_lane_and_type": [],
        "by_hour": [],
    }

    pop = analytics.period_over_period(hours=24, now=now)
    assert pop["window_hours"] == 24
    for key in ("avg_vehicles", "peak_vehicles", "congestion_pct", "violations", "signal_switches"):
        assert pop["metrics"][key]["current"] == 0
        assert pop["metrics"][key]["previous"] == 0
        assert pop["metrics"][key]["delta"] == 0
        assert pop["metrics"][key]["delta_pct"] == 0.0

    report = analytics.executive_report(hours=24, days=7, now=now)
    assert report["generated_at"] == "2026-06-15T12:00:00+00:00"
    assert report["peak_hours"] == []
    assert report["lane_comparison"] == []
    assert report["violation_hotspots"]["total_violations"] == 0
    _assert_strict_json(report)


def test_missing_or_uninitialized_db_handled_gracefully(tmp_path: Path) -> None:
    now = datetime(2026, 6, 15, 12, 0, 0, tzinfo=timezone.utc)

    # Non-existent file should not be created and should return empty analytics.
    missing_path = tmp_path / "does_not_exist.db"
    analytics_missing = TrafficAnalytics(missing_path)
    report_missing = analytics_missing.executive_report(hours=24, days=7, now=now)
    assert not missing_path.exists()
    assert report_missing["peak_hours"] == []
    assert report_missing["lane_comparison"] == []
    assert report_missing["violation_hotspots"]["total_violations"] == 0
    _assert_strict_json(report_missing)

    # Existing SQLite file with no tables created yet.
    blank_path = tmp_path / "blank.db"
    sqlite3.connect(blank_path).close()
    analytics_blank = TrafficAnalytics(blank_path)
    report_blank = analytics_blank.executive_report(hours=24, days=7, now=now)
    assert report_blank["peak_hours"] == []
    assert report_blank["lane_comparison"] == []
    _assert_strict_json(report_blank)


def test_peak_hours_multi_day_ranking_and_windowing(tmp_path: Path) -> None:
    db_path = tmp_path / "traffic.db"
    db = Database(db_path)
    now = datetime(2026, 6, 15, 20, 0, 0, tzinfo=timezone.utc)

    with db._connect() as conn:
        # Hour 08 across 3 days: counts 20, 30, 28 -> avg 26.0, peak 30, 2/3 congested (66.67%)
        _insert_metric(conn, datetime(2026, 6, 13, 8, 10, tzinfo=timezone.utc), "north", 20, "HEAVY")
        _insert_metric(conn, datetime(2026, 6, 14, 8, 20, tzinfo=timezone.utc), "north", 30, "CONGESTED")
        _insert_metric(conn, datetime(2026, 6, 15, 8, 30, tzinfo=timezone.utc), "south", 28, "MODERATE")

        # Hour 17 across 2 days: counts 30, 22 -> avg 26.0, peak 30, 2/2 congested (100.0%)
        # Ties on avg_vehicles with hour 08, should rank ABOVE hour 08 due to higher congestion_rate!
        _insert_metric(conn, datetime(2026, 6, 14, 17, 5, tzinfo=timezone.utc), "north", 30, "CONGESTED")
        _insert_metric(conn, datetime(2026, 6, 15, 17, 15, tzinfo=timezone.utc), "east", 22, "HEAVY")

        # Hour 12: counts 10, 14 -> avg 12.0, peak 14, 0% congested
        _insert_metric(conn, datetime(2026, 6, 15, 12, 0, tzinfo=timezone.utc), "north", 10, "MODERATE")
        _insert_metric(conn, datetime(2026, 6, 15, 12, 30, tzinfo=timezone.utc), "south", 14, "MODERATE")

        # Hour 03: count 2 -> avg 2.0, 0% congested
        _insert_metric(conn, datetime(2026, 6, 15, 3, 0, tzinfo=timezone.utc), "west", 2, "CLEAR")

        # Outside 7-day window (10 days old) and future row (after now) must be excluded.
        _insert_metric(conn, now - timedelta(days=10), "north", 99, "CONGESTED")
        _insert_metric(conn, now + timedelta(hours=1), "north", 88, "CONGESTED")

    db.close()

    analytics = TrafficAnalytics(db_path)
    top3 = analytics.peak_hours(days=7, top_n=3, now=now)
    assert [row["hour"] for row in top3] == ["17", "08", "12"]

    assert top3[0] == {
        "hour": "17",
        "avg_vehicles": 26.0,
        "peak_vehicles": 30,
        "sample_count": 2,
        "congested_samples": 2,
        "congestion_rate": 100.0,
    }
    assert top3[1] == {
        "hour": "08",
        "avg_vehicles": 26.0,
        "peak_vehicles": 30,
        "sample_count": 3,
        "congested_samples": 2,
        "congestion_rate": 66.67,
    }
    assert top3[2]["avg_vehicles"] == 12.0
    assert top3[2]["congestion_rate"] == 0.0

    # top_n=0 returns empty list
    assert analytics.peak_hours(days=7, top_n=0, now=now) == []


def test_lane_comparison_multi_lane_accuracy(tmp_path: Path) -> None:
    db_path = tmp_path / "traffic.db"
    db = Database(db_path)
    now = datetime(2026, 6, 15, 18, 0, 0, tzinfo=timezone.utc)

    with db._connect() as conn:
        # North: 3 samples (10, 20, 30 -> avg 20.0, peak 30, 2/3 congested = 66.67%), 2 violations, 3 signal switches
        _insert_metric(conn, now - timedelta(hours=3), "north", 10, "MODERATE")
        _insert_metric(conn, now - timedelta(hours=2), "north", 20, "HEAVY")
        _insert_metric(conn, now - timedelta(hours=1), "north", 30, "CONGESTED")
        _insert_violation(conn, now - timedelta(hours=2), "north", "RED_LIGHT")
        _insert_violation(conn, now - timedelta(hours=1), "north", "FOOTPATH")
        _insert_signal(conn, now - timedelta(hours=3), "north", "GREEN")
        _insert_signal(conn, now - timedelta(hours=2), "north", "YELLOW")
        _insert_signal(conn, now - timedelta(hours=1), "north", "RED")

        # South: 2 samples (4, 6 -> avg 5.0, peak 6, 0% congested), 0 violations, 1 signal switch
        _insert_metric(conn, now - timedelta(hours=4), "south", 4, "LIGHT")
        _insert_metric(conn, now - timedelta(hours=1), "south", 6, "LIGHT")
        _insert_signal(conn, now - timedelta(hours=2), "south", "GREEN")

        # East: no lane_metrics, only 1 violation and 2 signal switches -> must still appear!
        _insert_violation(conn, now - timedelta(hours=5), "east", "RED_LIGHT")
        _insert_signal(conn, now - timedelta(hours=5), "east", "GREEN")
        _insert_signal(conn, now - timedelta(hours=4), "east", "RED")

        # Stale data outside 24h window must be ignored.
        _insert_metric(conn, now - timedelta(hours=30), "west", 50, "CONGESTED")
        _insert_violation(conn, now - timedelta(hours=30), "north", "RED_LIGHT")
        _insert_signal(conn, now - timedelta(hours=30), "north", "GREEN")

    db.close()

    analytics = TrafficAnalytics(db_path)
    lanes = analytics.lane_comparison(hours=24, now=now)
    assert [lane["lane_id"] for lane in lanes] == ["north", "south", "east"]

    assert lanes[0] == {
        "lane_id": "north",
        "avg_vehicles": 20.0,
        "peak_vehicles": 30,
        "sample_count": 3,
        "congestion_pct": 66.67,
        "violation_count": 2,
        "signal_switches": 3,
    }
    assert lanes[1] == {
        "lane_id": "south",
        "avg_vehicles": 5.0,
        "peak_vehicles": 6,
        "sample_count": 2,
        "congestion_pct": 0.0,
        "violation_count": 0,
        "signal_switches": 1,
    }
    assert lanes[2] == {
        "lane_id": "east",
        "avg_vehicles": 0.0,
        "peak_vehicles": 0,
        "sample_count": 0,
        "congestion_pct": 0.0,
        "violation_count": 1,
        "signal_switches": 2,
    }


def test_violation_hotspots_grouping_and_null_lane(tmp_path: Path) -> None:
    db_path = tmp_path / "traffic.db"
    db = Database(db_path)
    now = datetime(2026, 6, 15, 20, 0, 0, tzinfo=timezone.utc)

    with db._connect() as conn:
        # 3 RED_LIGHT in north (two at 08h, one at 17h)
        _insert_violation(conn, datetime(2026, 6, 13, 8, 10, tzinfo=timezone.utc), "north", "RED_LIGHT")
        _insert_violation(conn, datetime(2026, 6, 14, 8, 25, tzinfo=timezone.utc), "north", "RED_LIGHT")
        _insert_violation(conn, datetime(2026, 6, 15, 17, 5, tzinfo=timezone.utc), "north", "RED_LIGHT")
        # 1 FOOTPATH in south at 08h
        _insert_violation(conn, datetime(2026, 6, 15, 8, 45, tzinfo=timezone.utc), "south", "FOOTPATH")
        # 1 violation with NULL lane_id at 17h
        _insert_violation(conn, datetime(2026, 6, 15, 17, 30, tzinfo=timezone.utc), None, "FOOTPATH")
        # Outside 7-day window
        _insert_violation(conn, now - timedelta(days=9), "west", "RED_LIGHT")

    db.close()

    analytics = TrafficAnalytics(db_path)
    hotspots = analytics.violation_hotspots(days=7, now=now)

    assert hotspots["window_days"] == 7
    assert hotspots["total_violations"] == 5
    assert hotspots["by_lane_and_type"] == [
        {"lane_id": "north", "violation_type": "RED_LIGHT", "count": 3, "share_pct": 60.0},
        {"lane_id": "south", "violation_type": "FOOTPATH", "count": 1, "share_pct": 20.0},
        {"lane_id": "unknown", "violation_type": "FOOTPATH", "count": 1, "share_pct": 20.0},
    ]
    assert hotspots["by_hour"] == [
        {"hour": "08", "count": 3, "share_pct": 60.0},
        {"hour": "17", "count": 2, "share_pct": 40.0},
    ]


def test_period_over_period_delta_math_and_boundary(tmp_path: Path) -> None:
    db_path = tmp_path / "traffic.db"
    db = Database(db_path)
    now = datetime(2026, 6, 15, 12, 0, 0, tzinfo=timezone.utc)
    boundary = now - timedelta(hours=24)

    with db._connect() as conn:
        # Previous window: [now-48h, now-24h)
        # 2 metrics: counts 10, 10 -> avg 10.0, peak 10, 0% congested
        # 4 violations, 2 signal switches
        _insert_metric(conn, now - timedelta(hours=40), "north", 10, "MODERATE")
        _insert_metric(conn, now - timedelta(hours=30), "south", 10, "MODERATE")
        for offset in (42, 38, 34, 26):
            _insert_violation(conn, now - timedelta(hours=offset), "north", "RED_LIGHT")
        _insert_signal(conn, now - timedelta(hours=36), "north", "GREEN")
        _insert_signal(conn, now - timedelta(hours=28), "south", "GREEN")

        # Current window: [now-24h, now]
        # Place one metric right on `boundary` to ensure it is counted ONLY in current window.
        # 2 metrics: counts 10, 20 -> avg 15.0 (+50%), peak 20 (+100%), 50% congested (zero baseline -> None)
        # 2 violations (-50%), 0 signal switches (-100%)
        _insert_metric(conn, boundary, "north", 10, "MODERATE")
        _insert_metric(conn, now - timedelta(hours=2), "north", 20, "HEAVY")
        _insert_violation(conn, now - timedelta(hours=10), "north", "RED_LIGHT")
        _insert_violation(conn, now - timedelta(hours=1), "south", "FOOTPATH")

    db.close()

    analytics = TrafficAnalytics(db_path)
    pop = analytics.period_over_period(hours=24, now=now)

    assert pop["window_hours"] == 24
    assert pop["current_window"] == {
        "start": "2026-06-14T12:00:00+00:00",
        "end": "2026-06-15T12:00:00+00:00",
    }
    assert pop["previous_window"] == {
        "start": "2026-06-13T12:00:00+00:00",
        "end": "2026-06-14T12:00:00+00:00",
    }

    metrics = pop["metrics"]
    assert metrics["avg_vehicles"] == {
        "current": 15.0,
        "previous": 10.0,
        "delta": 5.0,
        "delta_pct": 50.0,
    }
    assert metrics["peak_vehicles"] == {
        "current": 20,
        "previous": 10,
        "delta": 10,
        "delta_pct": 100.0,
    }
    # Zero baseline with positive current -> delta_pct is None (safe zero-division, valid strict JSON).
    assert metrics["congestion_pct"] == {
        "current": 50.0,
        "previous": 0.0,
        "delta": 50.0,
        "delta_pct": None,
    }
    assert metrics["violations"] == {
        "current": 2,
        "previous": 4,
        "delta": -2,
        "delta_pct": -50.0,
    }
    assert metrics["signal_switches"] == {
        "current": 0,
        "previous": 2,
        "delta": -2,
        "delta_pct": -100.0,
    }
    _assert_strict_json(pop)


def test_period_over_period_all_zero_baseline(tmp_path: Path) -> None:
    db_path = tmp_path / "traffic.db"
    db = Database(db_path)
    now = datetime(2026, 6, 15, 12, 0, 0, tzinfo=timezone.utc)

    with db._connect() as conn:
        # Data ONLY in current window; previous window is completely empty (all 0 baselines).
        _insert_metric(conn, now - timedelta(hours=1), "north", 25, "CONGESTED")
        _insert_violation(conn, now - timedelta(hours=1), "north", "RED_LIGHT")
        # No signal switches in either window -> 0 vs 0 -> delta_pct == 0.0

    db.close()

    analytics = TrafficAnalytics(db_path)
    metrics = analytics.period_over_period(hours=24, now=now)["metrics"]

    assert metrics["avg_vehicles"]["delta_pct"] is None
    assert metrics["peak_vehicles"]["delta_pct"] is None
    assert metrics["congestion_pct"]["delta_pct"] is None
    assert metrics["violations"]["delta_pct"] is None
    assert metrics["signal_switches"] == {
        "current": 0,
        "previous": 0,
        "delta": 0,
        "delta_pct": 0.0,
    }


def test_executive_report_combines_sections_and_strict_json(tmp_path: Path) -> None:
    db_path = tmp_path / "traffic.db"
    db = Database(db_path)
    now = datetime(2026, 6, 15, 15, 0, 0, tzinfo=timezone.utc)

    with db._connect() as conn:
        _insert_metric(conn, now - timedelta(hours=2), "north", 28, "CONGESTED")
        _insert_metric(conn, now - timedelta(hours=3), "south", 8, "LIGHT")
        _insert_violation(conn, now - timedelta(hours=2), "north", "RED_LIGHT")
        _insert_signal(conn, now - timedelta(hours=2), "north", "GREEN")

    db.close()

    analytics = TrafficAnalytics(db_path)
    # Also verify ISO string with trailing Z works for `now`.
    report = analytics.executive_report(hours=24, days=7, now="2026-06-15T15:00:00Z")

    assert report["generated_at"] == "2026-06-15T15:00:00+00:00"
    assert report["window_hours"] == 24
    assert report["window_days"] == 7
    assert len(report["peak_hours"]) == 2
    assert len(report["lane_comparison"]) == 2
    assert report["violation_hotspots"]["total_violations"] == 1
    assert report["period_over_period"]["metrics"]["violations"]["current"] == 1
    _assert_strict_json(report)


def test_validation_and_now_normalization(tmp_path: Path) -> None:
    db_path = tmp_path / "traffic.db"
    analytics = TrafficAnalytics(db_path)

    with pytest.raises(ValueError):
        analytics.peak_hours(days=0)
    with pytest.raises(ValueError):
        analytics.peak_hours(days=-3)
    with pytest.raises(ValueError):
        analytics.peak_hours(top_n=-1)
    with pytest.raises(ValueError):
        analytics.lane_comparison(hours=0)
    with pytest.raises(ValueError):
        analytics.violation_hotspots(days=-1)
    with pytest.raises(ValueError):
        analytics.period_over_period(hours=0)
    with pytest.raises(ValueError):
        analytics.executive_report(hours=0, days=7)
    with pytest.raises(ValueError):
        analytics.executive_report(hours=24, days=0)
    with pytest.raises(TypeError):
        analytics.peak_hours(now=12345)  # type: ignore[arg-type]

    # Naive datetime and non-UTC offset datetime should normalize to UTC cleanly.
    naive_report = analytics.executive_report(now=datetime(2026, 6, 15, 12, 0, 0))
    assert naive_report["generated_at"] == "2026-06-15T12:00:00+00:00"

    plus_two = timezone(timedelta(hours=2))
    offset_report = analytics.executive_report(now=datetime(2026, 6, 15, 14, 0, 0, tzinfo=plus_two))
    assert offset_report["generated_at"] == "2026-06-15T12:00:00+00:00"
