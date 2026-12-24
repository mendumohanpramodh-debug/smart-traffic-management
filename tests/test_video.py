from __future__ import annotations

import cv2
import numpy as np
import pytest

import core
from core.config import project_path
from core.video import open_video_capture, resolve_video_source
from scripts.preview_lanes import _open_source


def test_core_exports_video():
    assert "video" in core.__all__


@pytest.mark.parametrize(
    "source",
    [
        0,
        1,
        "0",
        "",
        "rtsp://127.0.0.1:554/live",
        "rtsp://camuser:secret@127.0.0.1:554/live",
        "http://192.168.1.10:8080/video",
        "https://example.com/stream.m3u8",
    ],
)
def test_resolve_video_source_bypasses_project_path(source):
    assert resolve_video_source(source) == source


def test_resolve_video_source_resolves_relative_and_absolute_paths(tmp_path):
    assert resolve_video_source("data/demo.mp4") == str(project_path("data/demo.mp4"))
    abs_path = str(tmp_path / "clip.mp4")
    assert resolve_video_source(abs_path) == abs_path


def test_open_video_capture_with_resolution(monkeypatch):
    seen_sources: list = []
    set_calls: list[tuple[int, object]] = []

    class _OpenCap:
        def isOpened(self):
            return True

        def set(self, prop, value):
            set_calls.append((prop, value))
            return True

    def _fake_vc(src):
        seen_sources.append(src)
        return _OpenCap()

    monkeypatch.setattr(cv2, "VideoCapture", _fake_vc)
    cap = open_video_capture("data/demo.mp4", resolution=(1280, 720))

    assert cap is not None
    assert seen_sources == [str(project_path("data/demo.mp4"))]
    assert set_calls == [
        (cv2.CAP_PROP_FRAME_WIDTH, 1280),
        (cv2.CAP_PROP_FRAME_HEIGHT, 720),
    ]


def test_open_video_capture_without_resolution(monkeypatch):
    seen_sources: list = []
    set_calls: list[tuple[int, object]] = []

    class _OpenCap:
        def isOpened(self):
            return True

        def set(self, prop, value):
            set_calls.append((prop, value))
            return True

    def _fake_vc(src):
        seen_sources.append(src)
        return _OpenCap()

    monkeypatch.setattr(cv2, "VideoCapture", _fake_vc)
    rtsp_url = "rtsp://camuser:secret@127.0.0.1:554/live"
    cap = open_video_capture(rtsp_url, resolution=None)

    assert cap is not None
    assert seen_sources == [rtsp_url]
    assert set_calls == []


def test_open_video_capture_failure_returns_none_without_calling_set(monkeypatch):
    set_called = False

    class _ClosedCap:
        def isOpened(self):
            return False

        def set(self, *_args):
            nonlocal set_called
            set_called = True
            return True

    monkeypatch.setattr(cv2, "VideoCapture", lambda _src: _ClosedCap())
    assert open_video_capture("rtsp://camuser:secret@127.0.0.1:554/live", resolution=[1280, 720]) is None
    assert set_called is False


def test_preview_lanes_open_source_preserves_stream_url_and_native_resolution(monkeypatch):
    seen_sources: list = []
    set_calls: list[tuple[int, object]] = []
    released = False
    expected_frame = np.zeros((480, 640, 3), dtype=np.uint8)

    class _StreamCap:
        def isOpened(self):
            return True

        def set(self, prop, value):
            set_calls.append((prop, value))
            return True

        def read(self):
            return True, expected_frame

        def release(self):
            nonlocal released
            released = True

    def _fake_vc(src):
        seen_sources.append(src)
        return _StreamCap()

    monkeypatch.setattr(cv2, "VideoCapture", _fake_vc)
    rtsp_url = "rtsp://camuser:secret@127.0.0.1:554/live"
    frame = _open_source(rtsp_url, at=2.5)

    assert frame is expected_frame
    assert seen_sources == [rtsp_url]
    assert set_calls == [(cv2.CAP_PROP_POS_MSEC, 2500.0)]
    assert released is True


def test_preview_lanes_open_source_redacts_credentials_on_failure(monkeypatch):
    seen_sources: list = []

    class _ClosedCap:
        def isOpened(self):
            return False

    def _fake_vc(src):
        seen_sources.append(src)
        return _ClosedCap()

    monkeypatch.setattr(cv2, "VideoCapture", _fake_vc)
    secret = "INERT_PREVIEW_SECRET_77b2c"
    rtsp_url = f"rtsp://camuser:{secret}@127.0.0.1:554/live"

    with pytest.raises(SystemExit) as exc_info:
        _open_source(rtsp_url, at=0.0)

    assert seen_sources == [rtsp_url]
    message = str(exc_info.value)
    assert secret not in message
    assert "rtsp://camuser:***@127.0.0.1:554/live" in message
