from __future__ import annotations

import threading
import time

import cv2
import numpy as np
import pytest

from tests.conftest import SAMPLE_VIDEO


class _FakeCapture:
    def __init__(self, frames_before_fail: int | None = 2, fps: float = 25.0):
        self._remaining = frames_before_fail
        self._fps = fps
        self.released = False
        self.set_calls: list[tuple[int, float]] = []
        self._frame = np.zeros((32, 32, 3), dtype=np.uint8)

    def isOpened(self) -> bool:
        return True

    def get(self, prop: int) -> float:
        if prop == cv2.CAP_PROP_FPS:
            return self._fps
        return 0.0

    def set(self, prop: int, value: float) -> bool:
        self.set_calls.append((prop, value))
        return True

    def grab(self) -> bool:
        return self._remaining is None or self._remaining > 0

    def read(self):
        if self._remaining is None:
            time.sleep(0.001)
            return True, self._frame.copy()
        if self._remaining > 0:
            self._remaining -= 1
            return True, self._frame.copy()
        return False, None

    def release(self) -> None:
        self.released = True


def test_is_file_source_classification():
    from dashboard.worker import is_file_source

    assert is_file_source("rtsp://192.168.1.10/stream") is False
    assert is_file_source("RTSP://user:pass@cam/live") is False
    assert is_file_source("http://camera.local/mjpeg") is False
    assert is_file_source("https://camera.local/mjpeg") is False
    assert is_file_source(0) is False
    assert is_file_source("0") is False
    assert is_file_source("") is False
    assert is_file_source(None) is False
    assert is_file_source("tests/sample_videos/demo.mp4") is True
    assert is_file_source("/tmp/intersection.mp4") is True


def test_backoff_delay_exponential_and_capped(system):
    from dashboard.worker import LiveWorker

    worker = LiveWorker(system, source="rtsp://cam/stream")
    delays = [worker._backoff_delay(attempt) for attempt in range(1, 8)]
    assert delays == [1.0, 2.0, 4.0, 8.0, 16.0, 30.0, 30.0]


def test_worker_startup_failure_backoff_and_recovery(system, monkeypatch):
    from dashboard.worker import LiveWorker

    worker = LiveWorker(
        system,
        source="rtsp://cam/stream",
        max_process_fps=5,
        stream_fps=10,
        reconnect_initial_delay=0.05,
        reconnect_max_delay=0.2,
    )
    observed_delays: list[float] = []
    open_calls = 0
    recovered = threading.Event()
    cap = _FakeCapture(frames_before_fail=None)

    def fake_open():
        nonlocal open_calls
        open_calls += 1
        if open_calls <= 2:
            worker.last_error = f"could not open video source: {worker.source_label}"
            return None
        worker.last_error = ""
        recovered.set()
        return cap

    original_wait = worker._wait_backoff

    def tracked_wait(delay: float) -> bool:
        observed_delays.append(delay)
        return original_wait(delay)

    monkeypatch.setattr(worker, "_open", fake_open)
    monkeypatch.setattr(worker, "_wait_backoff", tracked_wait)
    monkeypatch.setattr(system, "process_frame", lambda frame: {})
    monkeypatch.setattr(system, "draw_complete_analysis", lambda frame, results: frame)

    worker.start()
    try:
        assert recovered.wait(timeout=3.0), "worker did not recover after startup failures"
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and (worker.state != "live" or worker.frames_read < 1):
            time.sleep(0.02)
        status = worker.status()
        assert status["state"] == "live"
        assert status["connected"] is True
        assert status["reconnect_attempts"] == 0
        assert status["last_error"] == ""
        assert worker.frames_read >= 1
    finally:
        worker.stop()

    assert observed_delays[:2] == [0.05, 0.1]
    assert cap.released is True
    assert worker.status()["state"] == "offline"
    assert worker.status()["connected"] is False


def test_worker_midstream_read_failure_releases_and_reconnects_rtsp(system, monkeypatch):
    from dashboard.worker import LiveWorker

    worker = LiveWorker(
        system,
        source="rtsp://cam.local/live",
        max_process_fps=5,
        stream_fps=10,
        reconnect_initial_delay=0.05,
        reconnect_max_delay=0.2,
    )
    cap1 = _FakeCapture(frames_before_fail=1)
    cap2 = _FakeCapture(frames_before_fail=None)
    captures = [cap1, cap2]
    reconnected = threading.Event()

    def fake_open():
        if captures:
            cap = captures.pop(0)
            if cap is cap2:
                reconnected.set()
            return cap
        return None

    monkeypatch.setattr(worker, "_open", fake_open)
    monkeypatch.setattr(system, "process_frame", lambda frame: {})
    monkeypatch.setattr(system, "draw_complete_analysis", lambda frame, results: frame)

    worker.start()
    try:
        assert reconnected.wait(timeout=3.0), "worker did not reconnect after mid-stream read failure"
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and (worker.state != "live" or worker.frames_read < 2):
            time.sleep(0.02)
        assert worker.state == "live"
        assert worker.connected is True
        assert worker.frames_read >= 2
    finally:
        worker.stop()

    # RTSP stream must release and reconnect rather than seeking to frame 0.
    assert cap1.released is True
    assert all(prop != cv2.CAP_PROP_POS_FRAMES for prop, _ in cap1.set_calls)
    assert cap2.released is True


