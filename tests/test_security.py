from __future__ import annotations

import re
from urllib.parse import urlsplit

import pytest
from flask import session

from core.db import Database
from core.security import (
    RateLimiter,
    UserStore,
    current_user,
    generate_csrf,
    hash_password,
    role_allows,
    validate_csrf,
    verify_password,
)
from dashboard.app import _safe_next
from tests.conftest import login, page_csrf


def test_password_hash_roundtrip():
    digest = hash_password("correct horse battery staple")
    assert digest != "correct horse battery staple"
    assert verify_password(digest, "correct horse battery staple")
    assert not verify_password(digest, "wrong password")
    assert not verify_password("garbage", "anything")


def test_role_hierarchy():
    assert role_allows("admin", "viewer")
    assert role_allows("admin", "operator")
    assert role_allows("operator", "viewer")
    assert not role_allows("viewer", "operator")
    assert not role_allows(None, "viewer")
    assert role_allows("viewer", None)


def test_rate_limiter_window():
    limiter = RateLimiter()
    for _ in range(3):
        assert limiter.allow("ip", limit=3, window_seconds=60)
    assert not limiter.allow("ip", limit=3, window_seconds=60)
    limiter.reset("ip")
    assert limiter.allow("ip", limit=3, window_seconds=60)


def test_rate_limiter_evicts_expired_keys_and_respects_distinct_windows(monkeypatch):
    import core.security as security_mod

    clock = [1000.0]
    monkeypatch.setattr(security_mod.time, "monotonic", lambda: clock[0])

    limiter = RateLimiter(sweep_interval=60.0, max_entries=100)
    assert limiter.allow("upload:10.0.0.1", limit=10, window_seconds=3600)
    clock[0] = 1010.0
    assert limiter.allow("login:10.0.0.1", limit=5, window_seconds=300)

    # After 305s, login:10.0.0.1 is expired while upload:10.0.0.1 (3600s) is still active.
    clock[0] = 1315.0
    assert limiter.allow("login:10.0.0.2", limit=5, window_seconds=300)
    assert "login:10.0.0.1" not in limiter._hits
    assert "login:10.0.0.1" not in limiter._expires
    assert "upload:10.0.0.1" in limiter._hits
    assert "upload:10.0.0.1" in limiter._expires

    # After 3600s, upload:10.0.0.1 is also swept.
    clock[0] = 4600.0
    assert limiter.allow("login:10.0.0.3", limit=5, window_seconds=300)
    assert set(limiter._hits.keys()) == {"login:10.0.0.3"}
    assert set(limiter._expires.keys()) == {"login:10.0.0.3"}

    # reset() clears both maps.
    limiter.reset("login:10.0.0.3")
    assert limiter._hits == {}
    assert limiter._expires == {}


def test_rate_limiter_enforces_max_entries_ceiling(monkeypatch):
    import core.security as security_mod

    clock = [2000.0]
    monkeypatch.setattr(security_mod.time, "monotonic", lambda: clock[0])

    limiter = RateLimiter(sweep_interval=60.0, max_entries=5)
    for i in range(10):
        assert limiter.allow(f"login:10.0.0.{i}", limit=5, window_seconds=300)

    assert len(limiter._hits) == 5
    assert len(limiter._expires) == 5
    assert set(limiter._hits.keys()) == {f"login:10.0.0.{i}" for i in range(5, 10)}


def test_rate_limiter_thread_safe_under_concurrent_allow():
    import threading

    limiter = RateLimiter(sweep_interval=1.0, max_entries=200)
    workers = 8
    per_worker = 20
    limit = 50
    barrier = threading.Barrier(workers)
    allowed_counts = [0] * workers
    errors: list[Exception] = []

    def worker(idx: int) -> None:
        try:
            barrier.wait()
            count = 0
            for i in range(per_worker):
                if limiter.allow("shared:ip", limit=limit, window_seconds=60):
                    count += 1
                limiter.allow(f"unique:{idx}:{i}", limit=5, window_seconds=60)
            allowed_counts[idx] = count
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(workers)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors
    assert sum(allowed_counts) == limit
    assert len(limiter._hits) <= 200
    assert set(limiter._hits.keys()) == set(limiter._expires.keys())


