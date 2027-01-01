"""Concurrency and lock-contention regression tests for SmartTrafficManagementSystem."""

from __future__ import annotations

import threading
import time

import numpy as np

from tests.conftest import login, page_csrf


def _blank_frame() -> np.ndarray:
    return np.zeros((240, 320, 3), dtype=np.uint8)


def _percentile(values: list[float], pct: float) -> float:
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round((pct / 100.0) * (len(ordered) - 1)))))
    return ordered[idx]


def test_readers_do_not_stall_during_slow_detection(system, monkeypatch):
    """snapshot(), stats(), set_latest_jpeg(), and signal overrides must not block during detect()."""
    detect_entered = threading.Event()
    release_detect = threading.Event()

    def slow_detect(frame):
        detect_entered.set()
        release_detect.wait(timeout=2.0)
        return []

    monkeypatch.setattr(system.density_detector, "detect", slow_detect)
    monkeypatch.setattr(system.db, "log_signal_event", lambda *args, **kwargs: None)

    worker_error: list[BaseException] = []

    def run_frame():
        try:
            system.process_frame(_blank_frame(), now=10.0)
        except BaseException as exc:  # pragma: no cover
            worker_error.append(exc)

    thread = threading.Thread(target=run_frame)
    thread.start()
    try:
        assert detect_entered.wait(timeout=2.0), "detect() was not entered"

        t0 = time.perf_counter()
        snap = system.snapshot()
        snap_ms = (time.perf_counter() - t0) * 1000.0

        t0 = time.perf_counter()
        st = system.stats()
        stats_ms = (time.perf_counter() - t0) * 1000.0

        t0 = time.perf_counter()
        system.set_latest_jpeg(b"fake-jpeg")
        jpeg_ms = (time.perf_counter() - t0) * 1000.0

        t0 = time.perf_counter()
        system.signal_controller.force_green("east", duration=15.0, reason="test override", now=10.0)
        sig_status = system.signal_controller.get_signal_status(now=10.0)
        system.signal_controller.clear_emergency(now=11.0)
        override_ms = (time.perf_counter() - t0) * 1000.0

        assert isinstance(snap, dict)
        assert isinstance(st, dict)
        assert sig_status["green_lane"] == "east"
        assert snap_ms < 50.0, f"snapshot() stalled for {snap_ms:.1f} ms"
        assert stats_ms < 50.0, f"stats() stalled for {stats_ms:.1f} ms"
        assert jpeg_ms < 50.0, f"set_latest_jpeg() stalled for {jpeg_ms:.1f} ms"
        assert override_ms < 50.0, f"override/signal read stalled for {override_ms:.1f} ms"
    finally:
        release_detect.set()
        thread.join(timeout=3.0)

    assert not worker_error
    assert system.stats()["frames_processed"] == 1


def test_readers_do_not_stall_during_violation_io_or_db_persistence(system, monkeypatch):
    """Violation snapshot I/O and SQLite persistence must run outside self._lock."""
    monkeypatch.setattr(system.density_detector, "detect", lambda frame: [])

    analyze_entered = threading.Event()
    release_analyze = threading.Event()
    persist_entered = threading.Event()
    release_persist = threading.Event()

    orig_analyze = system.violation_detector.analyze
    orig_log_batch = system.db.log_frame_batch

    def slow_analyze(*args, **kwargs):
        analyze_entered.set()
        release_analyze.wait(timeout=2.0)
        return orig_analyze(*args, **kwargs)

    def slow_log_batch(*args, **kwargs):
        persist_entered.set()
        release_persist.wait(timeout=2.0)
        return orig_log_batch(*args, **kwargs)

    monkeypatch.setattr(system.violation_detector, "analyze", slow_analyze)
    monkeypatch.setattr(system.db, "log_frame_batch", slow_log_batch)

    thread = threading.Thread(target=lambda: system.process_frame(_blank_frame(), now=10.0))
    thread.start()
    try:
        assert analyze_entered.wait(timeout=2.0), "violation analyze() was not entered"
        t0 = time.perf_counter()
        system.snapshot()
        system.stats()
        analyze_wait_ms = (time.perf_counter() - t0) * 1000.0
        assert analyze_wait_ms < 50.0, f"readers stalled during violation analyze: {analyze_wait_ms:.1f} ms"
        release_analyze.set()

        assert persist_entered.wait(timeout=2.0), "db.log_frame_batch() was not entered"
        t0 = time.perf_counter()
        system.snapshot()
        system.stats()
        persist_wait_ms = (time.perf_counter() - t0) * 1000.0
        assert persist_wait_ms < 50.0, f"readers stalled during DB persistence: {persist_wait_ms:.1f} ms"
    finally:
        release_analyze.set()
        release_persist.set()
        thread.join(timeout=3.0)


