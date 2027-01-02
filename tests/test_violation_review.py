"""Tests for violation review queue, snapshot viewer, filtering, and CSV/JSON export."""

from __future__ import annotations

import csv
import io
import json
import sqlite3
import threading
from pathlib import Path

import cv2
import numpy as np
import pytest
from werkzeug.serving import make_server

from core.db import Database
from core.security import hash_password
from tests.conftest import login, page_csrf


def _write_test_jpeg(path: Path) -> bytes:
    path.parent.mkdir(parents=True, exist_ok=True)
    img = np.zeros((120, 160, 3), dtype=np.uint8)
    cv2.rectangle(img, (20, 20), (140, 100), (40, 180, 255), -1)
    cv2.putText(
        img, "EVIDENCE", (28, 68), cv2.FONT_HERSHEY_SIMPLEX, 0.65, (10, 10, 10), 2
    )
    ok, buf = cv2.imencode(".jpg", img)
    assert ok
    data = buf.tobytes()
    path.write_bytes(data)
    return data


def test_legacy_database_migrates_in_place_preserving_rows_and_creating_index(tmp_path):
    db_path = tmp_path / "legacy.db"
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE violations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts TEXT NOT NULL,
            camera_id TEXT,
            lane_id TEXT,
            type TEXT NOT NULL,
            vehicle_class TEXT,
            confidence REAL,
            bbox TEXT,
            details TEXT,
            snapshot TEXT
        );
        INSERT INTO violations (ts, camera_id, lane_id, type, vehicle_class, confidence, snapshot)
        VALUES ('2026-01-01T10:00:00+00:00', 'cam-1', 'north', 'RED_LIGHT', 'car', 0.91, NULL);
        INSERT INTO violations (ts, camera_id, lane_id, type, vehicle_class, confidence, snapshot)
        VALUES ('2026-01-01T11:00:00+00:00', 'cam-1', 'south', 'FOOTPATH', 'motorcycle', 0.85, NULL);
        """
    )
    conn.commit()
    conn.close()

    db = Database(db_path)
    rows, total = db.query_violations(limit=10, offset=0)
    assert total == 2
    assert len(rows) == 2
    assert all(r["status"] == "pending" for r in rows)
    assert all(r["reviewed_by"] is None for r in rows)
    assert all(r["reviewed_at"] is None for r in rows)
    assert all(r["notes"] is None for r in rows)

    with db._connect() as c:
        indexes = {
            r["name"] for r in c.execute("PRAGMA index_list(violations)").fetchall()
        }
    assert "idx_violations_status_ts" in indexes
    db.close()

    # Re-opening must be idempotent and keep all rows intact.
    db2 = Database(db_path)
    rows2, total2 = db2.query_violations(limit=10, offset=0)
    assert total2 == 2
    assert len(rows2) == 2
    db2.close()


def test_purge_older_than_handles_missing_and_existing_snapshots(tmp_path):
    db = Database(tmp_path / "traffic.db")
    existing_snap = tmp_path / "violations" / "old_exists.jpg"
    _write_test_jpeg(existing_snap)
    missing_snap = tmp_path / "violations" / "old_missing.jpg"

    v1 = db.log_violation("RED_LIGHT", lane_id="north", snapshot=str(existing_snap))
    v2 = db.log_violation("FOOTPATH", lane_id="south", snapshot=str(missing_snap))
    v3 = db.log_violation("RED_LIGHT", lane_id="east", snapshot=None)

    with db._connect() as conn:
        conn.execute(
            "UPDATE violations SET ts = ? WHERE id IN (?, ?)",
            ("2000-01-01T00:00:00+00:00", v1, v2),
        )

    removed = db.purge_older_than(days=30)
    assert removed == 2
    assert not existing_snap.exists()
    remaining = db.recent_violations()
    assert [r["id"] for r in remaining] == [v3]
    db.close()


def test_snapshot_endpoint_auth_content_type_and_path_traversal(app, client, tmp_path):
    system = app.extensions["traffic"]["system"]
    snap_dir = tmp_path / "violations"
    system.violation_detector.snapshot_dir = snap_dir
    valid_path = snap_dir / "violation_20261224_100000_1.jpg"
    jpeg_bytes = _write_test_jpeg(valid_path)

    valid_id = system.db.log_violation(
        "RED_LIGHT", lane_id="north", snapshot=str(valid_path)
    )
    rel_id = system.db.log_violation(
        "RED_LIGHT", lane_id="north", snapshot=valid_path.name
    )
    missing_id = system.db.log_violation(
        "RED_LIGHT", lane_id="north", snapshot=str(snap_dir / "missing.jpg")
    )
    traversal_id = system.db.log_violation(
        "RED_LIGHT", lane_id="north", snapshot="../../config/system_config.json"
    )
    outside_file = tmp_path / "secret.jpg"
    outside_file.write_bytes(b"secret")
    outside_id = system.db.log_violation(
        "RED_LIGHT", lane_id="north", snapshot=str(outside_file)
    )

    # Unauthenticated request must receive 401.
    assert client.get(f"/api/violations/{valid_id}/snapshot").status_code == 401

    # Viewer, operator, and admin can all view valid snapshots.
    system.db.create_user("viewer1", hash_password("ViewerPass!123"), "viewer")
    system.db.create_user("operator1", hash_password("OperatorPass!123"), "operator")

    for username, password in (
        ("viewer1", "ViewerPass!123"),
        ("operator1", "OperatorPass!123"),
        ("admin", "ChangeMe!123"),
    ):
        user_client = app.test_client()
        login(user_client, username, password)
        resp = user_client.get(f"/api/violations/{valid_id}/snapshot")
        assert resp.status_code == 200
        assert resp.mimetype == "image/jpeg"
        assert resp.data == jpeg_bytes

        rel_resp = user_client.get(f"/api/violations/{rel_id}/snapshot")
        assert rel_resp.status_code == 200
        assert rel_resp.mimetype == "image/jpeg"

        assert (
            user_client.get(f"/api/violations/{missing_id}/snapshot").status_code == 404
        )
        assert (
            user_client.get(f"/api/violations/{traversal_id}/snapshot").status_code
            == 404
        )
        assert (
            user_client.get(f"/api/violations/{outside_id}/snapshot").status_code == 404
        )
        assert user_client.get("/api/violations/99999/snapshot").status_code == 404


def test_violations_filtering_pagination_and_compact_compatibility(admin_client, app):
    db = app.extensions["traffic"]["system"].db
    ids = []
    for i in range(30):
        lane = "north" if i % 2 == 0 else "south"
        vtype = "RED_LIGHT" if i % 3 == 0 else "FOOTPATH"
        conf = round(0.50 + (i % 5) * 0.1, 2)
        vid = db.log_violation(
            vtype, lane_id=lane, vehicle_class="car", confidence=conf
        )
        ids.append(vid)
        day = 10 + (i // 10)
        with db._connect() as conn:
            conn.execute(
                "UPDATE violations SET ts = ? WHERE id = ?",
                (f"2026-06-{day:02d}T12:{i:02d}:00+00:00", vid),
            )

    db.review_violation(ids[0], status="confirmed", reviewed_by="admin", notes="clear")
    db.review_violation(
        ids[1], status="false_positive", reviewed_by="admin", notes="glare"
    )

    # Compact without filters preserves exact {"recent"} shape.
    compact = admin_client.get("/api/violations?compact=1")
    assert compact.status_code == 200
    assert set(compact.json.keys()) == {"recent"}
    assert len(compact.json["recent"]) == 25

    # Pagination across all 30 rows.
    page1 = admin_client.get("/api/violations?limit=10&offset=0")
    page2 = admin_client.get("/api/violations?limit=10&offset=10")
    page3 = admin_client.get("/api/violations?limit=10&offset=20")
    assert page1.status_code == 200
    assert page1.json["total"] == 30
    assert len(page1.json["recent"]) == 10
    assert len(page2.json["recent"]) == 10
    assert len(page3.json["recent"]) == 10
    all_ids = [
        r["id"]
        for r in page1.json["recent"] + page2.json["recent"] + page3.json["recent"]
    ]
    assert len(set(all_ids)) == 30

    # Multi-facet filtering.
    filtered = admin_client.get(
        "/api/violations?compact=1&lane=north&type=RED_LIGHT&status=pending&min_confidence=0.7&from=2026-06-11&to=2026-06-12"
    )
    assert filtered.status_code == 200
    assert filtered.json["total"] == len(filtered.json["recent"])
    assert filtered.json["total"] > 0
    for row in filtered.json["recent"]:
        assert row["lane_id"] == "north"
        assert row["type"] == "RED_LIGHT"
        assert row["status"] == "pending"
        assert row["confidence"] >= 0.7
        assert "2026-06-11T00:00:00+00:00" <= row["ts"] <= "2026-06-12T23:59:59+00:00"

    # Invalid query params return 400.
    assert admin_client.get("/api/violations?status=unknown").status_code == 400
    assert admin_client.get("/api/violations?min_confidence=1.5").status_code == 400
    assert admin_client.get("/api/violations?from=not-a-date").status_code == 400
    assert admin_client.get("/api/violations?limit=abc").status_code == 400


def test_single_and_bulk_review_rbac_csrf_and_audit_log(app):
    db = app.extensions["traffic"]["system"].db
    db.create_user("viewer1", hash_password("ViewerPass!123"), "viewer")
    db.create_user("operator1", hash_password("OperatorPass!123"), "operator")

    v1 = db.log_violation(
        "RED_LIGHT", lane_id="north", vehicle_class="car", confidence=0.92
    )
    v2 = db.log_violation(
        "FOOTPATH", lane_id="east", vehicle_class="motorcycle", confidence=0.81
    )
    v3 = db.log_violation(
        "RED_LIGHT", lane_id="east", vehicle_class="bus", confidence=0.77
    )

    # Viewer receives 403 on review endpoints.
    viewer = app.test_client()
    login(viewer, "viewer1", "ViewerPass!123")
    v_csrf = page_csrf(viewer)
    assert (
        viewer.patch(
            f"/api/violations/{v1}/review",
            json={"status": "confirmed"},
            headers={"X-CSRF-Token": v_csrf},
        ).status_code
        == 403
    )
    assert (
        viewer.post(
            "/api/violations/bulk-review",
            json={"ids": [v2, v3], "status": "false_positive"},
            headers={"X-CSRF-Token": v_csrf},
        ).status_code
        == 403
    )

    # Operator needs CSRF token.
    operator = app.test_client()
    login(operator, "operator1", "OperatorPass!123")
    op_csrf = page_csrf(operator)
    assert (
        operator.patch(
            f"/api/violations/{v1}/review", json={"status": "confirmed"}
        ).status_code
        == 403
    )
    assert (
        operator.post(
            "/api/violations/bulk-review",
            json={"ids": [v2, v3], "status": "false_positive"},
        ).status_code
        == 403
    )

    # Single review succeeds and logs audit record.
    single = operator.patch(
        f"/api/violations/{v1}/review",
        json={"status": "confirmed", "notes": "Verified red light crossing"},
        headers={"X-CSRF-Token": op_csrf},
    )
    assert single.status_code == 200
    assert single.json["violation"]["status"] == "confirmed"
    assert single.json["violation"]["reviewed_by"] == "operator1"
    assert single.json["violation"]["reviewed_at"] is not None
    assert single.json["violation"]["notes"] == "Verified red light crossing"

    # Invalid status / missing violation ID.
    assert (
        operator.patch(
            f"/api/violations/{v1}/review",
            json={"status": "invalid"},
            headers={"X-CSRF-Token": op_csrf},
        ).status_code
        == 400
    )
    assert (
        operator.patch(
            "/api/violations/99999/review",
            json={"status": "confirmed"},
            headers={"X-CSRF-Token": op_csrf},
        ).status_code
        == 404
    )

    # Bulk review updates all selected rows and writes one summary audit entry.
    bulk = operator.post(
        "/api/violations/bulk-review",
        json={
            "ids": [v2, v3],
            "status": "false_positive",
            "notes": "Sun glare on east camera",
        },
        headers={"X-CSRF-Token": op_csrf},
    )
    assert bulk.status_code == 200
    assert bulk.json["updated"] == 2
    assert set(bulk.json["ids"]) == {v2, v3}
    assert db.get_violation(v2)["status"] == "false_positive"
    assert db.get_violation(v3)["status"] == "false_positive"

    audits = db.recent_audit(10)
    bulk_entry = next(a for a in audits if a["action"] == "violation_bulk_review")
    assert bulk_entry["username"] == "operator1"
    assert bulk_entry["role"] == "operator"
    assert str(v2) in bulk_entry["detail"] and str(v3) in bulk_entry["detail"]
    assert "false_positive" in bulk_entry["detail"]
    assert bulk_entry["ip"]

    single_entry = next(a for a in audits if a["action"] == "violation_review")
    assert single_entry["username"] == "operator1"
    assert single_entry["role"] == "operator"
    assert f"[{v1}]" in single_entry["detail"]
    assert "confirmed" in single_entry["detail"]
    assert single_entry["ip"]


def test_export_csv_and_json_filters_timestamps_and_formula_neutralization(app, client):
    db = app.extensions["traffic"]["system"].db
    db.create_user("viewer1", hash_password("ViewerPass!123"), "viewer")

    v1 = db.log_violation(
        "RED_LIGHT", lane_id="north", vehicle_class="=CMD|'/C calc'!A0", confidence=0.95
    )
    v2 = db.log_violation(
        "FOOTPATH", lane_id="south", vehicle_class="+truck", confidence=0.88
    )
    v3 = db.log_violation(
        "RED_LIGHT", lane_id="west", vehicle_class="car", confidence=0.72
    )

    db.review_violation(
        v1, status="confirmed", reviewed_by="admin", notes="@SUM(A1:A2)"
    )
    db.review_violation(v2, status="confirmed", reviewed_by="admin", notes="-1+1")
    db.review_violation(
        v3, status="false_positive", reviewed_by="admin", notes="ignored"
    )

    # Unauthenticated export rejected.
    assert client.get("/api/violations/export.csv").status_code == 401
    assert client.get("/api/violations/export.json").status_code == 401

    viewer = app.test_client()
    login(viewer, "viewer1", "ViewerPass!123")

    csv_resp = viewer.get("/api/violations/export.csv?status=confirmed")
    assert csv_resp.status_code == 200
    assert csv_resp.mimetype == "text/csv"
    assert "attachment" in csv_resp.headers["Content-Disposition"]
    assert csv_resp.headers["Content-Disposition"].endswith('.csv"')

    parsed = list(csv.DictReader(io.StringIO(csv_resp.get_data(as_text=True))))
    assert len(parsed) == 2
    by_id = {int(r["id"]): r for r in parsed}
    assert set(by_id.keys()) == {v1, v2}
    # Full ISO 8601 timestamps and neutralized formula prefixes.
    assert "T" in by_id[v1]["ts"] and "+00:00" in by_id[v1]["ts"]
    assert by_id[v1]["vehicle_class"] == "'=CMD|'/C calc'!A0"
    assert by_id[v1]["notes"] == "'@SUM(A1:A2)"
    assert by_id[v2]["vehicle_class"] == "'+truck"
    assert by_id[v2]["notes"] == "'-1+1"
    assert by_id[v1]["reviewed_by"] == "admin"

    json_resp = viewer.get("/api/violations/export.json?status=confirmed")
    assert json_resp.status_code == 200
    assert json_resp.mimetype == "application/json"
    assert "attachment" in json_resp.headers["Content-Disposition"]
    assert json_resp.headers["Content-Disposition"].endswith('.json"')

    data = json.loads(json_resp.get_data(as_text=True))
    assert data["total"] == 2
    assert data["filters"]["status"] == "confirmed"
    assert "T" in data["exported_at"]
    assert {v["id"] for v in data["violations"]} == {v1, v2}

    audits = db.recent_audit(10)
    export_actions = [a for a in audits if a["action"] == "violation_export"]
    assert len(export_actions) >= 2
    assert any("format=csv" in a["detail"] for a in export_actions)
    assert any("format=json" in a["detail"] for a in export_actions)


def test_dashboard_review_workflow_playwright_end_to_end(app, tmp_path):
    sync_api = pytest.importorskip("playwright.sync_api")

    system = app.extensions["traffic"]["system"]
    snap_dir = tmp_path / "violations"
    system.violation_detector.snapshot_dir = snap_dir
    snap1 = snap_dir / "v1.jpg"
    snap2 = snap_dir / "v2.jpg"
    _write_test_jpeg(snap1)
    _write_test_jpeg(snap2)

    system.db.create_user("viewer1", hash_password("ViewerPass!123"), "viewer")
    v1 = system.db.log_violation(
        "RED_LIGHT",
        lane_id="north",
        vehicle_class="car",
        confidence=0.93,
        snapshot=str(snap1),
    )
    v2 = system.db.log_violation(
        "FOOTPATH",
        lane_id="south",
        vehicle_class="motorcycle",
        confidence=0.86,
        snapshot=str(snap2),
    )

    server = make_server("127.0.0.1", 0, app, threaded=True)
    port = server.server_port
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    try:
        base_url = f"http://127.0.0.1:{port}"
        with sync_api.sync_playwright() as playwright:
            try:
                browser = playwright.chromium.launch(headless=True)
            except Exception as exc:  # pragma: no cover
                pytest.skip(f"Playwright Chromium unavailable: {exc}")

            try:
                # 1. Admin end-to-end triage + keyboard accessibility
                context = browser.new_context(viewport={"width": 1280, "height": 900})
                page = context.new_page()
                page.goto(f"{base_url}/login", wait_until="domcontentloaded")
                page.fill('input[name="username"]', "admin")
                page.fill('input[name="password"]', "ChangeMe!123")
                page.click('button[type="submit"]')
                page.wait_for_url(f"{base_url}/", wait_until="domcontentloaded")
                page.wait_for_selector(f'tr.violation-row[data-id="{v1}"]')

                # Open review drawer via Review button, check snapshot loaded and Escape focus restoration.
                trigger = page.locator(
                    f'tr.violation-row[data-id="{v1}"] button.open-review'
                ).last
                trigger.click()
                page.wait_for_selector("#review-drawer:not(.hidden)")
                assert (
                    page.evaluate(
                        "() => document.activeElement && document.activeElement.id"
                    )
                    == "review-close"
                )
                page.wait_for_function(
                    "() => document.getElementById('review-snapshot-img').naturalWidth > 0"
                )

                page.keyboard.press("Escape")
                page.wait_for_selector("#review-drawer.hidden", state="hidden")
                assert page.evaluate(
                    "() => document.activeElement && document.activeElement.dataset.id"
                ) == str(v1)

                # Re-open, add note, and confirm violation.
                trigger.click()
                page.wait_for_selector("#review-drawer:not(.hidden)")
                page.fill("#review-notes", "Clear red-light violation")
                page.click("#review-confirm")
                page.wait_for_function(
                    f"() => document.querySelector('tr.violation-row[data-id=\"{v1}\"] .status-badge').textContent.trim() === 'confirmed'"
                )
                page.keyboard.press("Escape")

                # Filter to pending, select remaining violation, and bulk dismiss.
                page.select_option("#filter-status", "pending")
                page.wait_for_function(
                    f"() => document.querySelectorAll('tr.violation-row').length === 1 && "
                    f"document.querySelector('tr.violation-row').dataset.id === '{v2}'"
                )
                assert "status=pending" in page.get_attribute("#export-csv", "href")
                assert "status=pending" in page.get_attribute("#export-json", "href")

                page.check(f'input.violation-check[data-id="{v2}"]')
                page.wait_for_selector("#bulk-review-bar:not(.hidden)")
                page.click("#bulk-false-positive")
                page.wait_for_function(
                    "() => document.querySelectorAll('tr.violation-row').length === 0"
                )
                assert system.db.get_violation(v2)["status"] == "false_positive"
                context.close()

                # 2. Viewer read-only experience
                v_ctx = browser.new_context(viewport={"width": 1280, "height": 900})
                v_page = v_ctx.new_page()
                v_page.goto(f"{base_url}/login", wait_until="domcontentloaded")
                v_page.fill('input[name="username"]', "viewer1")
                v_page.fill('input[name="password"]', "ViewerPass!123")
                v_page.click('button[type="submit"]')
                v_page.wait_for_url(f"{base_url}/", wait_until="domcontentloaded")
                v_page.wait_for_selector(f'tr.violation-row[data-id="{v1}"]')

                assert v_page.locator("#bulk-review-bar").count() == 0
                assert v_page.locator("#review-controls").count() == 0
                assert v_page.locator("input.violation-check").count() == 0
                assert v_page.locator("#export-csv").count() == 1
                assert v_page.locator("#export-json").count() == 1

                v_page.locator(
                    f'tr.violation-row[data-id="{v1}"] button.open-review'
                ).last.click()
                v_page.wait_for_selector("#review-drawer:not(.hidden)")
                v_page.wait_for_function(
                    "() => document.getElementById('review-snapshot-img').naturalWidth > 0"
                )
                v_ctx.close()
            finally:
                browser.close()
    finally:
        server.shutdown()
