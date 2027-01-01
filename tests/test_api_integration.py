"""Comprehensive Flask API integration test suite.

Exercises authentication, session lifecycle, X-API-Key auth, CSRF protection,
read endpoint schemas and security headers, signal override validation, and
HTTP 404/405 error handling against ``create_app(..., start_worker=False)``
with isolated temporary SQLite databases and no YOLO model weight requirement.
"""

from __future__ import annotations

import io
import json
import re
from pathlib import Path

import pytest

from core.security import hash_password
from dashboard.app import create_app
from tests.conftest import base_config, login, page_csrf

# ---------------------------------------------------------------------------
# Helpers & isolated fixtures
# ---------------------------------------------------------------------------


def _build_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, subdir: str = "app"):
    """Create a Flask app instance backed by an isolated temporary SQLite DB."""
    root = tmp_path / subdir
    root.mkdir(parents=True, exist_ok=True)
    cfg = base_config(root)
    cfg_path = root / "config.json"
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")

    monkeypatch.setenv("TRAFFIC_ADMIN_USER", "admin")
    monkeypatch.setenv("TRAFFIC_ADMIN_PASSWORD", "ChangeMe!123")
    monkeypatch.delenv("TRAFFIC_DISABLE_WORKER", raising=False)

    application = create_app(config_path=str(cfg_path), start_worker=False)
    application.config.update(TESTING=True)
    return application


def _login_csrf(client) -> str:
    html = client.get("/login").get_data(as_text=True)
    match = re.search(r'name="csrf_token" value="([^"]+)"', html)
    assert match, "login page is missing hidden csrf_token field"
    return match.group(1)


def _assert_security_headers(response, *, expect_no_store: bool = False) -> None:
    assert response.headers.get("X-Content-Type-Options") == "nosniff"
    assert response.headers.get("X-Frame-Options") == "DENY"
    assert response.headers.get("Referrer-Policy") == "no-referrer"
    assert response.headers.get("Permissions-Policy") == "geolocation=(), microphone=(), camera=()"
    csp = response.headers.get("Content-Security-Policy", "")
    assert "default-src 'self'" in csp
    assert "frame-ancestors 'none'" in csp
    if expect_no_store:
        assert response.headers.get("Cache-Control") == "no-store"


@pytest.fixture
def integration_app(tmp_path, monkeypatch):
    application = _build_app(tmp_path, monkeypatch)
    yield application
    application.extensions["traffic"]["worker"].stop()


@pytest.fixture
def anon_client(integration_app):
    return integration_app.test_client()


@pytest.fixture
def authed_admin(integration_app):
    c = integration_app.test_client()
    return login(c, "admin", "ChangeMe!123")


@pytest.fixture
def authed_operator(integration_app):
    integration_app.extensions["traffic"]["system"].db.create_user(
        "operator_user", hash_password("OperatorPass!123"), "operator"
    )
    c = integration_app.test_client()
    return login(c, "operator_user", "OperatorPass!123")


@pytest.fixture
def authed_viewer(integration_app):
    integration_app.extensions["traffic"]["system"].db.create_user(
        "viewer_user", hash_password("ViewerPass!123"), "viewer"
    )
    c = integration_app.test_client()
    return login(c, "viewer_user", "ViewerPass!123")


# ---------------------------------------------------------------------------
# 1. Database isolation
# ---------------------------------------------------------------------------


def test_isolated_sqlite_databases_do_not_share_state(tmp_path, monkeypatch):
    app_a = _build_app(tmp_path, monkeypatch, subdir="instance_a")
    app_b = _build_app(tmp_path, monkeypatch, subdir="instance_b")
    try:
        db_a = app_a.extensions["traffic"]["system"].db
        db_b = app_b.extensions["traffic"]["system"].db
        assert db_a.path != db_b.path

        db_a.log_violation("RED_LIGHT", lane_id="north", vehicle_class="car", confidence=0.91)
        client_a = app_a.test_client()
        client_b = app_b.test_client()

        resp_a = client_a.get("/api/violations", headers={"X-API-Key": "test-api-key"})
        resp_b = client_b.get("/api/violations", headers={"X-API-Key": "test-api-key"})

        assert resp_a.status_code == 200
        assert resp_b.status_code == 200
        assert len(resp_a.get_json()["recent"]) == 1
        assert len(resp_b.get_json()["recent"]) == 0
    finally:
        app_a.extensions["traffic"]["worker"].stop()
        app_b.extensions["traffic"]["worker"].stop()


