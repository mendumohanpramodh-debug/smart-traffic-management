from __future__ import annotations

import json
import re
from datetime import datetime

import cv2
import numpy as np
import pytest

from tests.conftest import MODEL, SAMPLE_VIDEO

UTC_ISO_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+00:00$")

requires_model = pytest.mark.skipif(
    not MODEL.exists() or not SAMPLE_VIDEO.exists(),
    reason="model weights or sample video are not available",
)


@requires_model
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


@requires_model
def test_rendering_returns_a_frame_with_the_same_shape(system):
    capture = cv2.VideoCapture(str(SAMPLE_VIDEO))
    ok, frame = capture.read()
    capture.release()
    assert ok
    results, annotated = system.process_and_render(frame)
    assert annotated.shape == frame.shape
    assert results["frame_number"] == 1


@requires_model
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


def _assert_utc_iso_timestamp(value: str) -> None:
    assert UTC_ISO_RE.fullmatch(value), f"unexpected timestamp format: {value!r}"
    parsed = datetime.fromisoformat(value)
    assert parsed.utcoffset() is not None
    assert parsed.utcoffset().total_seconds() == 0


def test_pipeline_timestamps_use_utc_now_format(config_dict, tmp_path, monkeypatch):
    import main as main_mod

    monkeypatch.setattr(main_mod, "project_path", lambda *parts: tmp_path.joinpath(*parts))

    app = main_mod.SmartTrafficManagementSystem(config=config_dict, setup_logs=False, persist=False)
    _assert_utc_iso_timestamp(app.stats()["start_time"])

    frame = np.zeros((100, 100, 3), dtype=np.uint8)
    result = app.process_frame(frame, persist=False)
    _assert_utc_iso_timestamp(result["timestamp"])

    app.save_final_statistics()
    stat_files = list((tmp_path / "output").glob("system_stats_*.json"))
    assert len(stat_files) == 1
    saved = json.loads(stat_files[0].read_text(encoding="utf-8"))
    _assert_utc_iso_timestamp(saved["end_time"])

    sentinel = "2026-01-02T03:04:05+00:00"
    monkeypatch.setattr(main_mod, "utc_now", lambda: sentinel)
    patched_app = main_mod.SmartTrafficManagementSystem(config=config_dict, setup_logs=False, persist=False)
    assert patched_app.stats()["start_time"] == sentinel
    assert patched_app.process_frame(frame, persist=False)["timestamp"] == sentinel
    patched_app.save_final_statistics()
    latest_file = max((tmp_path / "output").glob("system_stats_*.json"), key=lambda p: p.stat().st_mtime_ns)
    assert json.loads(latest_file.read_text(encoding="utf-8"))["end_time"] == sentinel

