from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from flask import Flask

from core.db import Database
from dashboard.incidents_routes import register_incidents_routes

TEST_API_KEY = "test-incidents-api-key"


def _iso_hours_ago(hours: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat(timespec="seconds")


def _set_row_ts(db: Database, table: str, row_id: int, ts: str) -> None:
    with db._connect() as conn:
        conn.execute(f"UPDATE {table} SET ts = ? WHERE id = ?", (ts, row_id))


@pytest.fixture()
def incidents_env(tmp_path):
    db = Database(tmp_path / "incidents.db")
    app = Flask(__name__)
    app.config.update(
        TESTING=True,
        SECRET_KEY="test-secret-key",
        API_KEY=TEST_API_KEY,
        JSON_SORT_KEYS=False,
    )
    register_incidents_routes(app, db=db)
    client = app.test_client()
    try:
        yield app, client, db
    finally:
        db.close()


def _auth_headers() -> dict[str, str]:
    return {"X-API-Key": TEST_API_KEY}


def test_timeline_requires_authentication(incidents_env):
    _, client, _ = incidents_env
    resp = client.get("/api/v1/incidents/timeline")
    assert resp.status_code == 401
    assert resp.headers.get("Cache-Control") == "no-store"
    assert resp.get_json() == {"error": "authentication required"}

    bad_key_resp = client.get("/api/v1/incidents/timeline", headers={"X-API-Key": "wrong-key"})
    assert bad_key_resp.status_code == 401
    assert bad_key_resp.headers.get("Cache-Control") == "no-store"


def test_timeline_supports_session_auth_via_traffic_extension(tmp_path):
    db = Database(tmp_path / "session_incidents.db")
    db.create_user("viewer1", "unused-hash", "viewer")
    sid = db.create_session("viewer1", ttl=3600)

    app = Flask(__name__)
    app.config.update(TESTING=True, SECRET_KEY="session-secret", API_KEY="")
    app.extensions["traffic"] = {"system": SimpleNamespace(db=db)}
    register_incidents_routes(app)

    client = app.test_client()
    with client.session_transaction() as sess:
        sess["sid"] = sid

    resp = client.get("/api/v1/incidents/timeline")
    assert resp.status_code == 200
    assert resp.headers.get("Cache-Control") == "no-store"
    payload = resp.get_json()
    assert payload["total"] == 0
    assert payload["items"] == []
    db.close()


def test_timeline_empty_database(incidents_env):
    _, client, _ = incidents_env
    resp = client.get("/api/v1/incidents/timeline", headers=_auth_headers())
    assert resp.status_code == 200
    assert resp.headers.get("Cache-Control") == "no-store"
    data = resp.get_json()
    assert data["window_hours"] == 24
    assert data["limit"] == 100
    assert data["total"] == 0
    assert data["counts_by_kind"] == {
        "violation": 0,
        "signal": 0,
        "emergency": 0,
        "audit": 0,
    }
    assert data["items"] == []


def test_timeline_aggregates_all_sources_in_reverse_chronological_order(incidents_env):
    _, client, db = incidents_env

    # Insert one event of each kind with deterministic timestamps.
    v_id = db.log_violation(
        "RED_LIGHT",
        lane_id="north",
        vehicle_class="car",
        confidence=0.92,
        bbox=[10, 20, 30, 40],
        details={"track_id": 11},
        snapshot="snap_1.jpg",
    )
    _set_row_ts(db, "violations", v_id, _iso_hours_ago(4))

    db.log_signal_event("south", "GREEN", previous_state="RED", reason="adaptive", duration=15.0)
    with db._connect() as conn:
        sig_id = conn.execute("SELECT MAX(id) FROM signal_events").fetchone()[0]
    _set_row_ts(db, "signal_events", sig_id, _iso_hours_ago(3))

    db.audit("admin", "admin", "signal_override", "north:30s", "127.0.0.1")
    with db._connect() as conn:
        audit_id = conn.execute("SELECT MAX(id) FROM audit_log").fetchone()[0]
    _set_row_ts(db, "audit_log", audit_id, _iso_hours_ago(2))

    db.log_signal_event("east", "GREEN", previous_state="RED", reason="emergency: AMBULANCE", duration=30.0)
    with db._connect() as conn:
        emerg_id = conn.execute("SELECT MAX(id) FROM signal_events").fetchone()[0]
    _set_row_ts(db, "signal_events", emerg_id, _iso_hours_ago(1))

    resp = client.get("/api/v1/incidents/timeline", headers=_auth_headers())
    assert resp.status_code == 200
    assert resp.headers.get("Cache-Control") == "no-store"

    data = resp.get_json()
    assert data["total"] == 4
    assert data["counts_by_kind"] == {
        "violation": 1,
        "signal": 1,
        "emergency": 1,
        "audit": 1,
    }

    items = data["items"]
    assert [item["kind"] for item in items] == ["emergency", "audit", "signal", "violation"]

    timestamps = [item["timestamp"] for item in items]
    assert timestamps == sorted(timestamps, reverse=True)

    required_keys = {"id", "kind", "severity", "timestamp", "lane", "summary", "details"}
    for item in items:
        assert required_keys.issubset(item.keys())

    # Spot-check normalized fields per source.
    emerg_item, audit_item, signal_item, viol_item = items
    assert emerg_item["id"] == f"emergency:{emerg_id}"
    assert emerg_item["severity"] == "critical"
    assert emerg_item["lane"] == "east"
    assert emerg_item["details"]["reason"] == "emergency: AMBULANCE"

    assert audit_item["id"] == f"audit:{audit_id}"
    assert audit_item["severity"] == "warning"
    assert audit_item["lane"] is None
    assert audit_item["details"]["action"] == "signal_override"
    assert audit_item["details"]["username"] == "admin"

    assert signal_item["id"] == f"signal:{sig_id}"
    assert signal_item["severity"] == "info"
    assert signal_item["lane"] == "south"
    assert signal_item["details"]["previous_state"] == "RED"
    assert signal_item["details"]["new_state"] == "GREEN"

    assert viol_item["id"] == f"violation:{v_id}"
    assert viol_item["severity"] == "high"
    assert viol_item["lane"] == "north"
    assert viol_item["details"]["type"] == "RED_LIGHT"
    assert viol_item["details"]["bbox"] == [10, 20, 30, 40]
    assert viol_item["details"]["details"] == {"track_id": 11}


def test_timeline_kind_filter_single_and_multiple(incidents_env):
    _, client, db = incidents_env
    db.log_violation("FOOTPATH", lane_id="west")
    db.log_signal_event("north", "GREEN", previous_state="RED", reason="adaptive", duration=10.0)
    db.log_signal_event("north", "GREEN", previous_state="RED", reason="emergency priority", duration=30.0)
    db.audit("op", "operator", "login", "", "127.0.0.1")

    # Single kind: emergency only
    r_emerg = client.get("/api/v1/incidents/timeline?kind=emergency", headers=_auth_headers())
    assert r_emerg.status_code == 200
    d_emerg = r_emerg.get_json()
    assert d_emerg["total"] == 1
    assert d_emerg["counts_by_kind"] == {"violation": 0, "signal": 0, "emergency": 1, "audit": 0}
    assert [i["kind"] for i in d_emerg["items"]] == ["emergency"]

    # Single kind: signal only (must exclude emergency)
    r_sig = client.get("/api/v1/incidents/timeline?kind=signal", headers=_auth_headers())
    assert r_sig.status_code == 200
    d_sig = r_sig.get_json()
    assert d_sig["total"] == 1
    assert d_sig["counts_by_kind"] == {"violation": 0, "signal": 1, "emergency": 0, "audit": 0}
    assert [i["kind"] for i in d_sig["items"]] == ["signal"]

    # Comma-separated multiple kinds
    r_multi = client.get("/api/v1/incidents/timeline?kind=violation,audit", headers=_auth_headers())
    assert r_multi.status_code == 200
    d_multi = r_multi.get_json()
    assert d_multi["total"] == 2
    assert d_multi["counts_by_kind"] == {"violation": 1, "signal": 0, "emergency": 0, "audit": 1}
    assert {i["kind"] for i in d_multi["items"]} == {"violation", "audit"}


def test_timeline_lane_filter(incidents_env):
    _, client, db = incidents_env
    db.log_violation("RED_LIGHT", lane_id="north")
    db.log_violation("FOOTPATH", lane_id="south")
    db.log_signal_event("north", "GREEN", previous_state="RED", reason="emergency: FIRE", duration=25.0)
    db.log_signal_event("south", "YELLOW", previous_state="GREEN", reason="cycle", duration=3.0)
    db.audit("admin", "admin", "login", "", "127.0.0.1")

    resp = client.get("/api/v1/incidents/timeline?lane=north", headers=_auth_headers())
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["filters"]["lane"] == "north"
    assert data["total"] == 2
    assert data["counts_by_kind"] == {"violation": 1, "signal": 0, "emergency": 1, "audit": 0}
    assert all(item["lane"] == "north" for item in data["items"])


def test_timeline_hours_and_limit_filters(incidents_env):
    _, client, db = incidents_env

    # 3 recent events inside 2h window + 1 old event at 10h ago.
    v_old = db.log_violation("RED_LIGHT", lane_id="north")
    _set_row_ts(db, "violations", v_old, _iso_hours_ago(10))

    v_recent = db.log_violation("FOOTPATH", lane_id="north")
    _set_row_ts(db, "violations", v_recent, _iso_hours_ago(1.5))

    db.log_signal_event("north", "GREEN", previous_state="RED", reason="adaptive", duration=10.0)
    with db._connect() as conn:
        s_recent = conn.execute("SELECT MAX(id) FROM signal_events").fetchone()[0]
    _set_row_ts(db, "signal_events", s_recent, _iso_hours_ago(1.0))

    db.audit("admin", "admin", "logout", "", "127.0.0.1")
    with db._connect() as conn:
        a_recent = conn.execute("SELECT MAX(id) FROM audit_log").fetchone()[0]
    _set_row_ts(db, "audit_log", a_recent, _iso_hours_ago(0.5))

    # hours=2 excludes the 10h-old violation.
    r_hours = client.get("/api/v1/incidents/timeline?hours=2", headers=_auth_headers())
    assert r_hours.status_code == 200
    d_hours = r_hours.get_json()
    assert d_hours["window_hours"] == 2
    assert d_hours["total"] == 3
    assert len(d_hours["items"]) == 3
    assert f"violation:{v_old}" not in {i["id"] for i in d_hours["items"]}

    # limit=2 returns only the 2 newest events while total reflects the window count.
    r_limit = client.get("/api/v1/incidents/timeline?hours=2&limit=2", headers=_auth_headers())
    assert r_limit.status_code == 200
    d_limit = r_limit.get_json()
    assert d_limit["limit"] == 2
    assert d_limit["total"] == 3
    assert len(d_limit["items"]) == 2
    assert [i["kind"] for i in d_limit["items"]] == ["audit", "signal"]


@pytest.mark.parametrize(
    "query",
    [
        "hours=0",
        "hours=-5",
        "hours=721",
        "hours=abc",
        "hours=",
        "limit=0",
        "limit=-1",
        "limit=501",
        "limit=notanint",
        "limit=",
        "kind=",
        "kind=unknown",
        "kind=violation,bogus",
        "kind=violation,",
        "lane=",
        "lane=%20%20",
    ],
)
def test_timeline_rejects_invalid_query_params(incidents_env, query):
    _, client, _ = incidents_env
    resp = client.get(f"/api/v1/incidents/timeline?{query}", headers=_auth_headers())
    assert resp.status_code == 400
    assert resp.headers.get("Cache-Control") == "no-store"
    body = resp.get_json()
    assert "error" in body and isinstance(body["error"], str)
