from __future__ import annotations

import re
import time
from pathlib import Path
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


def _upload_and_wait(client, video_path: Path) -> tuple[str, dict]:
    token = page_csrf(client)
    with video_path.open("rb") as handle:
        response = client.post(
            "/upload",
            data={"video": (handle, "clip.mp4")},
            headers={"X-CSRF-Token": token},
            content_type="multipart/form-data",
        )
    assert response.status_code == 202, response.get_data(as_text=True)
    job_id = response.json["job_id"]
    job = {}
    for _ in range(60):
        time.sleep(0.1)
        res = client.get(f"/api/jobs/{job_id}")
        assert res.status_code == 200
        job = res.json
        if job["status"] in ("done", "error"):
            break
    assert job["status"] == "done", job
    return job_id, job


def test_upload_job_and_output_enforce_ownership_and_redact_path(app, tiny_video):
    db = app.extensions["traffic"]["system"].db
    db.create_user("op1", hash_password("Operator1!123"), "operator")
    db.create_user("op2", hash_password("Operator2!123"), "operator")

    op1 = login(app.test_client(), "op1", "Operator1!123")
    op2 = login(app.test_client(), "op2", "Operator2!123")
    admin = login(app.test_client(), "admin", "ChangeMe!123")

    job_id, job = _upload_and_wait(op1, tiny_video)
    result = job["result"]
    assert "output_path" not in result
    output_url = result["output_url"]
    assert output_url.startswith("/output/")
    assert output_url.endswith(".mp4")

    # Owner can read job, see it in /api/jobs, and download output as an MP4 attachment.
    r_op1_job = op1.get(f"/api/jobs/{job_id}")
    assert r_op1_job.status_code == 200
    assert "output_path" not in r_op1_job.json["result"]
    r_op1_jobs = op1.get("/api/jobs")
    assert r_op1_jobs.status_code == 200
    assert any(j["id"] == job_id and "output_path" not in (j.get("result") or {}) for j in r_op1_jobs.json["jobs"])
    r_op1_out = op1.get(output_url)
    assert r_op1_out.status_code == 200
    assert r_op1_out.mimetype == "video/mp4"
    assert "attachment" in r_op1_out.headers.get("Content-Disposition", "")

    # Admin can read any operator's job, list it in /api/jobs, and download output.
    r_admin_job = admin.get(f"/api/jobs/{job_id}")
    assert r_admin_job.status_code == 200
    assert "output_path" not in r_admin_job.json["result"]
    r_admin_jobs = admin.get("/api/jobs")
    assert r_admin_jobs.status_code == 200
    assert any(j["id"] == job_id and "output_path" not in (j.get("result") or {}) for j in r_admin_jobs.json["jobs"])
    r_admin_out = admin.get(output_url)
    assert r_admin_out.status_code == 200

    # Second operator is blocked from another operator's job, /api/jobs history, and output.
    r_op2_job = op2.get(f"/api/jobs/{job_id}")
    r_op2_out = op2.get(output_url)
    assert r_op2_job.status_code in (403, 404)
    assert r_op2_out.status_code in (403, 404)
    r_op2_jobs = op2.get("/api/jobs")
    assert r_op2_jobs.status_code == 200
    assert r_op2_jobs.json["jobs"] == []

    # Output ownership and /api/jobs scoping persist via SQLite even after in-memory jobs are pruned.
    app.extensions["traffic"]["jobs"]._jobs.clear()
    assert op1.get(output_url).status_code == 200
    assert admin.get(output_url).status_code == 200
    assert op2.get(output_url).status_code in (403, 404)
    assert len(op1.get("/api/jobs").json["jobs"]) == 1
    assert len(admin.get("/api/jobs").json["jobs"]) == 1
    assert op2.get("/api/jobs").json["jobs"] == []


def test_output_endpoint_blocks_non_mp4_unregistered_and_symlinks(app, tiny_video):
    db = app.extensions["traffic"]["system"].db
    db.create_user("op1", hash_password("Operator1!123"), "operator")
    op1 = login(app.test_client(), "op1", "Operator1!123")
    admin = login(app.test_client(), "admin", "ChangeMe!123")

    output_dir = Path(app.extensions["traffic"]["config"]["uploads"]["output_dir"]).resolve()
    output_dir.mkdir(parents=True, exist_ok=True)

    # Non-MP4 files such as system_stats_*.json must be rejected with 404.
    canary = output_dir / "system_stats_canary.json"
    canary.write_text('{"secret": true}', encoding="utf-8")
    assert op1.get("/output/system_stats_canary.json").status_code == 404
    assert admin.get("/output/system_stats_canary.json").status_code == 404

    # Unregistered MP4 files in output/ must be rejected with 404.
    unregistered = output_dir / "unregistered.mp4"
    unregistered.write_bytes(tiny_video.read_bytes())
    assert op1.get("/output/unregistered.mp4").status_code == 404
    assert admin.get("/output/unregistered.mp4").status_code == 404

    # Subdirectory MP4 files must be rejected with 404 even if registered.
    subdir = output_dir / "nested"
    subdir.mkdir(exist_ok=True)
    nested_mp4 = subdir / "nested.mp4"
    nested_mp4.write_bytes(tiny_video.read_bytes())
    assert op1.get("/output/nested/nested.mp4").status_code == 404

    # Symlinks inside output/ must be rejected with 404 even if pointing to a registered MP4.
    _, job = _upload_and_wait(op1, tiny_video)
    registered_name = Path(job["result"]["output_url"]).name
    symlink = output_dir / "alias.mp4"
    symlink.symlink_to(output_dir / registered_name)
    assert op1.get("/output/alias.mp4").status_code == 404
    assert admin.get("/output/alias.mp4").status_code == 404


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
