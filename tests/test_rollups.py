from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone

import pytest

from core.db import Database
from core.rollups import RollupEngine


def _insert_metric(
    db: Database,
    ts: str,
    lane_id: str,
    vehicle_count: int,
    density_level: str,
) -> None:
    with db._connect() as conn:
        conn.execute(
            "INSERT INTO lane_metrics (ts, lane_id, vehicle_count, density_level) "
            "VALUES (?, ?, ?, ?)",
            (ts, lane_id, vehicle_count, density_level),
        )


def _insert_violation(
    db: Database,
    ts: str,
    lane_id: str | None,
    vtype: str = "RED_LIGHT",
) -> None:
    with db._connect() as conn:
        conn.execute(
            "INSERT INTO violations (ts, camera_id, lane_id, type) VALUES (?, ?, ?, ?)",
            (ts, "cam-1", lane_id, vtype),
        )


def test_empty_db_without_source_tables(tmp_path):
    db_path = tmp_path / "brand_new.db"
    engine = RollupEngine(db_path)
    # Calling ensure_schema again is idempotent.
    engine.ensure_schema()

    now = datetime(2026, 6, 15, 12, 30, tzinfo=timezone.utc)
    assert engine.compute_hourly(since_hours=48, now=now) == 0
    assert engine.compute_daily(since_days=30, now=now) == 0
    assert engine.query_hourly(hours=24, now=now) == []
    assert engine.query_daily(days=7, now=now) == []


def test_empty_initialized_database(tmp_path):
    db_path = tmp_path / "traffic.db"
    db = Database(db_path)
    engine = RollupEngine(db_path)

    now = datetime(2026, 6, 15, 12, 0, tzinfo=timezone.utc)
    assert engine.compute_hourly(since_hours=24, now=now) == 0
    assert engine.compute_daily(since_days=7, now=now) == 0
    assert engine.query_hourly(lane="north", hours=24, now=now) == []
    assert engine.query_daily(lane="north", days=7, now=now) == []
    db.close()


def test_multi_lane_multi_hour_aggregation_accuracy(tmp_path):
    db_path = tmp_path / "traffic.db"
    db = Database(db_path)
    engine = RollupEngine(db_path)

    # Hour 10:00 — north has 3 samples (2 CLEAR, 10 MODERATE, 30 CONGESTED) + 2 violations
    _insert_metric(db, "2026-06-15T10:05:00+00:00", "north", 2, "CLEAR")
    _insert_metric(db, "2026-06-15T10:25:00+00:00", "north", 10, "MODERATE")
    _insert_metric(db, "2026-06-15T10:50:00+00:00", "north", 30, "CONGESTED")
    _insert_violation(db, "2026-06-15T10:15:00+00:00", "north", "RED_LIGHT")
    _insert_violation(db, "2026-06-15T10:40:00+00:00", "north", "FOOTPATH")

    # Hour 10:00 — south has 2 samples (4 LIGHT, 28 CONGESTED) + 0 violations
    _insert_metric(db, "2026-06-15T10:10:00+00:00", "south", 4, "LIGHT")
    _insert_metric(db, "2026-06-15T10:35:00+00:00", "south", 28, "CONGESTED")

    # Hour 11:00 — north has 2 samples (18 HEAVY, 26 CONGESTED) + 1 violation
    _insert_metric(db, "2026-06-15T11:00:00+00:00", "north", 18, "HEAVY")
    _insert_metric(db, "2026-06-15T11:30:00+00:00", "north", 26, "CONGESTED")
    _insert_violation(db, "2026-06-15T11:20:00+00:00", "north", "RED_LIGHT")

    # Hour 11:00 — east has a violation only (no lane_metrics)
    _insert_violation(db, "2026-06-15T11:45:00+00:00", "east", "RED_LIGHT")

    # Null-lane violation should be ignored rather than creating a bogus lane.
    _insert_violation(db, "2026-06-15T11:50:00+00:00", None, "RED_LIGHT")

    now = datetime(2026, 6, 15, 12, 0, tzinfo=timezone.utc)
    written = engine.compute_hourly(since_hours=24, now=now)
    assert written == 4

    rows = engine.query_hourly(hours=24, now=now)
    assert len(rows) == 4

    # Verify JSON-readiness of every returned dict.
    serialized = json.dumps(rows)
    assert isinstance(serialized, str)

    by_key = {(r["bucket_start"], r["lane"]): r for r in rows}

    n10 = by_key[("2026-06-15T10:00:00+00:00", "north")]
    assert n10["sample_count"] == 3
    assert n10["avg_vehicles"] == pytest.approx(14.0)
    assert n10["max_vehicles"] == 30
    assert n10["min_vehicles"] == 2
    # (0.0 + 0.5 + 1.0) / 3 = 0.5
    assert n10["avg_density"] == pytest.approx(0.5)
    assert n10["congested_samples"] == 1
    assert n10["violations_count"] == 2
    assert n10["updated_at"] == "2026-06-15T12:00:00+00:00"

    s10 = by_key[("2026-06-15T10:00:00+00:00", "south")]
    assert s10["sample_count"] == 2
    assert s10["avg_vehicles"] == pytest.approx(16.0)
    assert s10["max_vehicles"] == 28
    assert s10["min_vehicles"] == 4
    # (0.25 + 1.0) / 2 = 0.625
    assert s10["avg_density"] == pytest.approx(0.625)
    assert s10["congested_samples"] == 1
    assert s10["violations_count"] == 0

    n11 = by_key[("2026-06-15T11:00:00+00:00", "north")]
    assert n11["sample_count"] == 2
    assert n11["avg_vehicles"] == pytest.approx(22.0)
    assert n11["max_vehicles"] == 26
    assert n11["min_vehicles"] == 18
    # (0.75 + 1.0) / 2 = 0.875
    assert n11["avg_density"] == pytest.approx(0.875)
    assert n11["congested_samples"] == 1
    assert n11["violations_count"] == 1

    e11 = by_key[("2026-06-15T11:00:00+00:00", "east")]
    assert e11["sample_count"] == 0
    assert e11["avg_vehicles"] == 0.0
    assert e11["max_vehicles"] == 0
    assert e11["min_vehicles"] == 0
    assert e11["avg_density"] == 0.0
    assert e11["congested_samples"] == 0
    assert e11["violations_count"] == 1

    db.close()