# ---------------------------------------------------------------------------
# 2. Full authentication flow
# ---------------------------------------------------------------------------


def test_unauthenticated_html_and_media_routes_redirect_to_login(anon_client):
    for path in ("/", "/upload", "/stream", "/snapshot.jpg"):
        resp = anon_client.get(path)
        assert resp.status_code == 302, f"expected 302 for {path}"
        assert "/login" in resp.headers["Location"]
        _assert_security_headers(resp)


def test_unauthenticated_api_endpoints_return_401(anon_client):
    endpoints = [
        ("GET", "/api/status"),
        ("GET", "/api/stats"),
        ("GET", "/api/violations"),
        ("GET", "/api/signals"),
        ("GET", "/api/audit"),
        ("GET", "/api/users"),
        ("GET", "/api/jobs/some-job-id"),
        ("GET", "/metrics"),
        ("POST", "/api/override"),
        ("POST", "/api/override/clear"),
        ("POST", "/api/users"),
        ("POST", "/api/purge"),
    ]
    for method, path in endpoints:
        resp = anon_client.open(path, method=method)
        assert resp.status_code == 401, f"expected 401 for {method} {path}"
        assert resp.get_json() == {"error": "authentication required"}
        _assert_security_headers(resp, expect_no_store=path.startswith("/api/"))


def test_login_with_invalid_credentials_returns_401(anon_client, integration_app):
    token = _login_csrf(anon_client)
    bad_credentials = [
        ("admin", "WrongPassword!999"),
        ("nonexistent", "ChangeMe!123"),
        ("", ""),
        ("admin", ""),
    ]
    for username, password in bad_credentials:
        resp = anon_client.post(
            "/login",
            data={"username": username, "password": password, "csrf_token": token},
        )
        assert resp.status_code == 401
        assert "Invalid username or password" in resp.get_data(as_text=True)
        _assert_security_headers(resp)
        assert anon_client.get("/api/status").status_code == 401

    recent_audit = integration_app.extensions["traffic"]["system"].db.recent_audit(1)
    assert recent_audit and recent_audit[0]["action"] == "login_failed"


def test_login_rejects_deactivated_user(integration_app):
    db = integration_app.extensions["traffic"]["system"].db
    db.create_user("inactive_op", hash_password("InactivePass!123"), "operator")
    assert db.set_user_active("inactive_op", False) is True

    c = integration_app.test_client()
    token = _login_csrf(c)
    resp = c.post(
        "/login",
        data={"username": "inactive_op", "password": "InactivePass!123", "csrf_token": token},
    )
    assert resp.status_code == 401
    assert c.get("/api/status").status_code == 401


def test_full_login_session_persistence_and_logout_invalidation(integration_app):
    c = integration_app.test_client()
    token = _login_csrf(c)

    # Login with valid credentials + safe next redirect
    login_resp = c.post(
        "/login?next=/upload",
        data={"username": "admin", "password": "ChangeMe!123", "csrf_token": token},
    )
    assert login_resp.status_code == 302
    assert login_resp.headers["Location"].endswith("/upload")
    set_cookie = login_resp.headers.get("Set-Cookie", "")
    assert "HttpOnly" in set_cookie

    # Session persists across multiple requests
    assert c.get("/").status_code == 200
    assert c.get("/api/status").status_code == 200
    assert c.get("/api/stats").status_code == 200

    # Capture session cookie prior to logout for replay verification
    captured_cookie = c.get_cookie("session")
    assert captured_cookie is not None

    # Logout invalidates the session
    csrf = page_csrf(c)
    logout_resp = c.post("/logout", data={"csrf_token": csrf})
    assert logout_resp.status_code == 302
    assert "/login" in logout_resp.headers["Location"]

    # Subsequent requests on same client are rejected
    assert c.get("/api/status").status_code == 401
    root_after_logout = c.get("/")
    assert root_after_logout.status_code == 302
    assert "/login" in root_after_logout.headers["Location"]

    # Replaying the captured pre-logout session cookie also fails
    replay = integration_app.test_client()
    replay.set_cookie("session", captured_cookie.value)
    assert replay.get("/api/status").status_code == 401


