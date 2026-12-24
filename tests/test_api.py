from __future__ import annotations

import io
import re
import time

from core.security import hash_password
from tests.conftest import login, page_csrf


def test_health_and_readiness(client):
    health = client.get("/healthz")
    assert health.status_code == 200
    assert health.json["status"] == "ok"

    ready = client.get("/readyz")
    assert ready.status_code == 200
    assert ready.json["database"] is True
    assert ready.json["detector"] is True


def test_unauthenticated_access_is_challenged(client):
    root = client.get("/")
    assert root.status_code == 302
    assert "/login" in root.headers["Location"]

    api = client.get("/api/stats")
    assert api.status_code == 401
    assert api.json["error"] == "authentication required"


def test_login_rejects_bad_password(client, app):
    html = client.get("/login").get_data(as_text=True)
    token = re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)
    response = client.post(
        "/login",
        data={"username": "admin", "password": "wrong", "csrf_token": token},
    )
    assert response.status_code == 401
    assert "Invalid username or password" in response.get_data(as_text=True)
    assert app.extensions["traffic"]["system"].db.recent_audit()[0]["action"] == "login_failed"


def test_dashboard_and_json_apis(admin_client):
    page = admin_client.get("/")
    assert page.status_code == 200
    body = page.get_data(as_text=True)
    assert "Live intersection" in body
    assert "Adaptive signals" in body

    stats = admin_client.get("/api/stats")
    assert stats.status_code == 200
    for key in ("vehicles_current_frame", "lane_counts", "signal", "detector", "worker", "db"):
        assert key in stats.json

    assert admin_client.get("/api/violations").status_code == 200
    assert admin_client.get("/api/signals").status_code == 200
    assert admin_client.get("/api/audit").status_code == 200
    metrics = admin_client.get("/metrics")
    assert metrics.status_code == 200
    assert "traffic_worker_up" in metrics.get_data(as_text=True)


def test_metrics_supports_api_key(client):
    assert client.get("/metrics").status_code == 401
    assert client.get("/metrics", headers={"X-API-Key": "wrong"}).status_code == 401
    response = client.get("/metrics", headers={"X-API-Key": "test-api-key"})
    assert response.status_code == 200
    assert "traffic_vehicles_current" in response.get_data(as_text=True)


def test_security_headers_are_set(client):
    response = client.get("/login")
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert response.headers["X-Frame-Options"] == "DENY"
    assert "default-src 'self'" in response.headers["Content-Security-Policy"]
    assert "HttpOnly" in response.headers.get("Set-Cookie", "HttpOnly")


def test_login_rate_limit(client):
    html = client.get("/login").get_data(as_text=True)
    token = re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)
    statuses = [
        client.post(
            "/login",
            data={"username": "admin", "password": "wrong", "csrf_token": token},
        ).status_code
        for _ in range(6)
    ]
    assert statuses[-1] == 429


def test_operator_can_override_signal(admin_client):
    token = page_csrf(admin_client)
    denied = admin_client.post("/api/override", json={"lane": "north", "duration": 10})
    assert denied.status_code == 403

    response = admin_client.post(
        "/api/override",
        json={"lane": "north", "duration": 10, "reason": "test"},
        headers={"X-CSRF-Token": token},
    )
    assert response.status_code == 200
    assert response.json["lane"] == "north"
    assert response.json["signals"]["signals"]["north"]["state"] == "GREEN"

    cleared = admin_client.post(
        "/api/override/clear",
        json={},
        headers={"X-CSRF-Token": token},
    )
    assert cleared.status_code == 200


def test_viewer_cannot_override(app):
    app.extensions["traffic"]["system"].db.create_user(
        "viewer", hash_password("ViewerPass!123"), "viewer"
    )
    viewer = app.test_client()
    login(viewer, "viewer", "ViewerPass!123")
    assert viewer.get("/").status_code == 200
    response = viewer.post(
        "/api/override",
        json={"lane": "north"},
        headers={"X-CSRF-Token": page_csrf(viewer)},
    )
    assert response.status_code == 403


def test_admin_can_manage_users(admin_client):
    token = page_csrf(admin_client)
    created = admin_client.post(
        "/api/users",
        json={"username": "operator1", "password": "OperatorPass!123", "role": "operator"},
        headers={"X-CSRF-Token": token},
    )
    assert created.status_code == 201

    duplicate = admin_client.post(
        "/api/users",
        json={"username": "operator1", "password": "OperatorPass!123", "role": "operator"},
        headers={"X-CSRF-Token": token},
    )
    assert duplicate.status_code == 409

    weak = admin_client.post(
        "/api/users",
        json={"username": "weak", "password": "short", "role": "viewer"},
        headers={"X-CSRF-Token": token},
    )
    assert weak.status_code == 400

    listing = admin_client.get("/api/users")
    assert listing.status_code == 200
    assert any(user["username"] == "operator1" for user in listing.json["users"])