def test_csrf_token_roundtrip(app):
    with app.test_request_context("/"):
        token = generate_csrf()
        assert validate_csrf(token)
        assert not validate_csrf("tampered")
        assert not validate_csrf(None)


def test_user_store_authenticates_and_respects_active_flag(system):
    store = UserStore(system.db, bootstrap_user="root", bootstrap_password="ChangeMe!123")
    assert store.authenticate("root", "ChangeMe!123") == {"username": "root", "role": "admin"}
    assert store.authenticate("root", "wrong") is None

    system.db.create_user("viewer1", hash_password("ViewerPass!123"), "viewer")
    assert store.authenticate("viewer1", "ViewerPass!123")["role"] == "viewer"
    assert system.db.set_user_active("viewer1", False)
    assert store.authenticate("viewer1", "ViewerPass!123") is None
    assert store.change_password("viewer1", "AnotherPass!123")
    system.db.set_user_active("viewer1", True)
    assert store.authenticate("viewer1", "AnotherPass!123") is not None


def test_user_store_authenticate_runs_constant_work_on_all_failure_paths(system, monkeypatch):
    import core.security as security_mod

    store = UserStore(system.db, bootstrap_user="root", bootstrap_password="ChangeMe!123")
    active_hash = hash_password("ActivePass!123")
    inactive_hash = hash_password("InactivePass!123")
    system.db.create_user("active_user", active_hash, "viewer")
    system.db.create_user("inactive_user", inactive_hash, "viewer")
    assert system.db.set_user_active("inactive_user", False) is True

    # Dummy hash must use the same algorithm and iteration count as hash_password.
    assert security_mod._DUMMY_PASSWORD_HASH.startswith("pbkdf2:sha256:600000$")

    calls: list[tuple[str, str]] = []
    real_verify = security_mod.verify_password

    def spy_verify(password_hash: str, password: str) -> bool:
        calls.append((password_hash, password))
        return real_verify(password_hash, password)

    monkeypatch.setattr(security_mod, "verify_password", spy_verify)

    # 1. Non-existent user
    assert store.authenticate("missing_user", "AnyPass!123") is None
    assert calls == [(security_mod._DUMMY_PASSWORD_HASH, "AnyPass!123")]

    # 2. Inactive user (even when supplying the real stored password)
    calls.clear()
    assert store.authenticate("inactive_user", "InactivePass!123") is None
    assert calls == [(security_mod._DUMMY_PASSWORD_HASH, "InactivePass!123")]

    # 3. Active user with wrong password
    calls.clear()
    assert store.authenticate("active_user", "WrongPass!123") is None
    assert calls == [(active_hash, "WrongPass!123")]

    # 4. Active user with valid password still succeeds
    calls.clear()
    assert store.authenticate("active_user", "ActivePass!123") == {
        "username": "active_user",
        "role": "viewer",
    }
    assert calls == [(active_hash, "ActivePass!123")]


def test_user_store_authenticate_rejects_missing_or_inactive_even_if_verify_succeeds(
    system, monkeypatch
):
    import core.security as security_mod

    store = UserStore(system.db, bootstrap_user="root", bootstrap_password="ChangeMe!123")
    system.db.create_user("inactive_user", hash_password("InactivePass!123"), "viewer")
    assert system.db.set_user_active("inactive_user", False) is True

    monkeypatch.setattr(security_mod, "verify_password", lambda _h, _p: True)

    assert store.authenticate("nonexistent", "anything") is None
    assert store.authenticate("inactive_user", "InactivePass!123") is None