def test_login_ignores_unsafe_next_redirect(integration_app):
    for unsafe_next in ("//evil.example/phish", "https://evil.example/phish"):
        c = integration_app.test_client()
        token = _login_csrf(c)
        resp = c.post(
            f"/login?next={unsafe_next}",
            data={"username": "admin", "password": "ChangeMe!123", "csrf_token": token},
        )
        assert resp.status_code == 302
        assert resp.headers["Location"].endswith("/")


def test_api_key_auth_grants_access_to_api_auth_endpoints(anon_client):
    for path in ("/api/status", "/api/stats", "/api/violations", "/api/signals", "/metrics"):
        assert anon_client.get(path).status_code == 401
        assert anon_client.get(path, headers={"X-API-Key": "invalid-key"}).status_code == 401
        assert anon_client.get(path, headers={"X-API-Key": ""}).status_code == 401

        resp = anon_client.get(path, headers={"X-API-Key": "test-api-key"})
        assert resp.status_code == 200, f"expected 200 for {path} with valid X-API-Key"
        _assert_security_headers(resp, expect_no_store=path.startswith("/api/"))


def test_api_key_alone_cannot_access_session_role_endpoints(anon_client):
    endpoints = [
        ("GET", "/api/audit"),
        ("GET", "/api/users"),
        ("POST", "/api/override"),
        ("POST", "/api/override/clear"),
        ("POST", "/api/purge"),
    ]
    for method, path in endpoints:
        resp = anon_client.open(path, method=method, headers={"X-API-Key": "test-api-key"})
        assert resp.status_code == 401, f"expected 401 for {method} {path}"
        assert resp.get_json() == {"error": "authentication required"}


# ---------------------------------------------------------------------------
# 3. CSRF protection on state-changing POST endpoints
# ---------------------------------------------------------------------------


def test_login_rejects_missing_and_invalid_csrf(anon_client):
    anon_client.get("/login")

    missing = anon_client.post("/login", data={"username": "admin", "password": "ChangeMe!123"})
    assert missing.status_code == 403

    invalid = anon_client.post(
        "/login",
        data={"username": "admin", "password": "ChangeMe!123", "csrf_token": "tampered-token"},
    )
    assert invalid.status_code == 403


def test_state_changing_post_endpoints_reject_missing_and_invalid_csrf(authed_admin):
    # Ensure a CSRF token exists in the session first
    page_csrf(authed_admin)

    cases = [
        ("/api/override", lambda: {"json": {"lane": "north", "duration": 15}}),
        ("/api/override/clear", lambda: {"json": {}}),
        (
            "/api/users",
            lambda: {"json": {"username": "csrf_test_u", "password": "ValidPassword!123", "role": "viewer"}},
        ),
        ("/api/purge", lambda: {"json": {"days": 90}}),
        (
            "/account/password",
            lambda: {
                "data": {
                    "current_password": "ChangeMe!123",
                    "new_password": "NewPassword!456",
                    "confirm_password": "NewPassword!456",
                }
            },
        ),
        ("/logout", lambda: {"data": {}}),
        (
            "/upload",
            lambda: {
                "data": {"video": (io.BytesIO(b"dummy"), "clip.mp4")},
                "content_type": "multipart/form-data",
            },
        ),
    ]

    for path, make_kwargs in cases:
        missing = authed_admin.post(path, **make_kwargs())
        assert missing.status_code == 403, f"expected 403 without CSRF on {path}"
        assert missing.get_json() == {"error": "invalid or missing CSRF token"}
        _assert_security_headers(missing, expect_no_store=path.startswith("/api/"))

        tampered = authed_admin.post(path, headers={"X-CSRF-Token": "invalid.csrf.token"}, **make_kwargs())
        assert tampered.status_code == 403, f"expected 403 with invalid CSRF on {path}"
        assert tampered.get_json() == {"error": "invalid or missing CSRF token"}