def test_process_frame_persists_synchronously_before_returning(system, monkeypatch):
    """process_frame(persist=True) must write violations, signal events, and lane metrics before returning."""
    monkeypatch.setattr(system.density_detector, "detect", lambda frame: [])
    monkeypatch.setattr(
        system.violation_detector,
        "analyze",
        lambda *args, **kwargs: {
            "red_light_violations": [
                {
                    "lane_id": "north",
                    "vehicle_class": "car",
                    "confidence": 0.91,
                    "bbox": [10, 10, 50, 50],
                    "track_id": 7,
                    "snapshot": None,
                }
            ],
            "footpath_violations": [],
            "helmet_violations": [],
            "total_violations": 1,
        },
    )

    result = system.process_frame(_blank_frame(), now=10.0, persist=True)
    assert result["frame_number"] == 1

    violations = system.db.recent_violations(10)
    signals = system.db.recent_signals(10)
    summary = system.db.summary()

    assert len(violations) == 1
    assert violations[0]["type"] == "RED_LIGHT"
    assert violations[0]["lane_id"] == "north"
    assert len(signals) >= 1
    assert summary["average_lane_counts"]


def test_concurrent_process_frame_calls_are_serialized(system, monkeypatch):
    """Concurrent process_frame calls must serialize detector/tracker access via _pipeline_lock."""
    in_flight = 0
    max_in_flight = 0
    guard = threading.Lock()

    def tracked_detect(frame):
        nonlocal in_flight, max_in_flight
        with guard:
            in_flight += 1
            max_in_flight = max(max_in_flight, in_flight)
        time.sleep(0.05)
        with guard:
            in_flight -= 1
        return []

    monkeypatch.setattr(system.density_detector, "detect", tracked_detect)

    threads = [
        threading.Thread(target=lambda idx=i: system.process_frame(_blank_frame(), now=10.0 + idx))
        for i in range(4)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5.0)

    assert max_in_flight == 1
    assert system.stats()["frames_processed"] == 4


def test_reader_wait_benchmark_under_5ms_p95(system, monkeypatch):
    """With a 500 ms simulated detector, concurrent readers must stay well below 5 ms at p50 and p95."""
    detect_started = threading.Event()

    def slow_detect(frame):
        detect_started.set()
        time.sleep(0.5)
        return []

    monkeypatch.setattr(system.density_detector, "detect", slow_detect)

    # Warm up one fast snapshot first? No, run directly so latest_results starts empty and gets swapped.
    worker = threading.Thread(target=lambda: system.process_frame(_blank_frame(), now=10.0))
    worker.start()
    assert detect_started.wait(timeout=2.0)

    snapshot_latencies: list[float] = []
    stats_latencies: list[float] = []
    jpeg_latencies: list[float] = []

    while worker.is_alive() and len(snapshot_latencies) < 40:
        t0 = time.perf_counter()
        system.snapshot()
        snapshot_latencies.append((time.perf_counter() - t0) * 1000.0)

        t0 = time.perf_counter()
        system.stats()
        stats_latencies.append((time.perf_counter() - t0) * 1000.0)

        t0 = time.perf_counter()
        system.set_latest_jpeg(b"jpeg-bytes")
        jpeg_latencies.append((time.perf_counter() - t0) * 1000.0)
        time.sleep(0.005)

    worker.join(timeout=3.0)

    assert len(snapshot_latencies) >= 20
    for name, samples in (
        ("snapshot", snapshot_latencies),
        ("stats", stats_latencies),
        ("set_latest_jpeg", jpeg_latencies),
    ):
        p50 = _percentile(samples, 50)
        p95 = _percentile(samples, 95)
        assert p50 < 5.0, f"{name} p50={p50:.2f} ms >= 5 ms"
        assert p95 < 5.0, f"{name} p95={p95:.2f} ms >= 5 ms"


