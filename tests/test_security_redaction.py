from __future__ import annotations

import logging

import cv2

from core.security import hash_password
from dashboard.app import create_app
from tests.conftest import login


def test_camera_source_credentials_redacted_in_endpoints_and_logs(config_file, monkeypatch, caplog):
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