def test_cross_session_csrf_token_is_rejected(integration_app):
    client_a = integration_app.test_client()
    client_b = integration_app.test_client()
    login(client_a, "admin", "ChangeMe!123")
    login(client_b, "admin", "ChangeMe!123")

    token_a = page_csrf(client_a)
    page_csrf(client_b)

    resp = client_b.post(
        "/api/override",
        json={"lane": "north", "duration": 15},
        headers={"X-CSRF-Token": token_a},
    )
    assert resp.status_code == 403
    assert resp.get_json() == {"error": "invalid or missing CSRF token"}


def test_password_change_succeeds_with_valid_csrf_and_rejects_short_password(authed_admin, integration_app):
    token = page_csrf(authed_admin)

    short_resp = authed_admin.post(
        "/account/password",
        data={
            "current_password": "ChangeMe!123",
            "new_password": "short",
            "confirm_password": "short",
            "csrf_token": token,
        },
    )
    assert short_resp.status_code == 302
    assert "password=invalid" in short_resp.headers["Location"]

    ok_resp = authed_admin.post(
        "/account/password",
        data={
            "current_password": "ChangeMe!123",
            "new_password": "RotatedAdmin!987",
            "confirm_password": "RotatedAdmin!987",
            "csrf_token": token,
        },
    )
    assert ok_resp.status_code == 302
    assert "password=changed" in ok_resp.headers["Location"]

    store = integration_app.extensions["traffic"]["users"]
    assert store.authenticate("admin", "ChangeMe!123") is None
    assert store.authenticate("admin", "RotatedAdmin!987") == {"username": "admin", "role": "admin"}


def test_purge_endpoint_succeeds_with_valid_csrf_and_validates_days(authed_admin):
    token = page_csrf(authed_admin)

    bad = authed_admin.post("/api/purge", json={"days": "not-an-int"}, headers={"X-CSRF-Token": token})
    assert bad.status_code == 400
    assert "error" in bad.get_json()

    ok = authed_admin.post("/api/purge", json={"days": 30}, headers={"X-CSRF-Token": token})
    assert ok.status_code == 200
    payload = ok.get_json()
    assert payload["status"] == "ok"
    assert payload["days"] == 30
    assert isinstance(payload["removed"], int)


# ---------------------------------------------------------------------------
# 4. Read endpoints: schemas, status codes, and security headers
# ---------------------------------------------------------------------------


def test_healthz_and_readyz_schemas_and_headers(anon_client, integration_app):
    health = anon_client.get("/healthz")
    assert health.status_code == 200
    health_json = health.get_json()
    assert health_json["status"] == "ok"
    assert isinstance(health_json["version"], str) and health_json["version"]
    _assert_security_headers(health)

    detector_ok = integration_app.extensions["traffic"]["system"].density_detector.available
    ready = anon_client.get("/readyz")
    assert ready.status_code == (200 if detector_ok else 503)
    ready_json = ready.get_json()
    assert set(ready_json.keys()) == {"status", "detector", "worker", "database"}
    assert ready_json["status"] == ("ready" if detector_ok else "not_ready")
    assert ready_json["detector"] is detector_ok
    assert ready_json["worker"] is True
    assert ready_json["database"] is True
    _assert_security_headers(ready)