def test_user_can_change_own_password(admin_client, app):
    token = page_csrf(admin_client)
    wrong = admin_client.post(
        "/account/password",
        data={
            "current_password": "not-the-password",
            "new_password": "BrandNewPass!123",
            "confirm_password": "BrandNewPass!123",
            "csrf_token": token,
        },
    )
    assert wrong.status_code == 302
    assert "password=wrong" in wrong.headers["Location"]

    changed = admin_client.post(
        "/account/password",
        data={
            "current_password": "ChangeMe!123",
            "new_password": "BrandNewPass!123",
            "confirm_password": "BrandNewPass!123",
            "csrf_token": token,
        },
    )
    assert changed.status_code == 302
    assert "password=changed" in changed.headers["Location"]

    store = app.extensions["traffic"]["users"]
    assert store.authenticate("admin", "ChangeMe!123") is None
    assert store.authenticate("admin", "BrandNewPass!123")["role"] == "admin"


def test_upload_rejects_non_video(admin_client):
    token = page_csrf(admin_client)
    response = admin_client.post(
        "/upload",
        data={"video": (io.BytesIO(b"not really a video"), "notes.txt")},
        headers={"X-CSRF-Token": token},
        content_type="multipart/form-data",
    )
    assert response.status_code == 400

    fake = admin_client.post(
        "/upload",
        data={"video": (io.BytesIO(b"MP4 but not readable"), "fake.mp4")},
        headers={"X-CSRF-Token": token},
        content_type="multipart/form-data",
    )
    assert fake.status_code == 400
    assert "not a readable video" in fake.json["error"]


def test_upload_processes_video_and_serves_output(admin_client, tiny_video, app):
    token = page_csrf(admin_client)
    with tiny_video.open("rb") as handle:
        response = admin_client.post(
            "/upload",
            data={"video": (handle, "clip.mp4")},
            headers={"X-CSRF-Token": token},
            content_type="multipart/form-data",
        )
    assert response.status_code == 202, response.get_data(as_text=True)
    job_id = response.json["job_id"]

    job = {}
    for _ in range(60):
        time.sleep(0.5)
        job = admin_client.get(f"/api/jobs/{job_id}").json
        if job["status"] in ("done", "error"):
            break
    assert job["status"] == "done", job
    result = job["result"]
    assert result["frames_total"] == 8
    # The configured upload detection interval is 2, so every second frame is inferred.
    assert result["frames_processed"] == 4
    assert result["output_url"].startswith("/output/")
    assert admin_client.get(result["output_url"]).status_code == 200
    uploads = app.extensions["traffic"]["system"].db.recent_uploads()
    assert uploads and uploads[0]["original_name"] == "clip.mp4"


def test_output_path_traversal_is_blocked(admin_client):
    assert admin_client.get("/output/../../config/system_config.json").status_code == 404
    assert admin_client.get("/output/%2e%2e%2fconfig%2fsystem_config.json").status_code == 404


def test_compact_stats_skips_db_summary_and_preserves_default(admin_client, client, app, monkeypatch):
    system = app.extensions["traffic"]["system"]
    system.db.log_violation("RED_LIGHT", lane_id="north", vehicle_class="car", confidence=0.88)

    default_resp = admin_client.get("/api/stats")
    assert default_resp.status_code == 200
    assert default_resp.headers["Cache-Control"] == "no-store"
    for key in ("window_hours", "violations", "signal_changes", "uploads", "violations_by_type", "average_lane_counts"):
        assert key in default_resp.json["db"]
    assert default_resp.json["db"]["violations"] == 1

    def fail_summary(*_args, **_kwargs):
        raise AssertionError("system.db.summary() must not be called in compact mode")

    monkeypatch.setattr(system.db, "summary", fail_summary)

    compact_resp = admin_client.get("/api/stats?compact=1")
    assert compact_resp.status_code == 200
    assert compact_resp.headers["Cache-Control"] == "no-store"
    assert compact_resp.json["db"]["violations"] == 1
    for key in ("vehicles_current_frame", "lane_counts", "density_levels", "signal", "detector", "worker"):
        assert key in compact_resp.json

    api_key_resp = client.get("/api/stats?compact=1", headers={"X-API-Key": "test-api-key"})
    assert api_key_resp.status_code == 200
    assert api_key_resp.json["db"]["violations"] == 1


