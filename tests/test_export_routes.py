from __future__ import annotations

import csv
import io
import re
from datetime import datetime, timedelta, timezone

import pytest

from core.security import hash_password
from tests.conftest import login


def _parse_csv(text: str) -> tuple[list[str], list[list[str]]]:
    rows = list(csv.reader(io.StringIO(text)))
    assert rows, "CSV output must contain at least a header row"
    return rows[0], rows[1:]


def _seed_datasets(app) -> None:
    db = app.extensions["traffic"]["system"].db
    db.log_violation(
        "RED_LIGHT",
        lane_id="north",
        vehicle_class="car",
        confidence=0.91,
        bbox=[10, 20, 30, 40],
        details={"track_id": 7},
        snapshot="snap_1.jpg",
        camera_id="cam-1",
    )
    db.log_violation(
        "FOOTPATH",
        lane_id="east",
        vehicle_class="motorcycle",
        confidence=0.84,
        camera_id="cam-2",
    )
    db.log_signal_event(
        "north",
        "GREEN",
        previous_state="RED",
        reason="adaptive demand",
        duration=25.0,
    )
    db.log_signal_event(
        "south",
        "YELLOW",
        previous_state="GREEN",
        reason="max green reached",
        duration=3.0,
    )
    db.log_lane_metrics({"north": 12, "south": 4}, {"north": "heavy", "south": "light"})

    # Insert an older row (> 48h ago) into each table to test `hours` window filtering.
    old_ts = (datetime.now(timezone.utc) - timedelta(hours=48)).isoformat(timespec="seconds")
    with db._connect() as conn:
        conn.execute(
            "INSERT INTO violations (ts, camera_id, lane_id, type, vehicle_class, confidence) "
            "VALUES (?,?,?,?,?,?)",
            (old_ts, "cam-old", "west", "RED_LIGHT", "truck", 0.75),
        )
        conn.execute(
            "INSERT INTO signal_events (ts, lane_id, previous_state, new_state, reason, duration) "
            "VALUES (?,?,?,?,?,?)",
            (old_ts, "west", "RED", "GREEN", "old event", 15.0),
        )
        conn.execute(
            "INSERT INTO lane_metrics (ts, lane_id, vehicle_count, density_level) VALUES (?,?,?,?)",
            (old_ts, "west", 99, "congested"),
        )


def test_export_requires_authentication(client, app):
    # Unauthenticated request is rejected.
    resp = client.get("/api/export/violations")
    assert resp.status_code == 401
    assert resp.json["error"] == "authentication required"

    # Invalid API key is rejected.
    bad_key = client.get("/api/export/violations", headers={"X-API-Key": "wrong-key"})
    assert bad_key.status_code == 401

    # Valid API key succeeds.
    ok_key = client.get("/api/export/violations", headers={"X-API-Key": "test-api-key"})
    assert ok_key.status_code == 200
    assert ok_key.headers["Cache-Control"] == "no-store"

    # Logged-in viewer session also succeeds.
    app.extensions["traffic"]["system"].db.create_user(
        "viewer_export", hash_password("ViewerExport!123"), "viewer"
    )
    viewer_client = app.test_client()
    login(viewer_client, "viewer_export", "ViewerExport!123")
    ok_session = viewer_client.get("/api/export/metrics?format=json")
    assert ok_session.status_code == 200
    assert ok_session.json["dataset"] == "metrics"


@pytest.mark.parametrize(
    ("dataset", "expected_columns", "expected_recent_count", "expected_72h_count"),
    [
        (
            "violations",
            ["id", "ts", "camera_id", "lane_id", "type", "vehicle_class", "confidence", "bbox", "details", "snapshot"],
            2,
            3,
        ),
        (
            "signals",
            ["id", "ts", "lane_id", "previous_state", "new_state", "reason", "duration"],
            2,
            3,
        ),
        (
            "metrics",
            ["id", "ts", "lane_id", "vehicle_count", "density_level"],
            2,
            3,
        ),
    ],
)
def test_export_csv_all_datasets(admin_client, app, dataset, expected_columns, expected_recent_count, expected_72h_count):
    _seed_datasets(app)

    # Default format is CSV, default hours is 24.
    resp = admin_client.get(f"/api/export/{dataset}")
    assert resp.status_code == 200
    assert resp.mimetype == "text/csv"
    assert resp.headers["Cache-Control"] == "no-store"
    disposition = resp.headers["Content-Disposition"]
    assert re.fullmatch(
        rf'attachment; filename="smart-traffic-{dataset}-\d{{8}}T\d{{6}}Z\.csv"',
        disposition,
    ), disposition

    header, data_rows = _parse_csv(resp.get_data(as_text=True))
    assert header == expected_columns
    assert len(data_rows) == expected_recent_count

    # Wider window includes the 48h-old row.
    resp_72h = admin_client.get(f"/api/export/{dataset}?format=csv&hours=72")
    assert resp_72h.status_code == 200
    _, rows_72h = _parse_csv(resp_72h.get_data(as_text=True))
    assert len(rows_72h) == expected_72h_count

    # Limit restricts row count.
    resp_limited = admin_client.get(f"/api/export/{dataset}?hours=72&limit=1")
    assert resp_limited.status_code == 200
    _, rows_limited = _parse_csv(resp_limited.get_data(as_text=True))
    assert len(rows_limited) == 1


