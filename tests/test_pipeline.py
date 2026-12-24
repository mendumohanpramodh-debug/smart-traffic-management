from __future__ import annotations

import cv2
import pytest

from tests.conftest import MODEL, SAMPLE_VIDEO

pytestmark = pytest.mark.skipif(
    not MODEL.exists() or not SAMPLE_VIDEO.exists(),
    reason="model weights or sample video are not available",
)


def test_frame_pipeline_produces_analytics_and_persistence(system):
    capture = cv2.VideoCapture(str(SAMPLE_VIDEO))
    assert capture.isOpened()
    results = []
    for _ in range(12):
        ok, frame = capture.read()
        if not ok:
            break
        results.append(system.process_frame(frame))
    capture.release()

    assert len(results) >= 8
    last = results[-1]
    for key in ("timestamp", "detections", "tracks", "density", "violations", "emergencies", "signals", "stats", "detector"):
        assert key in last

    assert last["detector"]["available"] is True
    assert last["detector"]["name"] == MODEL.name
    assert sum(item["density"]["total_vehicles"] for item in results) > 0
    assert last["density"]["total_vehicles"] == sum(last["density"]["lane_counts"].values())
    assert last["signals"]["phase"] in ("GREEN", "YELLOW", "ALL_RED")
    assert system.db.ping()
    summary = system.db.summary()
    assert summary["average_lane_counts"], "lane metrics should be persisted during processing"


def test_rendering_returns_a_frame_with_the_same_shape(system):
    capture = cv2.VideoCapture(str(SAMPLE_VIDEO))
    ok, frame = capture.read()
    capture.release()
    assert ok
    results, annotated = system.process_and_render(frame)
    assert annotated.shape == frame.shape
    assert results["frame_number"] == 1


def test_offline_video_processing_writes_an_output(system, tiny_video, tmp_path):
    output = tmp_path / "annotated.mp4"
    summary = system.process_video_file(str(tiny_video), str(output), detection_interval=1)
    assert summary["frames_total"] == 8
    assert summary["frames_processed"] == 8
    assert summary["detector"]["available"] is True
    assert output.exists() and output.stat().st_size > 0

    capture = cv2.VideoCapture(str(output))
    assert capture.isOpened()
    frames = int(capture.get(cv2.CAP_PROP_FRAME_COUNT))
    capture.release()
    assert frames >= 8


def test_process_video_file_reuses_detectors_without_reloading_yolo(system, tiny_video, tmp_path, monkeypatch):
    import detection.base_detector as base_detector_mod
    import detection.emergency as emergency_mod

    yolo_calls = []

    def fail_yolo(*args, **kwargs):
        yolo_calls.append((args, kwargs))
        raise AssertionError("YOLO should not be invoked during process_video_file")

    monkeypatch.setattr(base_detector_mod, "YOLO", fail_yolo)
    monkeypatch.setattr(emergency_mod, "YOLO", fail_yolo)

    output = tmp_path / "reused.mp4"
    summary = system.process_video_file(str(tiny_video), str(output), detection_interval=2)
    assert yolo_calls == []
    assert summary["frames_total"] == 8
    assert summary["frames_processed"] == 4
    assert summary["detector"]["available"] is True


def test_process_video_file_isolates_live_state_and_database(system, tiny_video, tmp_path):
    capture = cv2.VideoCapture(str(SAMPLE_VIDEO))
    ok, frame = capture.read()
    capture.release()
    assert ok
    system.process_frame(frame, now=100.0)

    before_frame_count = system.frame_count
    before_frames_processed = system.frames_processed
    before_stats = system.stats()
    before_tracks = list(system.tracker.active())
    before_signal_status = system.signal_controller.get_signal_status(now=100.0)
    before_db_summary = system.db.summary()
    before_violations = system.db.recent_violations(50)
    before_signals = system.db.recent_signals(50)

    output = tmp_path / "isolated.mp4"
    summary = system.process_video_file(str(tiny_video), str(output), detection_interval=1)
    assert summary["frames_total"] == 8
    assert summary["frames_processed"] == 8

    assert system.frame_count == before_frame_count
    assert system.frames_processed == before_frames_processed
    assert system.stats() == before_stats
    assert [t.track_id for t in system.tracker.active()] == [t.track_id for t in before_tracks]
    after_signal_status = system.signal_controller.get_signal_status(now=100.0)
    assert after_signal_status["green_lane"] == before_signal_status["green_lane"]
    assert after_signal_status["phase"] == before_signal_status["phase"]
    assert after_signal_status["signals"] == before_signal_status["signals"]
    assert system.db.summary() == before_db_summary
    assert system.db.recent_violations(50) == before_violations
    assert system.db.recent_signals(50) == before_signals


def test_live_worker_and_offline_upload_run_concurrently(system, tiny_video, tmp_path):
    import threading
    import time

    from dashboard.worker import LiveWorker

    worker = LiveWorker(system, source=str(SAMPLE_VIDEO), max_process_fps=5, stream_fps=10)
    errors: list[Exception] = []
    summaries: list[dict] = []

    def run_offline():
        try:
            out = tmp_path / "concurrent_out.mp4"
            summaries.append(system.process_video_file(str(tiny_video), str(out), detection_interval=1))
        except Exception as exc:
            errors.append(exc)

    worker.start()
    try:
        t = threading.Thread(target=run_offline)
        t.start()
        t.join(timeout=30.0)
        assert not t.is_alive(), "offline upload timed out"
        time.sleep(0.5)
    finally:
        worker.stop()

    assert errors == []
    assert len(summaries) == 1
    assert summaries[0]["frames_total"] == 8
    assert summaries[0]["frames_processed"] == 8
    assert worker.frames_processed >= 1
    assert worker.status()["last_error"] == ""
