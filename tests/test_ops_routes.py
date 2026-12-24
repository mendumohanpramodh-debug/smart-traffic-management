"""Tests for operational metadata and diagnostics routes (dashboard/ops_routes.py)."""

from __future__ import annotations

import platform

from dashboard.app import VERSION, create_app
from tests.conftest import login


def test_api_version_public_and_expected_fields(client, monkeypatch):
    monkeypatch.delenv("APP_GIT_SHA", raising=False)

    response = client.get("/api/version")
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    assert response.headers["X-Content-Type-Options"] == "nosniff"

    payload = response.get_json()
    assert payload["app"] == "Smart Traffic Management"
    assert payload["version"] == VERSION
    assert payload["python_version"] == platform.python_version()
    assert isinstance(payload["uptime_seconds"], (int, float))
    assert payload["uptime_seconds"] >= 0
    assert payload["worker_mode"] == "disabled"
    assert payload["git_sha"] is None


def test_api_version_includes_git_sha_and_worker_mode(client, app, monkeypatch):
    monkeypatch.setenv("APP_GIT_SHA", "deadbeef1234")
    app.extensions["traffic"]["worker_enabled"] = True

    response = client.get("/api/version")
    assert response.status_code == 200

    payload = response.get_json()
    assert payload["git_sha"] == "deadbeef1234"
    assert payload["worker_mode"] == "enabled"


def test_api_system_status_requires_authentication(client):
    response = client.get("/api/system/status")
    assert response.status_code in (401, 302)
    if response.status_code == 401:
        assert response.get_json()["error"] == "authentication required"


def test_api_system_status_authenticated_session_and_api_key(admin_client, client, app):
    expected_lanes = len(app.extensions["traffic"]["system"].signal_controller.lanes)

    session_resp = admin_client.get("/api/system/status")
    assert session_resp.status_code == 200
    assert session_resp.headers["Cache-Control"] == "no-store"

    data = session_resp.get_json()
    assert data["status"] == "ok"
    assert isinstance(data["uptime_seconds"], (int, float))
    assert data["uptime_seconds"] >= 0
    assert data["database"] == {"reachable": True, "integrity_ok": True}
    assert data["worker"] == {"state": "stopped", "running": False, "mode": "disabled"}
    assert data["active_lanes_count"] == expected_lanes
    assert "camera_source" in data

    api_key_resp = client.get("/api/system/status", headers={"X-API-Key": "test-api-key"})
    assert api_key_resp.status_code == 200
    assert api_key_resp.get_json()["database"] == {"reachable": True, "integrity_ok": True}


def test_api_system_status_redacts_camera_credentials(config_file, monkeypatch):
    secret = "OPS_SECRET_TOKEN_98765"
    raw_rtsp = f"rtsp://camadmin:{secret}@10.0.0.15:554/stream1"

    monkeypatch.setenv("TRAFFIC_ADMIN_USER", "admin")
    monkeypatch.setenv("TRAFFIC_ADMIN_PASSWORD", "ChangeMe!123")
    monkeypatch.setenv("TRAFFIC_CAMERA_SOURCE", raw_rtsp)
    monkeypatch.delenv("TRAFFIC_DISABLE_WORKER", raising=False)

    application = create_app(config_path=str(config_file), start_worker=False)
    application.config.update(TESTING=True)
    try:
        test_client = application.test_client()
        login(test_client)

        response = test_client.get("/api/system/status")
        assert response.status_code == 200
        payload = response.get_json()
        assert secret not in str(payload["camera_source"])
        assert payload["camera_source"] == "rtsp://camadmin:***@10.0.0.15:554/stream1"
    finally:
        application.extensions["traffic"]["worker"].stop()


def test_api_system_status_reflects_running_worker_and_db_degraded(admin_client, app, monkeypatch):
    worker = app.extensions["traffic"]["worker"]
    db = app.extensions["traffic"]["system"].db

    monkeypatch.setattr(worker, "running", True)
    app.extensions["traffic"]["worker_enabled"] = True
    monkeypatch.setattr(db, "ping", lambda: False)

    response = admin_client.get("/api/system/status")
    assert response.status_code == 200
    payload = response.get_json()
    assert payload["status"] == "degraded"
    assert payload["database"] == {"reachable": False, "integrity_ok": False}
    assert payload["worker"] == {"state": "running", "running": True, "mode": "enabled"}