@pytest.mark.parametrize(
    "target",
    [
        None,
        "",
        " ",
        "upload",
        "//",
        "//example.com",
        "///example.com",
        "/\t/example.com",
        "/\r/example.com",
        "/\n/example.com",
        "/\x00/example.com",
        "/\x7f/example.com",
        "/\\example.com",
        "\\/example.com",
        "https://example.com",
        "http://example.com/path",
        "javascript:alert(1)",
        " /upload",
        "/upload ",
    ],
)
def test_safe_next_rejects_unsafe_targets(target):
    assert _safe_next(target) is None


@pytest.mark.parametrize(
    "target",
    [
        "/",
        "/upload",
        "/?tab=1",
        "/upload?filter=recent",
        "/upload?filter=recent#top",
    ],
)
def test_safe_next_accepts_relative_paths(target):
    assert _safe_next(target) == target


def _extract_login_form(html: str) -> tuple[str, str]:
    action_match = re.search(r'<form[^>]+action="([^"]+)"', html)
    csrf_match = re.search(r'name="csrf_token" value="([^"]+)"', html)
    assert action_match, "login form is missing an action attribute"
    assert csrf_match, "login form is missing a CSRF token"
    return action_match.group(1), csrf_match.group(1)


@pytest.mark.parametrize(
    "raw_next",
    [
        "/%09/example.com",
        "/\\example.com",
        "//example.com",
        "/%0d/example.com",
        "https://example.com",
    ],
)
def test_login_rejects_open_redirect_targets(client, raw_next):
    get_resp = client.get(f"/login?next={raw_next}")
    assert get_resp.status_code == 200
    form_action, csrf_token = _extract_login_form(get_resp.get_data(as_text=True))
    assert form_action == "/login"

    post_resp = client.post(
        f"/login?next={raw_next}",
        data={
            "username": "admin",
            "password": "ChangeMe!123",
            "csrf_token": csrf_token,
        },
    )
    assert post_resp.status_code == 302
    location = post_resp.headers["Location"]
    parsed = urlsplit(location)
    assert parsed.scheme == ""
    assert parsed.netloc == ""
    assert location == "/"


@pytest.mark.parametrize(
    "valid_next",
    [
        "/upload",
        "/?tab=1",
        "/upload?filter=recent",
    ],
)
def test_login_preserves_valid_relative_next(client, valid_next):
    get_resp = client.get("/login", query_string={"next": valid_next})
    assert get_resp.status_code == 200
    form_action, csrf_token = _extract_login_form(get_resp.get_data(as_text=True))
    assert form_action.startswith("/login?next=")

    post_resp = client.post(
        form_action,
        data={
            "username": "admin",
            "password": "ChangeMe!123",
            "csrf_token": csrf_token,
        },
    )
    assert post_resp.status_code == 302
    assert post_resp.headers["Location"] == valid_next


