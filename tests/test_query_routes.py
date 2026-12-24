from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from tests.conftest import login

API_HEADERS = {"X-API-Key": "test-api-key"}


def _seed_violations(db) -> list[int]:
    ids = [
        db.log_violation("RED_LIGHT", lane_id="north", vehicle_class="car", confidence=0.91),
        db.log_violation("HELMET", lane_id="north", vehicle_class="motorcycle", confidence=0.85),
        db.log_violation("RED_LIGHT", lane_id="south", vehicle_class="truck", confidence=0.78),
        db.log_violation("FOOTPATH", lane_id="east", vehicle_class="motorcycle", confidence=0.88),
        db.log_violation("RED_LIGHT", lane_id="north", vehicle_class="bus", confidence=0.94),
    ]
    return ids


def _seed_signal_events(db) -> None:
    db.log_signal_event("north", "GREEN", previous_state="RED", reason="adaptive", duration=20.0)
    db.log_signal_event("north", "YELLOW", previous_state="GREEN", reason="cycle", duration=3.0)
    db.log_signal_event("south", "GREEN", previous_state="RED", reason="adaptive", duration=15.0)
    db.log_signal_event("east", "GREEN", previous_state="RED", reason="emergency", duration=30.0)
    db.log_signal_event("north", "RED", previous_state="YELLOW", reason="cycle", duration=10.0)


@pytest.mark.parametrize("endpoint", ["/api/v1/violations", "/api/v1/signal-events"])
def test_v1_endpoints_require_auth(client, app, endpoint):
    unauth = client.get(endpoint)
    assert unauth.status_code == 401
    assert unauth.json["error"] == "authentication required"

    bad_key = client.get(endpoint, headers={"X-API-Key": "wrong-key"})
    assert bad_key.status_code == 401

    good_key = client.get(endpoint, headers=API_HEADERS)
    assert good_key.status_code == 200
    assert good_key.headers["Cache-Control"] == "no-store"
    assert good_key.json == {
        "items": [],
        "total": 0,
        "limit": 50,
        "offset": 0,
        "has_more": False,
    }

    session_client = login(app.test_client())
    session_resp = session_client.get(endpoint)
    assert session_resp.status_code == 200
    assert session_resp.json["items"] == []


def test_violations_pagination(client, app):
    db = app.extensions["traffic"]["system"].db
    ids = _seed_violations(db)

    page1 = client.get("/api/v1/violations?limit=2&offset=0", headers=API_HEADERS)
    assert page1.status_code == 200
    body1 = page1.json
    assert body1["total"] == 5
    assert body1["limit"] == 2
    assert body1["offset"] == 0
    assert body1["has_more"] is True
    assert [row["id"] for row in body1["items"]] == [ids[4], ids[3]]

    page2 = client.get("/api/v1/violations?limit=2&offset=2", headers=API_HEADERS)
    assert page2.status_code == 200
    body2 = page2.json
    assert body2["total"] == 5
    assert body2["has_more"] is True
    assert [row["id"] for row in body2["items"]] == [ids[2], ids[1]]

    page3 = client.get("/api/v1/violations?limit=2&offset=4", headers=API_HEADERS)
    assert page3.status_code == 200
    body3 = page3.json
    assert body3["total"] == 5
    assert body3["has_more"] is False
    assert [row["id"] for row in body3["items"]] == [ids[0]]

    # Exact boundary: offset + limit == total -> has_more is False
    exact = client.get("/api/v1/violations?limit=5&offset=0", headers=API_HEADERS)
    assert exact.status_code == 200
    assert exact.json["has_more"] is False
    assert len(exact.json["items"]) == 5

    # Offset past total returns empty list with has_more False
    past_end = client.get("/api/v1/violations?limit=2&offset=10", headers=API_HEADERS)
    assert past_end.status_code == 200
    assert past_end.json["items"] == []
    assert past_end.json["total"] == 5
    assert past_end.json["has_more"] is False


def test_violations_filtering_lane_type_and_hours(client, app):
    db = app.extensions["traffic"]["system"].db
    ids = _seed_violations(db)

    # Backdate the first violation by 48 hours so hours=24 excludes it.
    old_ts = (datetime.now(timezone.utc) - timedelta(hours=48)).isoformat(timespec="seconds")
    with db._connect() as conn:
        conn.execute("UPDATE violations SET ts = ? WHERE id = ?", (old_ts, ids[0]))

    by_lane = client.get("/api/v1/violations?lane=north", headers=API_HEADERS)
    assert by_lane.status_code == 200
    assert by_lane.json["total"] == 3
    assert all(row["lane_id"] == "north" for row in by_lane.json["items"])

    by_type = client.get("/api/v1/violations?type=RED_LIGHT", headers=API_HEADERS)
    assert by_type.status_code == 200
    assert by_type.json["total"] == 3
    assert all(row["type"] == "RED_LIGHT" for row in by_type.json["items"])

    by_hours = client.get("/api/v1/violations?hours=24", headers=API_HEADERS)
    assert by_hours.status_code == 200
    assert by_hours.json["total"] == 4
    assert ids[0] not in [row["id"] for row in by_hours.json["items"]]

    combined = client.get("/api/v1/violations?lane=north&type=RED_LIGHT&hours=24", headers=API_HEADERS)
    assert combined.status_code == 200
    assert combined.json["total"] == 1
    assert [row["id"] for row in combined.json["items"]] == [ids[4]]

    # Parameterized SQL safety check
    injection = client.get("/api/v1/violations?lane=north' OR '1'='1", headers=API_HEADERS)
    assert injection.status_code == 200
    assert injection.json["total"] == 0
    assert injection.json["items"] == []