def test_compact_violations_skips_snapshot_and_db_summary(admin_client, app, monkeypatch):
    system = app.extensions["traffic"]["system"]
    system.db.log_violation("FOOTPATH", lane_id="east", vehicle_class="motorcycle", confidence=0.92)

    default_resp = admin_client.get("/api/violations")
    assert default_resp.status_code == 200
    for key in ("helmet", "red_light", "footpath", "emergency", "emergency_status", "current", "recent", "totals"):
        assert key in default_resp.json
    assert len(default_resp.json["recent"]) == 1

    def fail_call(*_args, **_kwargs):
        raise AssertionError("must not be called in compact mode")

    monkeypatch.setattr(system, "snapshot", fail_call)
    monkeypatch.setattr(system.db, "summary", fail_call)

    compact_resp = admin_client.get("/api/violations?compact=1")
    assert compact_resp.status_code == 200
    assert compact_resp.headers["Cache-Control"] == "no-store"
    assert set(compact_resp.json.keys()) == {"recent"}
    assert len(compact_resp.json["recent"]) == 1
    assert compact_resp.json["recent"][0]["type"] == "FOOTPATH"


def test_audit_limit_parameter(admin_client, app):
    db = app.extensions["traffic"]["system"].db
    for idx in range(40):
        db.audit("admin", "admin", "test_event", f"entry-{idx}", "127.0.0.1")

    default_resp = admin_client.get("/api/audit")
    assert default_resp.status_code == 200
    assert len(default_resp.json["recent"]) >= 40

    limited = admin_client.get("/api/audit?limit=30")
    assert limited.status_code == 200
    assert len(limited.json["recent"]) == 30

    clamped_low = admin_client.get("/api/audit?limit=0")
    assert clamped_low.status_code == 200
    assert len(clamped_low.json["recent"]) == 1

    clamped_high = admin_client.get("/api/audit?limit=500")
    assert clamped_high.status_code == 200
    assert len(clamped_high.json["recent"]) <= 100

    invalid = admin_client.get("/api/audit?limit=not-a-number")
    assert invalid.status_code == 400
    assert "error" in invalid.json


def test_compact_endpoints_execute_fewer_sqlite_queries(admin_client, app, monkeypatch):
    db = app.extensions["traffic"]["system"].db
    original_connect = db._connect
    selects: list[str] = []

    def traced_connect():
        conn = original_connect()
        conn.set_trace_callback(
            lambda sql: selects.append(sql) if sql.lstrip().upper().startswith("SELECT") else None
        )
        return conn

    monkeypatch.setattr(db, "_connect", traced_connect)

    selects.clear()
    assert admin_client.get("/api/stats").status_code == 200
    default_stats_queries = len(selects)

    selects.clear()
    assert admin_client.get("/api/stats?compact=1").status_code == 200
    compact_stats_queries = len(selects)

    # Each session-authenticated request runs 1 SELECT against sessions in addition to endpoint queries.
    assert default_stats_queries == 6
    assert compact_stats_queries == 2

    selects.clear()
    assert admin_client.get("/api/violations").status_code == 200
    default_violations_queries = len(selects)

    selects.clear()
    assert admin_client.get("/api/violations?compact=1").status_code == 200
    compact_violations_queries = len(selects)

    assert default_violations_queries == 7
    assert compact_violations_queries == 2


def test_accessibility_attributes_on_templates(client, admin_client):
    login_html = client.get("/login").get_data(as_text=True)
    assert '<span class="brand-mark" aria-hidden="true">' in login_html

    index_html = admin_client.get("/").get_data(as_text=True)
    assert '<span class="brand-mark" aria-hidden="true">' in index_html
    assert '<span id="status-dot" class="dot" aria-hidden="true"></span>' in index_html
    for level in ("clear", "light", "moderate", "heavy", "congested"):
        assert f'<i class="swatch {level}" aria-hidden="true"></i>' in index_html

    upload_html = admin_client.get("/upload").get_data(as_text=True)
    assert '<span class="brand-mark" aria-hidden="true">' in upload_html
    assert '<span class="drop-icon" aria-hidden="true">' in upload_html
    assert 'id="progress-wrap"' in upload_html
    assert 'role="progressbar"' in upload_html
    assert 'aria-label="Video analysis progress"' in upload_html
    assert 'aria-valuemin="0"' in upload_html
    assert 'aria-valuemax="100"' in upload_html
    assert 'aria-valuenow="0"' in upload_html
    assert 'aria-valuetext="0%"' in upload_html