def test_camera_source_credentials_redacted_in_endpoints_and_logs(config_file, monkeypatch, caplog):
    import logging

    import cv2

    from dashboard.app import create_app

    secret = "INERT_RTSP_SECRET_9f2a1c"
    raw_rtsp = f"rtsp://camuser:{secret}@127.0.0.1:554/live"

    monkeypatch.setenv("TRAFFIC_ADMIN_USER", "admin")
    monkeypatch.setenv("TRAFFIC_ADMIN_PASSWORD", "ChangeMe!123")
    monkeypatch.setenv("TRAFFIC_CAMERA_SOURCE", raw_rtsp)
    monkeypatch.delenv("TRAFFIC_DISABLE_WORKER", raising=False)

    application = create_app(config_path=str(config_file), start_worker=False)
    application.config.update(TESTING=True)
    try:
        system = application.extensions["traffic"]["system"]
        worker = application.extensions["traffic"]["worker"]

        # Create a viewer user and authenticate
        system.db.create_user("viewer_rtsp", hash_password("ViewerPass!123"), "viewer")
        viewer = application.test_client()
        login(viewer, "viewer_rtsp", "ViewerPass!123")

        status_resp = viewer.get("/api/status")
        assert status_resp.status_code == 200
        status_json = status_resp.get_json()

        stats_resp = viewer.get("/api/stats")
        assert stats_resp.status_code == 200
        stats_json = stats_resp.get_json()

        index_resp = viewer.get("/")
        assert index_resp.status_code == 200
        index_html = index_resp.get_data(as_text=True)

        api_client = application.test_client()
        api_status_resp = api_client.get("/api/status", headers={"X-API-Key": "test-api-key"})
        assert api_status_resp.status_code == 200
        api_status_json = api_status_resp.get_json()

        assert secret not in status_json["worker"]["source"]
        assert secret not in stats_json["worker"]["source"]
        assert secret not in index_html
        assert secret not in api_status_json["worker"]["source"]
        assert status_json["worker"]["source"] == "rtsp://camuser:***@127.0.0.1:554/live"

        # Verify worker._open() passes raw URL to cv2.VideoCapture, while errors and logs stay redacted
        seen_sources: list[str] = []

        class _ClosedCap:
            def isOpened(self):
                return False

            def release(self):
                pass

        def _fake_capture_closed(src):
            seen_sources.append(src)
            return _ClosedCap()

        monkeypatch.setattr(cv2, "VideoCapture", _fake_capture_closed)
        with caplog.at_level(logging.INFO, logger="traffic.worker"):
            assert worker._open() is None

        assert seen_sources == [raw_rtsp]
        assert secret not in worker.last_error
        assert "rtsp://camuser:***@127.0.0.1:554/live" in worker.last_error
        assert secret not in caplog.text

        # Verify worker._open() success log also redacts the credential
        caplog.clear()

        class _OpenCap:
            def isOpened(self):
                return True

            def set(self, *_args):
                return True

            def release(self):
                pass

        monkeypatch.setattr(cv2, "VideoCapture", lambda src: _OpenCap())
        with caplog.at_level(logging.INFO, logger="traffic.worker"):
            cap = worker._open()
            assert cap is not None
            cap.release()
        assert secret not in caplog.text
        assert "rtsp://camuser:***@127.0.0.1:554/live" in caplog.text

        # Verify CLI run_system() open failure log redacts the credential
        caplog.clear()
        seen_sources.clear()
        monkeypatch.setattr(cv2, "VideoCapture", _fake_capture_closed)
        with caplog.at_level(logging.ERROR, logger="traffic.main"):
            system.run_system(video_source=raw_rtsp)
        assert seen_sources == [raw_rtsp]
        assert secret not in caplog.text
        assert "rtsp://camuser:***@127.0.0.1:554/live" in caplog.text
    finally:
        application.extensions["traffic"]["worker"].stop()


def test_current_user_rejects_revoked_expired_deactivated_and_reflects_role_updates(app):
    db = app.extensions["traffic"]["system"].db
    db.create_user("op_role", hash_password("OperatorPass!123"), "viewer")

    # Active session returns live user and reflects DB role updates immediately
    sid = db.create_session("op_role", ttl=3600)
    with app.test_request_context("/"):
        session["sid"] = sid
        assert current_user() == {"username": "op_role", "role": "viewer"}

    with db._connect() as conn:
        conn.execute("UPDATE users SET role=? WHERE username=?", ("operator", "op_role"))
    with app.test_request_context("/"):
        session["sid"] = sid
        assert current_user() == {"username": "op_role", "role": "operator"}

    # Revoked session is rejected and clears stale cookie state
    db.revoke_session(sid)
    with app.test_request_context("/"):
        session["sid"] = sid
        assert current_user() is None
        assert "sid" not in session

    # Expired session is rejected and clears stale cookie state
    expired_sid = db.create_session("op_role", ttl=-5)
    with app.test_request_context("/"):
        session["sid"] = expired_sid
        assert current_user() is None
        assert "sid" not in session

    # Deactivated user session is rejected
    active_sid = db.create_session("op_role", ttl=3600)
    db.set_user_active("op_role", False)
    with app.test_request_context("/"):
        session["sid"] = active_sid
        assert current_user() is None
        assert "sid" not in session

    # Legacy cookie without sid is rejected and cleared
    with app.test_request_context("/"):
        session["username"] = "op_role"
        session["role"] = "admin"
        assert current_user() is None
        assert "username" not in session
        assert "role" not in session