def test_daily_rollup_aggregation_across_days(tmp_path):
    db_path = tmp_path / "traffic.db"
    db = Database(db_path)
    engine = RollupEngine(db_path)

    # Day 1: 2026-06-13
    _insert_metric(db, "2026-06-13T08:00:00+00:00", "north", 5, "LIGHT")
    _insert_metric(db, "2026-06-13T18:30:00+00:00", "north", 35, "CONGESTED")
    _insert_violation(db, "2026-06-13T18:45:00+00:00", "north")

    # Day 2: 2026-06-14 (includes non-UTC offset that maps to 2026-06-14 UTC)
    _insert_metric(db, "2026-06-14T02:00:00+02:00", "north", 12, "MODERATE")
    _insert_metric(db, "2026-06-14T23:59:00Z", "south", 2, "CLEAR")

    now = datetime(2026, 6, 15, 9, 0, tzinfo=timezone.utc)
    written = engine.compute_daily(since_days=7, now=now)
    assert written == 3

    rows = engine.query_daily(days=7, now=now)
    assert len(rows) == 3
    by_key = {(r["bucket_start"], r["lane"]): r for r in rows}

    d13_north = by_key[("2026-06-13T00:00:00+00:00", "north")]
    assert d13_north["sample_count"] == 2
    assert d13_north["avg_vehicles"] == pytest.approx(20.0)
    assert d13_north["max_vehicles"] == 35
    assert d13_north["min_vehicles"] == 5
    assert d13_north["avg_density"] == pytest.approx(0.625)
    assert d13_north["congested_samples"] == 1
    assert d13_north["violations_count"] == 1

    d14_north = by_key[("2026-06-14T00:00:00+00:00", "north")]
    assert d14_north["sample_count"] == 1
    assert d14_north["avg_vehicles"] == pytest.approx(12.0)
    assert d14_north["violations_count"] == 0

    d14_south = by_key[("2026-06-14T00:00:00+00:00", "south")]
    assert d14_south["sample_count"] == 1
    assert d14_south["avg_vehicles"] == pytest.approx(2.0)

    db.close()