def test_api_status_schema_and_headers(authed_viewer):
    resp = authed_viewer.get("/api/status")
    assert resp.status_code == 200
    _assert_security_headers(resp, expect_no_store=True)

    data = resp.get_json()
    assert set(data.keys()) == {"status", "version", "worker", "detector", "signals", "stats"}
    assert data["status"] == "idle"
    assert isinstance(data["version"], str)
    assert isinstance(data["worker"], dict)
    assert isinstance(data["detector"], dict)
    assert isinstance(data["signals"], dict)
    assert "signals" in data["signals"]
    assert isinstance(data["stats"], dict)


def test_api_stats_and_db_summary_schema_and_headers(authed_viewer, integration_app):
    db = integration_app.extensions["traffic"]["system"].db
    db.log_violation("RED_LIGHT", lane_id="north", vehicle_class="car", confidence=0.92)
    db.log_signal_event("north", "GREEN", previous_state="RED", reason="adaptive", duration=25.0)
    db.log_lane_metrics({"north": 6, "south": 2}, {"north": "moderate", "south": "light"})

    resp = authed_viewer.get("/api/stats")
    assert resp.status_code == 200
    _assert_security_headers(resp, expect_no_store=True)

    data = resp.get_json()
    expected_keys = {
        "vehicles_current_frame",
        "vehicles_total",
        "vehicles_detected_total",
        "lane_counts",
        "density_levels",
        "signal",
        "phase",
        "green_lane",
        "emergency",
        "fps",
        "violations",
        "signal_changes",
        "detector",
        "worker",
        "db",
        "updated_at",
    }
    assert expected_keys.issubset(data.keys())
    assert isinstance(data["signal"], dict)
    assert isinstance(data["emergency"], bool)

    db_summary = data["db"]
    assert set(db_summary.keys()) == {
        "window_hours",
        "violations",
        "signal_changes",
        "uploads",
        "violations_by_type",
        "average_lane_counts",
    }
    assert db_summary["window_hours"] == 24
    assert db_summary["violations"] == 1
    assert db_summary["signal_changes"] == 1
    assert db_summary["violations_by_type"] == {"RED_LIGHT": 1}
    assert db_summary["average_lane_counts"]["north"] == 6.0

    # Compact variant
    compact = authed_viewer.get("/api/stats?compact=1")
    assert compact.status_code == 200
    _assert_security_headers(compact, expect_no_store=True)
    assert compact.get_json()["db"] == {"window_hours": 24, "violations": 1}


def test_api_violations_schema_and_headers(authed_viewer, integration_app):
    db = integration_app.extensions["traffic"]["system"].db
    db.log_violation("FOOTPATH", lane_id="east", vehicle_class="motorcycle", confidence=0.87)

    resp = authed_viewer.get("/api/violations")
    assert resp.status_code == 200
    _assert_security_headers(resp, expect_no_store=True)

    data = resp.get_json()
    assert set(data.keys()) == {
        "helmet",
        "red_light",
        "footpath",
        "emergency",
        "emergency_status",
        "current",
        "recent",
        "total",
        "limit",
        "offset",
        "totals",
    }
    assert data["total"] == 1
    assert data["offset"] == 0
    assert isinstance(data["limit"], int) and data["limit"] >= 1
    assert isinstance(data["recent"], list) and len(data["recent"]) == 1
    entry = data["recent"][0]
    assert set(entry.keys()) == {
        "id",
        "ts",
        "camera_id",
        "lane_id",
        "type",
        "vehicle_class",
        "confidence",
        "snapshot",
        "snapshot_url",
        "status",
        "reviewed_by",
        "reviewed_at",
        "notes",
    }
    assert entry["type"] == "FOOTPATH"
    assert entry["lane_id"] == "east"
    assert entry["vehicle_class"] == "motorcycle"
    assert entry["confidence"] == pytest.approx(0.87)
    assert data["totals"]["violations"] == 1

    compact = authed_viewer.get("/api/violations?compact=1")
    assert compact.status_code == 200
    _assert_security_headers(compact, expect_no_store=True)
    assert set(compact.get_json().keys()) == {"recent"}
    assert len(compact.get_json()["recent"]) == 1


