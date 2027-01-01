from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from flask import Flask

from core.db import Database
from core.security import hash_password
from dashboard.analytics_routes import analytics_bp, register_analytics_routes

API_KEY = "analytics-test-api-key"
ENDPOINTS = (
    "/api/v1/analytics/hourly",
    "/api/v1/analytics/peak-hours",
    "/api/v1/analytics/health-score",
)


@pytest.fixture
def analytics_db(tmp_path):
    db = Database(tmp_path / "analytics.db")
    db.create_user("analyst", hash_password("AnalystPass!123"), "viewer")
    yield db
    db.close()


@pytest.fixture
def analytics_app(analytics_db):
    app = Flask(__name__)
    app.config.update(
        TESTING=True,
        SECRET_KEY="analytics-test-secret",
        API_KEY=API_KEY,
        JSON_SORT_KEYS=False,
    )
    register_analytics_routes(app, db=analytics_db)
    # Verify idempotent re-registration does not raise.
    register_analytics_routes(app, db=analytics_db)
    assert analytics_bp.name in app.blueprints
    return app


@pytest.fixture
def anon_client(analytics_app):
    return analytics_app.test_client()


@pytest.fixture
def session_client(analytics_app, analytics_db):
    client = analytics_app.test_client()
    sid = analytics_db.create_session("analyst")
    with client.session_transaction() as sess:
        sess["sid"] = sid
    return client


def _api_headers() -> dict[str, str]:
    return {"X-API-Key": API_KEY}


def _seed_lane_metric(db: Database, ts: datetime, lane_id: str, vehicle_count: int, density_level: str = "low") -> None:
    with db._connect() as conn:
        conn.execute(
            "INSERT INTO lane_metrics (ts, lane_id, vehicle_count, density_level) VALUES (?,?,?,?)",
            (ts.astimezone(timezone.utc).isoformat(timespec="seconds"), lane_id, vehicle_count, density_level),
        )


def _seed_violation(db: Database, ts: datetime, violation_type: str = "red_light", lane_id: str | None = "north") -> None:
    with db._connect() as conn:
        conn.execute(
            "INSERT INTO violations (ts, camera_id, lane_id, type, vehicle_class, confidence, bbox, details, snapshot) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (
                ts.astimezone(timezone.utc).isoformat(timespec="seconds"),
                "cam-1",
                lane_id,
                violation_type,
                "car",
                0.92,
                None,
                "{}",
                None,
            ),
        )


def _seed_signal_event(db: Database, ts: datetime, lane_id: str = "north", reason: str = "adaptive cycle") -> None:
    with db._connect() as conn:
        conn.execute(
            "INSERT INTO signal_events (ts, lane_id, previous_state, new_state, reason, duration) "
            "VALUES (?,?,?,?,?,?)",
            (ts.astimezone(timezone.utc).isoformat(timespec="seconds"), lane_id, "RED", "GREEN", reason, 30.0),
        )


# ---------------------------------------------------------------------------
# Authentication & Cache-Control tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("path", ENDPOINTS)
def test_unauthenticated_returns_401_and_no_store(anon_client, path):
    resp = anon_client.get(path)
    assert resp.status_code == 401
    assert resp.json["error"] == "authentication required"
    assert resp.headers.get("Cache-Control") == "no-store"

    bad_key = anon_client.get(path, headers={"X-API-Key": "wrong-key"})
    assert bad_key.status_code == 401
    assert bad_key.headers.get("Cache-Control") == "no-store"


@pytest.mark.parametrize("path", ENDPOINTS)
def test_api_key_auth_returns_200_and_no_store(anon_client, path):
    resp = anon_client.get(path, headers=_api_headers())
    assert resp.status_code == 200
    assert resp.headers.get("Cache-Control") == "no-store"


@pytest.mark.parametrize("path", ENDPOINTS)
def test_session_cookie_auth_returns_200_and_no_store(session_client, path):
    resp = session_client.get(path)
    assert resp.status_code == 200
    assert resp.headers.get("Cache-Control") == "no-store"


def test_revoked_session_is_rejected(analytics_app, analytics_db):
    client = analytics_app.test_client()
    sid = analytics_db.create_session("analyst")
    with client.session_transaction() as sess:
        sess["sid"] = sid
    assert client.get("/api/v1/analytics/hourly").status_code == 200

    analytics_db.revoke_session(sid)
    resp = client.get("/api/v1/analytics/hourly")
    assert resp.status_code == 401
    assert resp.headers.get("Cache-Control") == "no-store"


# ---------------------------------------------------------------------------
# Empty DB defaults
# ---------------------------------------------------------------------------