def test_worker_reconnect_wakes_backoff_and_restarts_stopped_worker(system, monkeypatch):
    from dashboard.worker import LiveWorker

    worker = LiveWorker(
        system,
        source="http://cam.local/mjpeg",
        reconnect_initial_delay=30.0,
        reconnect_max_delay=30.0,
    )
    first_failed = threading.Event()
    reopened = threading.Event()
    calls = 0
    cap = _FakeCapture(frames_before_fail=None)

    def fake_open():
        nonlocal calls
        calls += 1
        if calls == 1:
            worker.last_error = "connection refused"
            first_failed.set()
            return None
        reopened.set()
        return cap

    monkeypatch.setattr(worker, "_open", fake_open)
    monkeypatch.setattr(system, "process_frame", lambda frame: {})
    monkeypatch.setattr(system, "draw_complete_analysis", lambda frame, results: frame)

    worker.start()
    try:
        assert first_failed.wait(timeout=2.0)
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline and worker.reconnect_attempts < 1:
            time.sleep(0.01)
        assert worker.state == "reconnecting"
        assert worker.connected is False

        started = time.monotonic()
        worker.reconnect()
        assert reopened.wait(timeout=1.5), "reconnect() did not wake backoff promptly"
        assert (time.monotonic() - started) < 1.5
    finally:
        worker.stop()

    assert worker.state == "offline"
    assert worker.running is False

    # Calling reconnect() while stopped must restart the worker thread.
    reopened.clear()
    cap3 = _FakeCapture(frames_before_fail=None)
    monkeypatch.setattr(worker, "_open", lambda: (reopened.set(), cap3)[1])
    worker.reconnect()
    try:
        assert reopened.wait(timeout=2.0), "reconnect() did not restart stopped worker"
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline and worker.state != "live":
            time.sleep(0.01)
        assert worker.state == "live"
        assert worker.connected is True
    finally:
        worker.stop()


def test_worker_stop_exits_promptly_during_backoff(system, monkeypatch):
    from dashboard.worker import LiveWorker

    worker = LiveWorker(
        system,
        source="https://cam.local/live",
        reconnect_initial_delay=30.0,
        reconnect_max_delay=30.0,
    )
    failed = threading.Event()

    def fake_open():
        worker.last_error = "offline"
        failed.set()
        return None

    monkeypatch.setattr(worker, "_open", fake_open)

    worker.start()
    assert failed.wait(timeout=2.0)
    time.sleep(0.05)

    started = time.monotonic()
    worker.stop(timeout=2.0)
    elapsed = time.monotonic() - started

    assert elapsed < 1.0
    assert worker.running is False
    assert worker.connected is False
    assert worker.state == "offline"


def test_worker_non_looping_local_file_stops_cleanly_at_eof(system, monkeypatch):
    from dashboard.worker import LiveWorker

    system.config["loop_video"] = False
    worker = LiveWorker(
        system,
        source="tests/sample_videos/demo.mp4",
        reconnect_initial_delay=0.05,
        reconnect_max_delay=0.2,
    )
    cap = _FakeCapture(frames_before_fail=2, fps=100.0)
    open_calls = 0

    def fake_open():
        nonlocal open_calls
        open_calls += 1
        return cap

    monkeypatch.setattr(worker, "_open", fake_open)
    monkeypatch.setattr(system, "process_frame", lambda frame: {})
    monkeypatch.setattr(system, "draw_complete_analysis", lambda frame, results: frame)

    worker.start()
    try:
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and worker.running:
            time.sleep(0.02)
        assert worker.running is False
        assert worker.state == "offline"
        assert worker.connected is False
        assert worker.last_error == ""
        assert open_calls == 1
        assert cap.released is True
    finally:
        worker.stop()


@pytest.mark.skipif(not SAMPLE_VIDEO.exists(), reason="sample video is not available")
def test_live_worker_paces_file_playback(system):
    from dashboard.worker import LiveWorker

    worker = LiveWorker(system, source=str(SAMPLE_VIDEO), max_process_fps=5, stream_fps=10)
    worker.start()
    try:
        time.sleep(2.2)
    finally:
        worker.stop()

    # 25 fps for ~2.2 s is ~55 frames.  A busy-loop regression would read
    # thousands, which is exactly what this guards against.
    assert 10 <= worker.frames_read <= 90
    assert worker.frames_processed >= 2
    assert worker.running is False
    assert system.latest_frame_jpeg
    assert worker.status()["last_error"] == ""