def test_api_signals_events_schema_and_headers(authed_viewer, integration_app):
    db = integration_app.extensions["traffic"]["system"].db
    db.log_signal_event("south", "GREEN", previous_state="RED", reason="manual", duration=20.0)

    resp = authed_viewer.get("/api/signals")
    assert resp.status_code == 200
    _assert_security_headers(resp, expect_no_store=True)

    data = resp.get_json()
    assert set(data.keys()) == {"signals", "recent"}
    assert isinstance(data["signals"], dict)
    assert "signals" in data["signals"]
    assert isinstance(data["recent"], list) and len(data["recent"]) == 1

    event = data["recent"][0]
    assert set(event.keys()) == {"id", "ts", "lane_id", "previous_state", "new_state", "reason", "duration"}
    assert event["lane_id"] == "south"
    assert event["previous_state"] == "RED"
    assert event["new_state"] == "GREEN"
    assert event["reason"] == "manual"
    assert event["duration"] == pytest.approx(20.0)


def test_admin_only_read_endpoints_enforce_rbac_and_schema(authed_admin, authed_operator, authed_viewer):
    for path in ("/api/audit", "/api/users"):
        assert authed_viewer.get(path).status_code == 403
        assert authed_operator.get(path).status_code == 403

        resp = authed_admin.get(path)
        assert resp.status_code == 200
        _assert_security_headers(resp, expect_no_store=True)

    audit_data = authed_admin.get("/api/audit?limit=5").get_json()
    assert "recent" in audit_data and isinstance(audit_data["recent"], list)
    assert len(audit_data["recent"]) <= 5

    users_data = authed_admin.get("/api/users").get_json()
    assert "users" in users_data and isinstance(users_data["users"], list)
    assert any(u["username"] == "admin" for u in users_data["users"])


# ---------------------------------------------------------------------------
# 5. Signal override endpoint validation
# ---------------------------------------------------------------------------


def test_signal_override_accepts_every_valid_lane(authed_operator, integration_app):
    token = page_csrf(authed_operator)
    for lane in ("north", "east", "south", "west"):
        resp = authed_operator.post(
            "/api/override",
            json={"lane": lane, "duration": 20, "reason": "integration-check"},
            headers={"X-CSRF-Token": token},
        )
        assert resp.status_code == 200
        _assert_security_headers(resp, expect_no_store=True)

        data = resp.get_json()
        assert data["status"] == "ok"
        assert data["lane"] == lane
        assert data["duration"] == pytest.approx(20.0)
        assert data["signals"]["signals"][lane]["state"] == "GREEN"

        recent_audit = integration_app.extensions["traffic"]["system"].db.recent_audit(1)
        assert recent_audit and recent_audit[0]["action"] == "signal_override"
        assert lane in recent_audit[0]["detail"]


def test_signal_override_default_and_clamped_durations(authed_operator):
    token = page_csrf(authed_operator)

    default_resp = authed_operator.post(
        "/api/override",
        json={"lane": "north"},
        headers={"X-CSRF-Token": token},
    )
    assert default_resp.status_code == 200
    assert default_resp.get_json()["duration"] == pytest.approx(30.0)

    low_resp = authed_operator.post(
        "/api/override",
        json={"lane": "north", "duration": 1},
        headers={"X-CSRF-Token": token},
    )
    assert low_resp.status_code == 200
    assert low_resp.get_json()["duration"] == pytest.approx(5.0)

    high_resp = authed_operator.post(
        "/api/override",
        json={"lane": "north", "duration": 9999},
        headers={"X-CSRF-Token": token},
    )
    assert high_resp.status_code == 200
    assert high_resp.get_json()["duration"] == pytest.approx(300.0)

    clear_resp = authed_operator.post(
        "/api/override/clear",
        json={},
        headers={"X-CSRF-Token": token},
    )
    assert clear_resp.status_code == 200
    assert clear_resp.get_json()["status"] == "ok"
    assert clear_resp.get_json()["signals"]["emergency"] is False


