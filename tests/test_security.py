from __future__ import annotations

from core.security import (
    RateLimiter,
    UserStore,
    generate_csrf,
    hash_password,
    role_allows,
    validate_csrf,
    verify_password,
)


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


def test_camera_source_credentials_redacted_in_endpoints_and_logs(config_file, monkeypatch, caplog):
    import logging

    import cv2

    from dashboard.app import create_app
    from tests.conftest import login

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

