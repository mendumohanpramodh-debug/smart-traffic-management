from __future__ import annotations

import json
import logging
import statistics
import threading
import time
from pathlib import Path

import numpy as np
import pytest

from core.persistence import AsyncPersistenceWriter, LaneMetricsEvent, SignalEvent
from detection.violations import ViolationDetector
from main import SmartTrafficManagementSystem
from signal_control.smart_signal import SmartSignalController
from tests.conftest import base_config


def _make_system(tmp_path: Path, *, persist: bool = True, async_persist: bool = True, queue_size: int | None = None):
    cfg = base_config(tmp_path)
    cfg["models"]["detector"] = "models/nonexistent.pt"
    cfg["models"]["fallback"] = ""
    cfg["lanes"] = {
        "north": {"name": "north", "region": [[0.0, 0.0], [0.5, 0.0], [0.5, 0.5], [0.0, 0.5]]},
        "east": {"name": "east", "region": [[0.5, 0.0], [1.0, 0.0], [1.0, 0.5], [0.5, 0.5]]},
        "south": {"name": "south", "region": [[0.5, 0.5], [1.0, 0.5], [1.0, 1.0], [0.5, 1.0]]},
        "west": {"name": "west", "region": [[0.0, 0.5], [0.5, 0.5], [0.5, 1.0], [0.0, 1.0]]},
    }
    cfg["stopline"] = {"enabled": True, "y": 0.65, "lane": "south", "y_by_lane": {}}
    cfg["footpath_regions"] = {"sidewalk": [[0.0, 0.0], [0.2, 0.0], [0.2, 0.2], [0.0, 0.2]]}
    system = SmartTrafficManagementSystem(
        config=cfg,
        setup_logs=False,
        persist=persist,
        async_persist=async_persist,
        persistence_queue_size=queue_size,
    )
    system.violation_detector.snapshot_dir = tmp_path / "violations"
    return system


def _percentile(values: list[float], pct: float) -> float:
    ordered = sorted(values)
    idx = min(len(ordered) - 1, int(round((pct / 100.0) * (len(ordered) - 1))))
    return ordered[idx]


def test_lock_free_concurrent_reads_during_500ms_inference(tmp_path):
    system = _make_system(tmp_path)
    frame = np.zeros((100, 100, 3), dtype=np.uint8)
    inference_started = threading.Event()

    def slow_detect(_frame):
        inference_started.set()
        time.sleep(0.5)
        return [{"bbox": [60, 60, 80, 80], "class_id": 2, "name": "car", "confidence": 0.9}]

    system.density_detector.detect = slow_detect

    try:
        # Seed initial published state so readers observe populated dicts.
        system.process_frame(frame, now=10.0)
        inference_started.clear()

        writer_done = threading.Event()

        def run_inference():
            system.process_frame(frame, now=11.0)
            writer_done.set()

        t_writer = threading.Thread(target=run_inference)
        t_writer.start()
        assert inference_started.wait(timeout=2.0)

        latencies_ms: list[float] = []
        errors: list[Exception] = []

        def reader():
            try:
                while not writer_done.is_set():
                    t0 = time.perf_counter()
                    snap = system.snapshot()
                    st = system.stats()
                    dt_ms = (time.perf_counter() - t0) * 1000.0
                    latencies_ms.append(dt_ms)
                    assert "frame_number" in snap
                    assert "frames_processed" in st
            except Exception as exc:
                errors.append(exc)

        readers = [threading.Thread(target=reader) for _ in range(4)]
        for r in readers:
            r.start()
        t_writer.join(timeout=5.0)
        for r in readers:
            r.join(timeout=2.0)

        assert not errors
        assert len(latencies_ms) >= 100
        p50 = statistics.median(latencies_ms)
        p95 = _percentile(latencies_ms, 95)
        assert p50 < 1.0, f"expected p50 < 1 ms, got {p50:.3f} ms"
        assert p95 < 1.0, f"expected p95 < 1 ms, got {p95:.3f} ms"
    finally:
        system.close()