def test_signal_override_rejects_invalid_lane_and_duration(authed_operator):
    token = page_csrf(authed_operator)

    for bad_lane in ("northwest", "", None, 123):
        resp = authed_operator.post(
            "/api/override",
            json={"lane": bad_lane, "duration": 15},
            headers={"X-CSRF-Token": token},
        )
        assert resp.status_code == 400
        _assert_security_headers(resp, expect_no_store=True)
        data = resp.get_json()
        assert "error" in data
        assert isinstance(data.get("lanes"), list) and "north" in data["lanes"]

    for bad_duration in ("not-a-number", None, "10s"):
        resp = authed_operator.post(
            "/api/override",
            json={"lane": "north", "duration": bad_duration},
            headers={"X-CSRF-Token": token},
        )
        assert resp.status_code == 400
        assert resp.get_json() == {"error": "duration must be a number"}


def test_signal_override_rejects_missing_body_and_malformed_json(authed_operator):
    token = page_csrf(authed_operator)

    missing_body = authed_operator.post(
        "/api/override",
        headers={"X-CSRF-Token": token},
    )
    assert missing_body.status_code == 400
    assert "error" in missing_body.get_json()
    assert "lanes" in missing_body.get_json()

    malformed_json = authed_operator.post(
        "/api/override",
        data="{not valid json",
        content_type="application/json",
        headers={"X-CSRF-Token": token},
    )
    assert malformed_json.status_code == 400
    assert "error" in malformed_json.get_json()
    assert "lanes" in malformed_json.get_json()


def test_signal_override_rejects_viewer_role(authed_viewer):
    token = page_csrf(authed_viewer)
    resp = authed_viewer.post(
        "/api/override",
        json={"lane": "north", "duration": 15},
        headers={"X-CSRF-Token": token},
    )
    assert resp.status_code == 403
    assert resp.get_json() == {"error": "insufficient role", "required": "operator"}


# ---------------------------------------------------------------------------
# 6. Method-not-allowed (405) and not-found (404) handling
# ---------------------------------------------------------------------------


def test_method_not_allowed_returns_405_with_allow_and_security_headers(authed_admin):
    disallowed = [
        ("POST", "/healthz"),
        ("DELETE", "/healthz"),
        ("POST", "/readyz"),
        ("POST", "/api/status"),
        ("DELETE", "/api/stats"),
        ("PUT", "/api/violations"),
        ("PATCH", "/api/signals"),
        ("POST", "/api/audit"),
        ("GET", "/api/override"),
        ("GET", "/api/override/clear"),
        ("GET", "/api/purge"),
        ("GET", "/logout"),
        ("GET", "/account/password"),
    ]
    for method, path in disallowed:
        resp = authed_admin.open(path, method=method)
        assert resp.status_code == 405, f"expected 405 for {method} {path}"
        assert resp.headers.get("Allow")
        _assert_security_headers(resp, expect_no_store=path.startswith("/api/"))


def test_not_found_handling_for_api_html_jobs_and_snapshot(anon_client, authed_admin):
    # Unknown API route -> 404 JSON + no-store + security headers
    api_404 = anon_client.get("/api/does-not-exist")
    assert api_404.status_code == 404
    assert api_404.get_json() == {"error": "not found"}
    _assert_security_headers(api_404, expect_no_store=True)

    api_post_404 = anon_client.post("/api/does-not-exist", json={})
    assert api_post_404.status_code == 404
    assert api_post_404.get_json() == {"error": "not found"}

    # Unknown non-API route -> 404 HTML + security headers
    page_404 = anon_client.get("/no-such-page")
    assert page_404.status_code == 404
    assert "text/html" in page_404.content_type
    _assert_security_headers(page_404)

    # Unknown job ID -> 404 JSON
    job_404 = authed_admin.get("/api/jobs/nonexistent-job-id")
    assert job_404.status_code == 404
    assert job_404.get_json() == {"error": "job not found"}
    _assert_security_headers(job_404, expect_no_store=True)

    # Missing snapshot before any frame is published -> 404
    snap_404 = authed_admin.get("/snapshot.jpg")
    assert snap_404.status_code == 404
    _assert_security_headers(snap_404)