def test_empty_db_defaults(anon_client):
    hourly = anon_client.get("/api/v1/analytics/hourly", headers=_api_headers())
    assert hourly.status_code == 200
    assert hourly.json["window_hours"] == 24
    assert hourly.json["lane"] is None
    assert hourly.json["hours"] == []
    assert hourly.json["totals"] == {"samples": 0, "violations": 0}

    peaks = anon_client.get("/api/v1/analytics/peak-hours", headers=_api_headers())
    assert peaks.status_code == 200
    assert peaks.json["window_days"] == 7
    assert peaks.json["top"] == 5
    assert peaks.json["peak_hours"] == []

    health = anon_client.get("/api/v1/analytics/health-score", headers=_api_headers())
    assert health.status_code == 200
    assert health.json["window_hours"] == 24
    assert health.json["score"] == 100.0
    assert health.json["grade"] == "A"
    assert health.json["status"] == "optimal"
    assert health.json["has_data"] is False
    assert health.json["factors"]["congestion"]["samples"] == 0
    assert health.json["factors"]["violations"]["total"] == 0
    assert health.json["factors"]["signal_stability"]["signal_changes"] == 0


# ---------------------------------------------------------------------------
# Hourly endpoint accuracy
# ---------------------------------------------------------------------------


def test_hourly_seeded_multi_lane_and_multi_hour_accuracy(anon_client, analytics_db):
    now = datetime.now(timezone.utc).replace(minute=15, second=0, microsecond=0)
    h_minus_2 = now - timedelta(hours=2)
    h_minus_1 = now - timedelta(hours=1)
    h_outside = now - timedelta(hours=30)

    # Hour -2: north (4, 8 -> avg 6.0, max 8, samples 2), south (10 -> avg 10.0, max 10, samples 1)
    _seed_lane_metric(analytics_db, h_minus_2, "north", 4, "low")
    _seed_lane_metric(analytics_db, h_minus_2 + timedelta(minutes=10), "north", 8, "medium")
    _seed_lane_metric(analytics_db, h_minus_2 + timedelta(minutes=20), "south", 10, "medium")
    _seed_violation(analytics_db, h_minus_2 + timedelta(minutes=5), "helmet", "north")
    _seed_violation(analytics_db, h_minus_2 + timedelta(minutes=25), "red_light", "south")

    # Hour -1: north (12 -> avg 12.0, max 12, samples 1), no violations
    _seed_lane_metric(analytics_db, h_minus_1, "north", 12, "high")

    # Current hour: violations only, no lane_metrics
    _seed_violation(analytics_db, now, "footpath", "east")

    # Outside 24h window: should be excluded when hours=24
    _seed_lane_metric(analytics_db, h_outside, "north", 99, "critical")
    _seed_violation(analytics_db, h_outside, "red_light", "north")

    resp = anon_client.get("/api/v1/analytics/hourly?hours=24", headers=_api_headers())
    assert resp.status_code == 200
    body = resp.json
    assert body["window_hours"] == 24
    assert body["lane"] is None
    assert body["totals"] == {"samples": 4, "violations": 3}

    h2_key = h_minus_2.replace(minute=0).isoformat(timespec="seconds")
    h1_key = h_minus_1.replace(minute=0).isoformat(timespec="seconds")
    h0_key = now.replace(minute=0).isoformat(timespec="seconds")

    assert [entry["hour"] for entry in body["hours"]] == [h2_key, h1_key, h0_key]

    assert body["hours"][0]["lanes"]["north"] == {"avg_vehicles": 6.0, "max_vehicles": 8, "samples": 2}
    assert body["hours"][0]["lanes"]["south"] == {"avg_vehicles": 10.0, "max_vehicles": 10, "samples": 1}
    assert body["hours"][0]["violations"] == 2

    assert body["hours"][1]["lanes"] == {"north": {"avg_vehicles": 12.0, "max_vehicles": 12, "samples": 1}}
    assert body["hours"][1]["violations"] == 0

    assert body["hours"][2]["lanes"] == {}
    assert body["hours"][2]["violations"] == 1

    # Filtered by lane=north
    north_resp = anon_client.get("/api/v1/analytics/hourly?hours=24&lane=north", headers=_api_headers())
    assert north_resp.status_code == 200
    north_body = north_resp.json
    assert north_body["lane"] == "north"
    assert north_body["totals"] == {"samples": 3, "violations": 1}
    assert [entry["hour"] for entry in north_body["hours"]] == [h2_key, h1_key]
    assert list(north_body["hours"][0]["lanes"].keys()) == ["north"]
    assert north_body["hours"][0]["violations"] == 1


# ---------------------------------------------------------------------------
# Peak hours endpoint accuracy
# ---------------------------------------------------------------------------