def test_violation_burst_excludes_disk_and_db_io_from_process_frame(tmp_path, monkeypatch):
    system = _make_system(tmp_path, persist=True, async_persist=True)
    frame = np.zeros((100, 100, 3), dtype=np.uint8)

    # Initialize signal controller, then keep south RED by forcing north GREEN.
    system.signal_controller.update({"lane_counts": {"north": 1}}, now=9.0)
    system.signal_controller.force_green("north", duration=60.0, now=10.0)
    assert system.flush(timeout=5.0)

    # Create 4 vehicles with centroids above stop line (y=65) in south quadrant,
    # then move them across stop line with overlapping bboxes so IoU tracker links them.
    frame1_dets = [
        {"bbox": [55 + i * 10, 50, 63 + i * 10, 74], "class_id": 2, "name": "car", "confidence": 0.95}
        for i in range(4)
    ]
    frame2_dets = [
        {"bbox": [55 + i * 10, 56, 63 + i * 10, 80], "class_id": 2, "name": "car", "confidence": 0.95}
        for i in range(4)
    ]
    # Plus 2 footpath vehicles in top-left sidewalk region [0..20, 0..20].
    frame2_dets.extend(
        [
            {"bbox": [2, 2, 10, 10], "class_id": 3, "name": "motorcycle", "confidence": 0.9},
            {"bbox": [11, 2, 18, 10], "class_id": 3, "name": "motorcycle", "confidence": 0.9},
        ]
    )

    orig_write = ViolationDetector.write_snapshot
    orig_log_violation = system.db.log_violation

    def slow_write(path, img):
        time.sleep(0.05)
        return orig_write(path, img)

    def slow_log_violation(*args, **kwargs):
        time.sleep(0.05)
        return orig_log_violation(*args, **kwargs)

    monkeypatch.setattr(ViolationDetector, "write_snapshot", staticmethod(slow_write))
    monkeypatch.setattr(system.db, "log_violation", slow_log_violation)

    try:
        system.density_detector.detect = lambda _f: frame1_dets
        system.process_frame(frame, now=10.0)

        system.density_detector.detect = lambda _f: frame2_dets
        t0 = time.perf_counter()
        result = system.process_frame(frame, now=11.0)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0

        # 6 violations * (50ms imwrite + 50ms SQLite) = 600ms if synchronous.
        assert result["violations"]["total_violations"] == 6
        assert "pending_snapshots" not in result["violations"]
        # Snapshot must remain 100% JSON serializable.
        json.dumps(system.snapshot())
        assert elapsed_ms < 100.0, f"process_frame blocked on I/O: {elapsed_ms:.1f} ms"

        # Flushing drains all 6 JPEGs and all 6 SQLite rows.
        assert system.flush(timeout=5.0)
        rows = system.db.recent_violations(20)
        assert len(rows) == 6
        for row in rows:
            assert row["snapshot"] and Path(row["snapshot"]).exists()
    finally:
        system.close()


def test_flush_and_close_drain_all_event_types(tmp_path):
    system = _make_system(tmp_path, persist=True, async_persist=True)
    frame = np.zeros((100, 100, 3), dtype=np.uint8)

    system.signal_controller.update({"lane_counts": {"north": 1}}, now=9.0)
    system.signal_controller.force_green("north", duration=60.0, now=10.0)

    # Frame 1: vehicle before stop line (centroid y=62 < 65) + lane metrics trigger (now=10 >= 5.0).
    system.density_detector.detect = lambda _f: [
        {"bbox": [60, 50, 75, 74], "class_id": 2, "name": "car", "confidence": 0.95}
    ]
    system.process_frame(frame, now=10.0)

    # Frame 2: vehicle crosses stop line (centroid y=68 >= 65) -> RED_LIGHT + FOOTPATH violation.
    system.density_detector.detect = lambda _f: [
        {"bbox": [60, 56, 75, 80], "class_id": 2, "name": "car", "confidence": 0.95},
        {"bbox": [2, 2, 12, 12], "class_id": 3, "name": "motorcycle", "confidence": 0.9},
    ]
    system.process_frame(frame, now=16.0)

    assert system.close(timeout=5.0) is True
    # close() is idempotent.
    assert system.close(timeout=1.0) is True

    violations = system.db.recent_violations(10)
    assert len(violations) == 2
    assert {v["type"] for v in violations} == {"RED_LIGHT", "FOOTPATH"}
    for v in violations:
        assert Path(v["snapshot"]).exists()

    signals = system.db.recent_signals(10)
    assert len(signals) >= 1

    summary = system.db.summary()
    assert summary["average_lane_counts"]


