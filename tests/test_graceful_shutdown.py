"""Tests for graceful shutdown handling across worker, system, DB, and Flask app."""

from __future__ import annotations

import atexit
import signal
import sqlite3
import threading
import time

import cv2
import numpy as np
import pytest

from core.shutdown import install_shutdown_handlers
from dashboard.worker import LiveWorker


def _blank_frame() -> np.ndarray:
    return np.zeros((240, 320, 3), dtype=np.uint8)


class FakeCapture:
    """Deterministic in-memory VideoCapture stub for shutdown/cleanup tests."""

    def __init__(self, *, fps: float = 25.0, opened: bool = True, eos_after: int | None = None):
        self._fps = fps
        self._opened = opened
        self._eos_after = eos_after
        self.read_count = 0
        self.release_count = 0
        self._lock = threading.Lock()

    def isOpened(self) -> bool:
        return self._opened

    def get(self, prop_id: int) -> float:
        if prop_id == cv2.CAP_PROP_FPS:
            return self._fps
        return 0.0

    def set(self, prop_id: int, value: float) -> bool:
        return True

    def grab(self) -> bool:
        return True

    def read(self):
        with self._lock:
            if self._eos_after is not None and self.read_count >= self._eos_after:
                return False, None
            self.read_count += 1
        return True, _blank_frame()

    def release(self) -> None:
        with self._lock:
            self.release_count += 1
            self._opened = False


def test_worker_stop_before_start_and_idempotent_calls(system, monkeypatch):
    """Calling stop() before start(), repeatedly, or concurrently must be safe and idempotent."""
    cap = FakeCapture()
    monkeypatch.setattr(cv2, "VideoCapture", lambda _src: cap)
    monkeypatch.setattr(system.density_detector, "detect", lambda _frame: [])

    worker = LiveWorker(system, source=0, max_process_fps=20.0, stream_fps=20.0)

    # Stop before start is a clean no-op returning True.
    assert worker.stop(timeout=1.0) is True
    assert worker.running is False

    # Start, process at least one frame, then stop concurrently from multiple threads.
    worker.start()
    deadline = time.monotonic() + 3.0
    while worker.frames_processed < 1 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert worker.frames_processed >= 1

    results: list[bool] = []
    lock = threading.Lock()

    def call_stop():
        ok = worker.stop(timeout=2.0)
        with lock:
            results.append(ok)

    stoppers = [threading.Thread(target=call_stop) for _ in range(4)]
    for t in stoppers:
        t.start()
    for t in stoppers:
        t.join(timeout=3.0)

    assert results == [True, True, True, True]
    assert worker.stop(timeout=1.0) is True
    assert worker.running is False
    assert cap.release_count == 1


def test_worker_joins_cleanly_within_timeout_on_eos_wait(system, monkeypatch):
    """stop() must wake the worker immediately during EOS wait and join well within timeout."""
    system.config["loop_video"] = False
    cap = FakeCapture(eos_after=1)
    monkeypatch.setattr(cv2, "VideoCapture", lambda _src: cap)
    monkeypatch.setattr(system.density_detector, "detect", lambda _frame: [])

    worker = LiveWorker(system, source="fake.mp4", max_process_fps=10.0, stream_fps=10.0)
    worker.start()

    deadline = time.monotonic() + 2.0
    while worker.last_error != "end of stream" and time.monotonic() < deadline:
        time.sleep(0.01)
    assert worker.last_error == "end of stream"

    t0 = time.monotonic()
    stopped = worker.stop(timeout=2.0)
    elapsed = time.monotonic() - t0

    assert stopped is True
    assert elapsed < 0.5, f"worker.stop() took too long ({elapsed:.2f}s)"
    assert worker.running is False
    assert cap.release_count == 1


def test_worker_stop_respects_timeout_and_recovers(system, monkeypatch):
    """If the worker is blocked in inference, stop(timeout=...) returns False without hanging."""
    entered = threading.Event()
    release_detect = threading.Event()

    def blocking_detect(_frame):
        entered.set()
        release_detect.wait(timeout=5.0)
        return []

    cap = FakeCapture()
    monkeypatch.setattr(cv2, "VideoCapture", lambda _src: cap)
    monkeypatch.setattr(system.density_detector, "detect", blocking_detect)

    worker = LiveWorker(system, source=0, max_process_fps=20.0, stream_fps=20.0)
    worker.start()
    try:
        assert entered.wait(timeout=2.0), "detector was never entered"

        t0 = time.monotonic()
        first_stop = worker.stop(timeout=0.05)
        elapsed = time.monotonic() - t0

        assert first_stop is False
        assert elapsed < 0.5
    finally:
        release_detect.set()

    assert worker.stop(timeout=2.0) is True
    assert worker.running is False
    assert cap.release_count == 1