def test_peak_hours_ranking_and_window(anon_client, analytics_db):
    base_day = (datetime.now(timezone.utc) - timedelta(days=1)).replace(minute=0, second=0, microsecond=0)
    older_day = (datetime.now(timezone.utc) - timedelta(days=10)).replace(minute=0, second=0, microsecond=0)

    # Seed distinct UTC hours-of-day within last 7 days
    _seed_lane_metric(analytics_db, base_day.replace(hour=8), "north", 20)
    _seed_lane_metric(analytics_db, base_day.replace(hour=8, minute=30), "south", 16)  # avg 18.0, max 20
    _seed_lane_metric(analytics_db, base_day.replace(hour=17), "north", 30)
    _seed_lane_metric(analytics_db, base_day.replace(hour=17, minute=30), "south", 24)  # avg 27.0, max 30
    _seed_lane_metric(analytics_db, base_day.replace(hour=3), "north", 5)  # avg 5.0, max 5

    # Seed an older spike outside days=7
    _seed_lane_metric(analytics_db, older_day.replace(hour=22), "north", 100)

    resp = anon_client.get("/api/v1/analytics/peak-hours?days=7&top=2", headers=_api_headers())
    assert resp.status_code == 200
    body = resp.json
    assert body["window_days"] == 7
    assert body["top"] == 2
    assert body["peak_hours"] == [
        {"rank": 1, "hour": "17", "avg_vehicles": 27.0, "max_vehicles": 30, "samples": 2},
        {"rank": 2, "hour": "08", "avg_vehicles": 18.0, "max_vehicles": 20, "samples": 2},
    ]

    # Expanding days=14 includes the day-10 spike at hour "22" as rank 1
    wider = anon_client.get("/api/v1/analytics/peak-hours?days=14&top=5", headers=_api_headers())
    assert wider.status_code == 200
    assert [row["hour"] for row in wider.json["peak_hours"]] == ["22", "17", "08", "03"]


# ---------------------------------------------------------------------------
# Health score endpoint accuracy
# ---------------------------------------------------------------------------


def test_health_score_degrades_under_congestion_violations_and_overrides(anon_client, analytics_db):
    now = datetime.now(timezone.utc) - timedelta(minutes=10)

    # Light traffic, 0 violations, normal signal changes -> optimal / A
    _seed_lane_metric(analytics_db, now, "north", 2, "low")
    _seed_signal_event(analytics_db, now, "north", reason="adaptive cycle")
    good_resp = anon_client.get("/api/v1/analytics/health-score?hours=1", headers=_api_headers())
    assert good_resp.status_code == 200
    good = good_resp.json
    assert good["has_data"] is True
    assert good["score"] >= 90.0
    assert good["grade"] == "A"
    assert good["status"] == "optimal"

    # Heavy congestion + high violation rate + emergency overrides -> critical / F
    for idx in range(12):
        _seed_lane_metric(analytics_db, now + timedelta(seconds=idx), "north", 30, "critical")
        _seed_violation(analytics_db, now + timedelta(seconds=idx), "red_light", "north")
    for idx in range(6):
        _seed_signal_event(analytics_db, now + timedelta(seconds=idx), "north", reason="emergency override")

    bad_resp = anon_client.get("/api/v1/analytics/health-score?hours=1", headers=_api_headers())
    assert bad_resp.status_code == 200
    bad = bad_resp.json
    assert 0.0 <= bad["score"] < 50.0
    assert bad["grade"] == "F"
    assert bad["status"] == "critical"
    assert bad["factors"]["congestion"]["score"] < 20.0
    assert bad["factors"]["violations"]["score"] == 0.0
    assert bad["factors"]["violations"]["total"] == 12
    assert bad["factors"]["signal_stability"]["score"] == 0.0
    assert bad["factors"]["signal_stability"]["overrides"] == 6


# ---------------------------------------------------------------------------
# Parameter validation (400) & Cache-Control on errors
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "/api/v1/analytics/hourly?hours=0",
        "/api/v1/analytics/hourly?hours=-5",
        "/api/v1/analytics/hourly?hours=721",
        "/api/v1/analytics/hourly?hours=abc",
        "/api/v1/analytics/hourly?hours=1.5",
        "/api/v1/analytics/hourly?lane=north;DROP%20TABLE",
        "/api/v1/analytics/hourly?lane=%20%20%20",
        "/api/v1/analytics/peak-hours?days=0",
        "/api/v1/analytics/peak-hours?days=91",
        "/api/v1/analytics/peak-hours?days=nope",
        "/api/v1/analytics/peak-hours?top=0",
        "/api/v1/analytics/peak-hours?top=25",
        "/api/v1/analytics/peak-hours?top=two",
        "/api/v1/analytics/health-score?hours=0",
        "/api/v1/analytics/health-score?hours=721",
        "/api/v1/analytics/health-score?hours=invalid",
    ],
)
def test_invalid_parameters_return_400_and_no_store(anon_client, url):
    resp = anon_client.get(url, headers=_api_headers())
    assert resp.status_code == 400
    assert "error" in resp.json
    assert resp.headers.get("Cache-Control") == "no-store"