def test_queue_overflow_logs_warning_and_drops_safely(tmp_path, caplog):
    system = _make_system(tmp_path, persist=True, async_persist=False)
    gate = threading.Event()
    in_write = threading.Event()
    orig_log_metrics = system.db.log_lane_metrics

    def blocking_metrics(counts, levels):
        in_write.set()
        gate.wait(timeout=5.0)
        orig_log_metrics(counts, levels)

    system.db.log_lane_metrics = blocking_metrics
    writer = AsyncPersistenceWriter(system.db, max_queue_size=3)
    try:
        with caplog.at_level(logging.WARNING, logger="traffic.persistence"):
            assert writer.enqueue(LaneMetricsEvent({"north": 1}, {"north": "CLEAR"})) is True
            assert in_write.wait(timeout=2.0)

            accepted = 0
            dropped = 0
            for i in range(10):
                ok = writer.enqueue(SignalEvent("north", "GREEN", "RED", f"burst-{i}", 5.0))
                if ok:
                    accepted += 1
                else:
                    dropped += 1

        assert accepted == 3
        assert dropped == 7
        assert writer.dropped_events == 7
        assert any("persistence queue full" in rec.message for rec in caplog.records)
    finally:
        gate.set()
        assert writer.close(timeout=5.0) is True

    # The 3 accepted signal events + 1 lane metrics event should all have been flushed cleanly.
    assert len(system.db.recent_signals(10)) == 3
    assert system.db.summary()["average_lane_counts"]


def test_offline_persist_false_bypasses_async_writer(tmp_path):
    system = _make_system(tmp_path, persist=False, async_persist=True)
    assert system.persistence_writer is None

    frame = np.zeros((100, 100, 3), dtype=np.uint8)
    system.signal_controller.force_green("north", duration=60.0, now=10.0)
    system.density_detector.detect = lambda _f: [
        {"bbox": [2, 2, 12, 12], "class_id": 3, "name": "motorcycle", "confidence": 0.9}
    ]
    res = system.process_frame(frame, now=10.0)
    assert res["violations"]["counts"]["footpath"] == 1
    assert system.flush(timeout=1.0) is True
    assert system.close(timeout=1.0) is True
    assert system.db.recent_violations(10) == []
    assert system.db.recent_signals(10) == []
    assert not (tmp_path / "violations").exists()


def test_direct_write_mode_persists_synchronously(tmp_path):
    system = _make_system(tmp_path, persist=True, async_persist=False)
    assert system.persistence_writer is None

    frame = np.zeros((100, 100, 3), dtype=np.uint8)
    system.signal_controller.force_green("north", duration=60.0, now=10.0)
    system.density_detector.detect = lambda _f: [
        {"bbox": [2, 2, 12, 12], "class_id": 3, "name": "motorcycle", "confidence": 0.9}
    ]
    system.process_frame(frame, now=10.0)

    # Immediately persisted without flush().
    rows = system.db.recent_violations(10)
    assert len(rows) == 1
    assert Path(rows[0]["snapshot"]).exists()
    assert len(system.db.recent_signals(10)) >= 1
    assert system.db.summary()["average_lane_counts"]


def test_signal_controller_thread_safety_and_callback_outside_lock():
    events = []
    errors = []

    def on_change(lane, prev, new, reason, duration):
        # Calling get_signal_status() inside on_change would deadlock if a non-reentrant
        # lock were held, and verifies callbacks execute cleanly with consistent state.
        status = controller.get_signal_status()
        assert status["phase"] in ("GREEN", "YELLOW", "ALL_RED")
        events.append((lane, prev, new, reason))

    controller = SmartSignalController(
        {
            "lanes": ["north", "east", "south", "west"],
            "signal": {"min_green": 1, "max_green": 5, "yellow": 1, "all_red": 1, "adaptive": True},
        },
        on_change=on_change,
    )

    stop = threading.Event()

    def updater():
        t = 100.0
        try:
            while not stop.is_set():
                controller.update({"lane_counts": {"north": 5, "east": 2, "south": 8, "west": 1}}, now=t)
                t += 0.5
        except Exception as exc:
            errors.append(exc)

    def operator():
        try:
            for lane in ("north", "east", "south", "west") * 10:
                controller.force_green(lane, duration=5.0, reason="test")
                controller.get_signal_status()
                controller.clear_emergency()
        except Exception as exc:
            errors.append(exc)
        finally:
            stop.set()

    t1 = threading.Thread(target=updater)
    t2 = threading.Thread(target=operator)
    t1.start()
    t2.start()
    t2.join(timeout=5.0)
    stop.set()
    t1.join(timeout=5.0)

    assert not errors
    assert len(events) > 0


def test_live_worker_stop_flushes_pending_writes(tmp_path):
    from dashboard.worker import LiveWorker

    system = _make_system(tmp_path, persist=True, async_persist=True)
    flushed = []
    orig_flush = system.flush

    def tracked_flush(timeout: float = 5.0) -> bool:
        flushed.append(timeout)
        return orig_flush(timeout=timeout)

    system.flush = tracked_flush
    worker = LiveWorker(system, source=str(tmp_path / "missing.mp4"))
    worker.stop(timeout=2.0)

    assert flushed == [2.0]
    system.close()