def test_system_flush_persists_throttled_metrics_and_deferred_signals(system, monkeypatch):
    """flush() must persist throttled lane metrics, deferred signal events, and checkpoint SQLite."""
    monkeypatch.setattr(system.density_detector, "detect", lambda _frame: [])

    db_flushed = {"count": 0}
    orig_db_flush = system.db.flush

    def tracked_db_flush():
        db_flushed["count"] += 1
        return orig_db_flush()

    monkeypatch.setattr(system.db, "flush", tracked_db_flush)

    # First frame at t=10.0 writes lane_metrics (since _last_metrics starts at 0.0).
    system.process_frame(_blank_frame(), now=10.0, persist=True)
    # Second frame at t=11.0 is within the 5-second throttle window, so metrics are pending.
    system.process_frame(_blank_frame(), now=11.0, persist=True)

    with sqlite3.connect(system.db.path) as conn:
        before_metrics = conn.execute("SELECT COUNT(*) FROM lane_metrics").fetchone()[0]

    # Queue a deferred signal event manually to verify flush() drains it.
    with system._lock:
        system._deferred_signal_events.append(("north", "RED", "GREEN", "shutdown-test", 12.0))

    system.flush()

    with sqlite3.connect(system.db.path) as conn:
        after_metrics = conn.execute("SELECT COUNT(*) FROM lane_metrics").fetchone()[0]
        signal_rows = conn.execute(
            "SELECT reason FROM signal_events WHERE reason = ?", ("shutdown-test",)
        ).fetchall()

    assert after_metrics > before_metrics
    assert len(signal_rows) == 1
    assert db_flushed["count"] == 1

    # Second flush is idempotent and does not duplicate already-flushed rows.
    system.flush()
    with sqlite3.connect(system.db.path) as conn:
        after_second_flush = conn.execute("SELECT COUNT(*) FROM lane_metrics").fetchone()[0]
    assert after_second_flush == after_metrics


def test_system_run_loop_stop_releases_capture_flushes_and_wakes_waiters(system, monkeypatch, tmp_path):
    """SmartTrafficManagementSystem.stop() cleanly exits run_system(), releases capture, and wakes frame waiters."""
    cap = FakeCapture()
    monkeypatch.setattr(cv2, "VideoCapture", lambda _src: cap)
    monkeypatch.setattr(system.density_detector, "detect", lambda _frame: [])
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    # Redirect final statistics output so test doesn't write into repo output/.
    monkeypatch.setattr(system, "save_final_statistics", lambda: None)

    waiter_done = threading.Event()

    def frame_waiter():
        system.wait_for_frame(last_seq=system._frame_seq, timeout=5.0)
        waiter_done.set()

    waiter = threading.Thread(target=frame_waiter)
    waiter.start()

    runner = threading.Thread(target=lambda: system.run_system(video_source=0))
    runner.start()

    deadline = time.monotonic() + 2.0
    while not system.running and time.monotonic() < deadline:
        time.sleep(0.01)
    assert system.running is True

    t0 = time.monotonic()
    stopped = system.stop(timeout=2.0)
    elapsed = time.monotonic() - t0
    runner.join(timeout=2.0)
    waiter.join(timeout=2.0)

    assert stopped is True
    assert elapsed < 1.0
    assert waiter_done.is_set()
    assert system.running is False
    assert cap.release_count == 1
    # Idempotent repeat call
    assert system.stop(timeout=1.0) is True
    assert cap.release_count == 1