def test_session_cookie_stores_only_sid_and_csrf(app):
    client = app.test_client()
    login(client, "admin", "ChangeMe!123")
    with client.session_transaction() as sess:
        assert "sid" in sess
        assert "username" not in sess
        assert "role" not in sess


def test_role_change_takes_effect_immediately_on_next_request(app):
    db = app.extensions["traffic"]["system"].db
    db.create_user("promoted", hash_password("PromotedPass!123"), "viewer")
    client = app.test_client()
    login(client, "promoted", "PromotedPass!123")
    token = page_csrf(client)

    # Viewer cannot override
    resp = client.post("/api/override", json={"lane": "north", "duration": 10}, headers={"X-CSRF-Token": token})
    assert resp.status_code == 403

    # Promote to operator in SQLite -> takes effect on next request without re-login
    with db._connect() as conn:
        conn.execute("UPDATE users SET role=? WHERE username=?", ("operator", "promoted"))
    resp = client.post("/api/override", json={"lane": "north", "duration": 10}, headers={"X-CSRF-Token": token})
    assert resp.status_code == 200


def test_logout_revokes_only_current_session_and_blocks_cookie_replay(app):
    db = app.extensions["traffic"]["system"].db
    db.create_user("op_logout", hash_password("OperatorPass!123"), "operator")

    client_a = app.test_client()
    client_b = app.test_client()
    login(client_a, "op_logout", "OperatorPass!123")
    login(client_b, "op_logout", "OperatorPass!123")

    token_b = page_csrf(client_b)
    captured_cookie_b = client_b.get_cookie("session")
    assert captured_cookie_b is not None

    # Logout Session B
    logout_resp = client_b.post("/logout", data={"csrf_token": token_b})
    assert logout_resp.status_code == 302
    assert "/login" in logout_resp.headers["Location"]

    # Session A remains valid
    assert client_a.get("/api/stats").status_code == 200

    # Replaying Session B's captured cookie fails with 401 on API and 302 on HTML
    replay_client = app.test_client()
    replay_client.set_cookie("session", captured_cookie_b.value)
    assert replay_client.get("/api/stats").status_code == 401
    replay_client.set_cookie("session", captured_cookie_b.value)
    html_resp = replay_client.get("/")
    assert html_resp.status_code == 302
    assert "/login" in html_resp.headers["Location"]