@pytest.mark.parametrize(
    ("dataset", "expected_keys"),
    [
        ("violations", {"id", "ts", "camera_id", "lane_id", "type", "vehicle_class", "confidence", "bbox", "details", "snapshot"}),
        ("signals", {"id", "ts", "lane_id", "previous_state", "new_state", "reason", "duration"}),
        ("metrics", {"id", "ts", "lane_id", "vehicle_count", "density_level"}),
    ],
)
def test_export_json_all_datasets(admin_client, app, dataset, expected_keys):
    _seed_datasets(app)

    resp = admin_client.get(f"/api/export/{dataset}?format=json&hours=24&limit=10")
    assert resp.status_code == 200
    assert resp.mimetype == "application/json"
    assert resp.headers["Cache-Control"] == "no-store"
    disposition = resp.headers["Content-Disposition"]
    assert re.fullmatch(
        rf'attachment; filename="smart-traffic-{dataset}-\d{{8}}T\d{{6}}Z\.json"',
        disposition,
    ), disposition

    payload = resp.json
    assert payload["dataset"] == dataset
    assert payload["hours"] == 24
    assert payload["limit"] == 10
    assert payload["count"] == 2
    assert len(payload["rows"]) == 2
    assert set(payload["rows"][0].keys()) == expected_keys


def test_export_invalid_dataset_format_and_bounds(admin_client):
    # Invalid dataset -> 400
    bad_dataset = admin_client.get("/api/export/audit")
    assert bad_dataset.status_code == 400
    assert "error" in bad_dataset.json

    # Invalid format -> 400
    bad_format = admin_client.get("/api/export/violations?format=xml")
    assert bad_format.status_code == 400
    assert "error" in bad_format.json

    # Non-integer and out-of-bounds `hours` -> 400
    for bad_hours in ("abc", "0", "-5", "721", "12.5"):
        resp = admin_client.get(f"/api/export/violations?hours={bad_hours}")
        assert resp.status_code == 400, f"expected 400 for hours={bad_hours}"
        assert "error" in resp.json

    # Non-integer and out-of-bounds `limit` -> 400
    for bad_limit in ("xyz", "0", "-1", "10001", "5.5"):
        resp = admin_client.get(f"/api/export/violations?limit={bad_limit}")
        assert resp.status_code == 400, f"expected 400 for limit={bad_limit}"
        assert "error" in resp.json

    # Exact boundary values succeed.
    assert admin_client.get("/api/export/violations?hours=1&limit=1").status_code == 200
    assert admin_client.get("/api/export/violations?hours=720&limit=10000").status_code == 200


@pytest.mark.parametrize(
    "payload",
    [
        "=CMD|' /C calc'!A0",
        "+SUM(A1:A2)",
        "-1+1",
        "@SUM(1+1)",
        "\tmalicious",
        "\rmalicious",
    ],
)
def test_csv_formula_injection_neutralization(admin_client, app, payload):
    db = app.extensions["traffic"]["system"].db
    db.log_signal_event(
        "north",
        "GREEN",
        previous_state="RED",
        reason=payload,
        duration=10.0,
    )

    csv_resp = admin_client.get("/api/export/signals?format=csv&limit=1")
    assert csv_resp.status_code == 200
    header, rows = _parse_csv(csv_resp.get_data(as_text=True))
    reason_idx = header.index("reason")
    assert rows[0][reason_idx] == "'" + payload

    # JSON export preserves the raw value without CSV quoting prefix.
    json_resp = admin_client.get("/api/export/signals?format=json&limit=1")
    assert json_resp.status_code == 200
    assert json_resp.json["rows"][0]["reason"] == payload