def test_worker_registers_and_unregisters_atexit_hook(system, monkeypatch):
    """LiveWorker registers an atexit hook on start() and unregisters it cleanly on stop()."""
    registered: list = []
    unregistered: list = []

    monkeypatch.setattr(atexit, "register", lambda fn: registered.append(fn))
    monkeypatch.setattr(atexit, "unregister", lambda fn: unregistered.append(fn))

    cap = FakeCapture()
    monkeypatch.setattr(cv2, "VideoCapture", lambda _src: cap)
    monkeypatch.setattr(system.density_detector, "detect", lambda _frame: [])

    worker = LiveWorker(system, source=0, max_process_fps=10.0, stream_fps=10.0)
    assert registered == []

    worker.start()
    assert len(registered) == 1
    cb = registered[0]

    # Executing the atexit callback should cleanly stop the worker and unregister itself.
    cb()
    assert worker.running is False
    assert cap.release_count == 1
    assert cb in unregistered


def test_install_shutdown_handlers_main_thread_and_restore():
    """install_shutdown_handlers invokes callback, chains to previous handler, and restores cleanly."""
    sig = signal.SIGTERM
    orig_handler = signal.getsignal(sig)
    events: list[str] = []

    def prev_handler(signum, frame):
        events.append(f"prev:{signum}")

    signal.signal(sig, prev_handler)
    try:
        restore = install_shutdown_handlers(
            lambda: events.append("shutdown"),
            signals=(sig,),
            chain=True,
        )
        installed = signal.getsignal(sig)
        assert callable(installed)
        assert installed is not prev_handler

        # Simulate signal delivery directly via the installed handler.
        installed(sig, None)
        assert events == ["shutdown", f"prev:{sig}"]

        # Restore is idempotent and puts prev_handler back.
        restore()
        restore()
        assert signal.getsignal(sig) is prev_handler
    finally:
        signal.signal(sig, orig_handler)


def test_install_shutdown_handlers_accepts_stop_object_and_rejects_invalid():
    """install_shutdown_handlers accepts an object with .stop() and rejects non-callables."""
    class Stoppable:
        def __init__(self):
            self.stopped = 0

        def stop(self):
            self.stopped += 1

    obj = Stoppable()
    sig = signal.SIGTERM
    orig = signal.getsignal(sig)
    try:
        restore = install_shutdown_handlers(obj, signals=(sig,), chain=False)
        installed = signal.getsignal(sig)
        installed(sig, None)
        assert obj.stopped == 1
        restore()
        assert signal.getsignal(sig) is orig
    finally:
        signal.signal(sig, orig)

    with pytest.raises(TypeError):
        install_shutdown_handlers("not-callable")


def test_install_shutdown_handlers_safe_in_background_thread():
    """Calling install_shutdown_handlers outside the main thread must be a safe no-op."""
    orig_term = signal.getsignal(signal.SIGTERM)
    errors: list[BaseException] = []
    restore_holder: list = []

    def bg():
        try:
            restore = install_shutdown_handlers(lambda: None)
            restore_holder.append(restore)
            restore()
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    thread = threading.Thread(target=bg)
    thread.start()
    thread.join(timeout=2.0)

    assert not errors
    assert len(restore_holder) == 1
    assert signal.getsignal(signal.SIGTERM) is orig_term


def test_flask_app_shutdown_and_multithreaded_clients(config_file, monkeypatch):
    """create_app() exposes idempotent shutdown without altering signals or breaking multi-threaded clients."""
    monkeypatch.setenv("TRAFFIC_ADMIN_USER", "admin")
    monkeypatch.setenv("TRAFFIC_ADMIN_PASSWORD", "ChangeMe!123")
    monkeypatch.delenv("TRAFFIC_DISABLE_WORKER", raising=False)

    orig_sigint = signal.getsignal(signal.SIGINT)
    orig_sigterm = signal.getsignal(signal.SIGTERM)

    from dashboard.app import create_app

    app = create_app(config_path=str(config_file), start_worker=False)
    app.config.update(TESTING=True)

    # create_app() must not overwrite pytest's or caller's signal handlers.
    assert signal.getsignal(signal.SIGINT) is orig_sigint
    assert signal.getsignal(signal.SIGTERM) is orig_sigterm

    errors: list[BaseException] = []

    def hit_healthz():
        client = app.test_client()
        for _ in range(10):
            try:
                resp = client.get("/healthz")
                assert resp.status_code == 200
            except BaseException as exc:  # pragma: no cover
                errors.append(exc)
                return

    threads = [threading.Thread(target=hit_healthz) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5.0)
    assert not errors

    shutdown = app.extensions["traffic"]["shutdown"]
    assert shutdown(timeout=2.0) is True
    assert shutdown(timeout=2.0) is True