def test_idempotent_recomputation_without_duplicates(tmp_path):
    db_path = tmp_path / "traffic.db"
    db = Database(db_path)
    engine = RollupEngine(db_path)

    _insert_metric(db, "2026-06-15T10:10:00+00:00", "north", 6, "LIGHT")
    _insert_violation(db, "2026-06-15T10:12:00+00:00", "north")

    t1 = datetime(2026, 6, 15, 10, 30, tzinfo=timezone.utc)
    assert engine.compute_hourly(since_hours=24, now=t1) == 1
    assert engine.compute_hourly(since_hours=24, now=t1) == 1
    assert engine.compute_daily(since_days=7, now=t1) == 1
    assert engine.compute_daily(since_days=7, now=t1) == 1

    # Add a new sample and violation in the same hour and recompute at a later time.
    _insert_metric(db, "2026-06-15T10:45:00+00:00", "north", 30, "CONGESTED")
    _insert_violation(db, "2026-06-15T10:46:00+00:00", "north")

    t2 = datetime(2026, 6, 15, 11, 0, tzinfo=timezone.utc)
    assert engine.compute_hourly(since_hours=24, now=t2) == 1
    assert engine.compute_daily(since_days=7, now=t2) == 1

    with sqlite3.connect(db_path) as conn:
        hourly_total = conn.execute("SELECT COUNT(*) FROM hourly_lane_rollups").fetchone()[0]
        daily_total = conn.execute("SELECT COUNT(*) FROM daily_lane_rollups").fetchone()[0]
    assert hourly_total == 1
    assert daily_total == 1

    hourly = engine.query_hourly(lane="north", hours=24, now=t2)
    assert len(hourly) == 1
    assert hourly[0]["sample_count"] == 2
    assert hourly[0]["avg_vehicles"] == pytest.approx(18.0)
    assert hourly[0]["max_vehicles"] == 30
    assert hourly[0]["min_vehicles"] == 6
    assert hourly[0]["congested_samples"] == 1
    assert hourly[0]["violations_count"] == 2
    assert hourly[0]["updated_at"] == "2026-06-15T11:00:00+00:00"

    daily = engine.query_daily(lane="north", days=7, now=t2)
    assert len(daily) == 1
    assert daily[0]["sample_count"] == 2
    assert daily[0]["violations_count"] == 2

    db.close()


def test_lane_and_window_filtering(tmp_path):
    db_path = tmp_path / "traffic.db"
    db = Database(db_path)
    engine = RollupEngine(db_path)

    # Hourly buckets spanning 40 hours.
    _insert_metric(db, "2026-06-13T10:15:00+00:00", "north", 3, "CLEAR")
    _insert_metric(db, "2026-06-15T06:15:00+00:00", "north", 7, "LIGHT")
    _insert_metric(db, "2026-06-15T10:15:00+00:00", "north", 15, "MODERATE")
    _insert_metric(db, "2026-06-15T10:20:00+00:00", "south", 9, "MODERATE")

    # Daily data spanning 15 days.
    _insert_metric(db, "2026-06-01T12:00:00+00:00", "north", 4, "LIGHT")

    now = datetime(2026, 6, 15, 12, 0, tzinfo=timezone.utc)
    engine.compute_hourly(since_hours=72, now=now)
    engine.compute_daily(since_days=30, now=now)

    # Filter by lane + 12h window: only 06:00 and 10:00 for north.
    north_12h = engine.query_hourly(lane="north", hours=12, now=now)
    assert [r["bucket_start"] for r in north_12h] == [
        "2026-06-15T06:00:00+00:00",
        "2026-06-15T10:00:00+00:00",
    ]
    assert all(r["lane"] == "north" for r in north_12h)

    # Filter by 3h window across all lanes: only 10:00 (north and south).
    all_3h = engine.query_hourly(hours=3, now=now)
    assert [(r["bucket_start"], r["lane"]) for r in all_3h] == [
        ("2026-06-15T10:00:00+00:00", "north"),
        ("2026-06-15T10:00:00+00:00", "south"),
    ]

    # Daily filter: 7 days excludes 2026-06-01, includes 2026-06-13 and 2026-06-15.
    daily_7d_north = engine.query_daily(lane="north", days=7, now=now)
    assert [r["bucket_start"] for r in daily_7d_north] == [
        "2026-06-13T00:00:00+00:00",
        "2026-06-15T00:00:00+00:00",
    ]

    # Daily filter with ISO string for `now` and 20-day window includes 2026-06-01.
    daily_20d_north = engine.query_daily(
        lane="north",
        days=20,
        now="2026-06-15T12:00:00+00:00",
    )
    assert [r["bucket_start"] for r in daily_20d_north] == [
        "2026-06-01T00:00:00+00:00",
        "2026-06-13T00:00:00+00:00",
        "2026-06-15T00:00:00+00:00",
    ]

    # Unknown lane returns empty list.
    assert engine.query_hourly(lane="west", hours=48, now=now) == []
    assert engine.query_daily(lane="west", days=30, now=now) == []

    # Negative windows raise ValueError.
    with pytest.raises(ValueError):
        engine.compute_hourly(since_hours=-1, now=now)
    with pytest.raises(ValueError):
        engine.compute_daily(since_days=-1, now=now)
    with pytest.raises(ValueError):
        engine.query_hourly(hours=-1, now=now)
    with pytest.raises(ValueError):
        engine.query_daily(days=-1, now=now)

    db.close()