def test_acceptance_password_change_logout_and_deactivation_revoke_sessions(app):
    db_path = app.extensions["traffic"]["system"].db.path
    db = Database(db_path)
    db.create_user("op_test", hash_password("InitialPass!123"), "operator")

    # 1. Log in as op_test in Session A and Session B
    client_a = app.test_client()
    client_b = app.test_client()
    login(client_a, "op_test", "InitialPass!123")
    login(client_b, "op_test", "InitialPass!123")

    csrf_a = page_csrf(client_a)
    csrf_b = page_csrf(client_b)
    assert client_a.get("/api/stats").status_code == 200
    assert client_b.get("/api/stats").status_code == 200

    # 2. Call POST /account/password from Session B
    pw_resp = client_b.post(
        "/account/password",
        data={
            "current_password": "InitialPass!123",
            "new_password": "RotatedPass!456",
            "confirm_password": "RotatedPass!456",
            "csrf_token": csrf_b,
        },
    )
    assert pw_resp.status_code == 302
    assert "password=changed" in pw_resp.headers["Location"]

    # Session B gets a fresh session and stays authenticated
    assert client_b.get("/api/stats").status_code == 200

    # Session A's stale cookie is rejected with 401 on GET /api/stats and POST /api/override
    cookie_a = client_a.get_cookie("session")
    assert cookie_a is not None
    assert client_a.get("/api/stats").status_code == 401
    # Re-attach stale cookie A to test POST /api/override explicitly
    client_a.set_cookie("session", cookie_a.value)
    override_a = client_a.post(
        "/api/override",
        json={"lane": "north", "duration": 10},
        headers={"X-CSRF-Token": csrf_a},
    )
    assert override_a.status_code == 401

    # 3. Capture Session B's cookie, call POST /logout on Session B, replay captured cookie
    csrf_b_new = page_csrf(client_b)
    cookie_b = client_b.get_cookie("session")
    assert cookie_b is not None
    logout_b = client_b.post("/logout", data={"csrf_token": csrf_b_new})
    assert logout_b.status_code == 302

    replay_b = app.test_client()
    replay_b.set_cookie("session", cookie_b.value)
    assert replay_b.get("/api/stats").status_code == 401

    # 4. Log in fresh, deactivate op_test via Database(db_path).set_user_active("op_test", False)
    client_c = app.test_client()
    login(client_c, "op_test", "RotatedPass!456")
    csrf_c = page_csrf(client_c)
    cookie_c = client_c.get_cookie("session")
    assert cookie_c is not None
    assert client_c.get("/api/stats").status_code == 200

    assert Database(db_path).set_user_active("op_test", False) is True
    assert client_c.get("/api/stats").status_code == 401
    client_c.set_cookie("session", cookie_c.value)
    override_c = client_c.post(
        "/api/override",
        json={"lane": "north", "duration": 10},
        headers={"X-CSRF-Token": csrf_c},
    )
    assert override_c.status_code == 401

    # 5. X-API-Key authentication continues working without a session cookie
    anon = app.test_client()
    assert anon.get("/api/stats", headers={"X-API-Key": "test-api-key"}).status_code == 200


def test_audit_route_rbac_redirect_and_cache_control(app):
    from urllib.parse import parse_qs

    db = app.extensions["traffic"]["system"].db
    db.create_user("viewer_audit", hash_password("ViewerPass!123"), "viewer")
    db.create_user("operator_audit", hash_password("OperatorPass!123"), "operator")

    # Unauthenticated request redirects to /login?next=/audit
    anon = app.test_client()
    anon_resp = anon.get("/audit")
    assert anon_resp.status_code == 302
    parsed_loc = urlsplit(anon_resp.headers["Location"])
    assert parsed_loc.path == "/login"
    assert parse_qs(parsed_loc.query).get("next") == ["/audit"]

    # Viewer and operator receive 403 error page with no active nav tab
    for username, password in (("viewer_audit", "ViewerPass!123"), ("operator_audit", "OperatorPass!123")):
        non_admin = app.test_client()
        login(non_admin, username, password)
        resp = non_admin.get("/audit")
        assert resp.status_code == 403
        assert resp.headers.get("Cache-Control") == "no-store"
        body = resp.get_data(as_text=True)
        assert '<h1 class="error-code">403</h1>' in body
        nav_match = re.search(r'<nav class="topnav"[^>]*>(.*?)</nav>', body, re.S)
        assert nav_match is not None
        assert 'class="active"' not in nav_match.group(1)
        assert 'aria-current="page"' not in nav_match.group(1)
        assert 'href="/audit"' not in nav_match.group(1)

    # Admin receives 200 with Cache-Control: no-store
    admin = app.test_client()
    login(admin, "admin", "ChangeMe!123")
    admin_resp = admin.get("/audit")
    assert admin_resp.status_code == 200
    assert admin_resp.headers.get("Cache-Control") == "no-store"
    admin_body = admin_resp.get_data(as_text=True)
    assert 'id="audit-body"' in admin_body
    assert "js/audit.js" in admin_body