def test_signal_events_pagination(client, app):
    db = app.extensions["traffic"]["system"].db
    _seed_signal_events(db)

    page1 = client.get("/api/v1/signal-events?limit=2&offset=0", headers=API_HEADERS)
    assert page1.status_code == 200
    body1 = page1.json
    assert body1["total"] == 5
    assert body1["limit"] == 2
    assert body1["offset"] == 0
    assert body1["has_more"] is True
    assert len(body1["items"]) == 2
    assert body1["items"][0]["id"] > body1["items"][1]["id"]

    page3 = client.get("/api/v1/signal-events?limit=2&offset=4", headers=API_HEADERS)
    assert page3.status_code == 200
    assert page3.json["has_more"] is False
    assert len(page3.json["items"]) == 1


def test_signal_events_filtering_lane_reason_and_hours(client, app):
    db = app.extensions["traffic"]["system"].db
    _seed_signal_events(db)

    # Backdate the oldest signal event (id=1) by 72 hours.
    old_ts = (datetime.now(timezone.utc) - timedelta(hours=72)).isoformat(timespec="seconds")
    with db._connect() as conn:
        conn.execute("UPDATE signal_events SET ts = ? WHERE id = 1", (old_ts,))

    by_lane = client.get("/api/v1/signal-events?lane=north", headers=API_HEADERS)
    assert by_lane.status_code == 200
    assert by_lane.json["total"] == 3
    assert all(row["lane_id"] == "north" for row in by_lane.json["items"])

    by_reason = client.get("/api/v1/signal-events?reason=adaptive", headers=API_HEADERS)
    assert by_reason.status_code == 200
    assert by_reason.json["total"] == 2
    assert all(row["reason"] == "adaptive" for row in by_reason.json["items"])

    by_hours = client.get("/api/v1/signal-events?hours=24", headers=API_HEADERS)
    assert by_hours.status_code == 200
    assert by_hours.json["total"] == 4
    assert all(row["id"] != 1 for row in by_hours.json["items"])

    combined = client.get(
        "/api/v1/signal-events?lane=north&reason=adaptive&hours=24",
        headers=API_HEADERS,
    )
    assert combined.status_code == 200
    assert combined.json["total"] == 0
    assert combined.json["items"] == []

    combined_wide = client.get(
        "/api/v1/signal-events?lane=north&reason=adaptive&hours=100",
        headers=API_HEADERS,
    )
    assert combined_wide.status_code == 200
    assert combined_wide.json["total"] == 1
    assert combined_wide.json["items"][0]["id"] == 1


@pytest.mark.parametrize("endpoint", ["/api/v1/violations", "/api/v1/signal-events"])
@pytest.mark.parametrize(
    "query_string",
    [
        "limit=0",
        "limit=-5",
        "limit=201",
        "limit=abc",
        "limit=1.5",
        "offset=-1",
        "offset=xyz",
        "offset=2.5",
        "hours=0",
        "hours=-10",
        "hours=721",
        "hours=abc",
        "hours=12.5",
    ],
)
def test_invalid_query_parameters_return_400(client, endpoint, query_string):
    resp = client.get(f"{endpoint}?{query_string}", headers=API_HEADERS)
    assert resp.status_code == 400
    assert "error" in resp.json


@pytest.mark.parametrize("endpoint", ["/api/v1/violations", "/api/v1/signal-events"])
@pytest.mark.parametrize(
    "query_string,expected_limit,expected_offset",
    [
        ("limit=1&offset=0&hours=1", 1, 0),
        ("limit=200&offset=0&hours=720", 200, 0),
        ("limit=&offset=&hours=", 50, 0),
    ],
)
def test_boundary_valid_parameters_return_200(client, endpoint, query_string, expected_limit, expected_offset):
    resp = client.get(f"{endpoint}?{query_string}", headers=API_HEADERS)
    assert resp.status_code == 200
    assert resp.json["limit"] == expected_limit
    assert resp.json["offset"] == expected_offset