def test_concurrent_flask_endpoints_and_overrides_under_live_inference(app, monkeypatch):
    """Concurrent API reads and signal overrides must succeed cleanly while process_frame runs."""
    system = app.extensions["traffic"]["system"]
    monkeypatch.setattr(
        system.density_detector,
        "detect",
        lambda frame: (time.sleep(0.08), [])[1],
    )

    stop_event = threading.Event()
    errors: list[BaseException] = []

    def inference_loop():
        while not stop_event.is_set():
            try:
                system.process_frame(_blank_frame(), now=None)
            except BaseException as exc:  # pragma: no cover
                errors.append(exc)
                break

    def api_reader_loop():
        client = app.test_client()
        headers = {"X-API-Key": "test-api-key"}
        endpoints = ("/api/stats", "/api/violations", "/api/status", "/api/signals", "/metrics")
        for _ in range(15):
            for path in endpoints:
                try:
                    t0 = time.perf_counter()
                    resp = client.get(path, headers=headers)
                    elapsed_ms = (time.perf_counter() - t0) * 1000.0
                    assert resp.status_code == 200, f"{path} returned {resp.status_code}"
                    assert elapsed_ms < 250.0, f"{path} took {elapsed_ms:.1f} ms"
                except BaseException as exc:  # pragma: no cover
                    errors.append(exc)
                    return

    def override_loop():
        client = app.test_client()
        login(client)
        token = page_csrf(client)
        for lane in ("north", "east", "south", "west"):
            try:
                resp = client.post(
                    "/api/override",
                    json={"lane": lane, "duration": 10},
                    headers={"X-CSRF-Token": token},
                )
                assert resp.status_code == 200, resp.get_data(as_text=True)
                assert resp.json["signals"]["signals"][lane]["state"] == "GREEN"

                cleared = client.post(
                    "/api/override/clear",
                    json={},
                    headers={"X-CSRF-Token": token},
                )
                assert cleared.status_code == 200, cleared.get_data(as_text=True)
            except BaseException as exc:  # pragma: no cover
                errors.append(exc)
                return

    worker = threading.Thread(target=inference_loop)
    reader = threading.Thread(target=api_reader_loop)
    overrider = threading.Thread(target=override_loop)

    worker.start()
    reader.start()
    overrider.start()

    reader.join(timeout=15.0)
    overrider.join(timeout=15.0)
    stop_event.set()
    worker.join(timeout=5.0)

    assert not errors, f"concurrent API errors: {errors}"


def test_pipeline_lock_released_during_batched_db_persistence(system, monkeypatch):
    """process_frame() must release _pipeline_lock before executing db.log_frame_batch()."""
    monkeypatch.setattr(system.density_detector, "detect", lambda frame: [])
    orig_batch = system.db.log_frame_batch
    lock_was_free: list[bool] = []

    def check_lock_batch(*args, **kwargs):
        acquired = system._pipeline_lock.acquire(blocking=False)
        if acquired:
            system._pipeline_lock.release()
        lock_was_free.append(acquired)
        return orig_batch(*args, **kwargs)

    monkeypatch.setattr(system.db, "log_frame_batch", check_lock_batch)
    system.process_frame(_blank_frame(), now=10.0, persist=True)
    assert lock_was_free == [True]


def test_process_video_file_creates_zero_violation_snapshots(system, tiny_video, tmp_path, monkeypatch):
    """Offline process_video_file() must not write database rows or orphaned JPEG files in data/violations/."""
    from core.config import project_path

    violations_dir = project_path("data/violations")
    before_files = set(violations_dir.iterdir()) if violations_dir.exists() else set()

    # Configure a footpath covering the entire frame and force a crossing detection so violations fire.
    system.config["footpath_regions"] = {"sidewalk": [[0, 0], [1, 0], [1, 1], [0, 1]]}
    frame_idx = 0

    def fake_detect(frame):
        nonlocal frame_idx
        frame_idx += 1
        y1 = 80 + frame_idx * 25
        return [{"bbox": [180, y1, 240, y1 + 40], "class_id": 2, "name": "car", "confidence": 0.92}]

    monkeypatch.setattr(system.density_detector, "detect", fake_detect)

    output = tmp_path / "offline_out.mp4"
    summary = system.process_video_file(str(tiny_video), str(output), detection_interval=1)
    assert summary["frames_processed"] == 8
    assert summary["violations_total"] >= 1
    assert system.db.recent_violations(10) == []

    after_files = set(violations_dir.iterdir()) if violations_dir.exists() else set()
    assert after_files == before_files, f"offline run created orphaned snapshot files: {after_files - before_files}"


def test_live_process_frame_writes_snapshots_asynchronously_and_flushes(system, tmp_path, monkeypatch):
    """Live process_frame(persist=True) enqueues violation snapshots asynchronously and flush_snapshots() drains them."""
    from pathlib import Path

    snap_dir = tmp_path / "live_snaps"
    system.violation_detector.snapshot_dir = snap_dir
    system.violation_detector._snapshot_dir_ready = False
    system.config["footpath_regions"] = {"sidewalk": [[0, 0], [1, 0], [1, 1], [0, 1]]}

    monkeypatch.setattr(
        system.density_detector,
        "detect",
        lambda frame: [{"bbox": [20, 20, 80, 80], "class_id": 2, "name": "car", "confidence": 0.95}],
    )

    try:
        result = system.process_frame(_blank_frame(), now=10.0, persist=True)
        assert result["violations"]["counts"]["footpath"] == 1
        snap_path = result["violations"]["footpath_violations"][0]["snapshot"]
        assert snap_path is not None

        # Database row is already persisted synchronously.
        rows = system.db.recent_violations(10)
        assert len(rows) == 1
        assert rows[0]["snapshot"] == snap_path

        # Flushing snapshots guarantees the background writer has finished writing the JPEG.
        assert system.flush_snapshots(timeout=5.0) is True
        assert Path(snap_path).exists()
        assert Path(snap_path).stat().st_size > 0
    finally:
        system.close(timeout=5.0)
