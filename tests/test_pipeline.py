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
    for key in (
        "timestamp",
        "detections",
        "tracks",
        "density",
        "violations",
        "emergencies",
        "signals",
        "stats",
        "detector",
    ):
        assert key in last

    assert last["detector"]["available"] is True
    assert last["detector"]["name"] == MODEL.name
    assert sum(item["density"]["total_vehicles"] for item in results) > 0
    assert last["density"]["total_vehicles"] == sum(
        last["density"]["lane_counts"].values()
    )
    assert last["signals"]["phase"] in ("GREEN", "YELLOW", "ALL_RED")
    assert system.db.ping()
    summary = system.db.summary()
    assert summary["average_lane_counts"], (
        "lane metrics should be persisted during processing"
    )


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
    summary = system.process_video_file(
        str(tiny_video), str(output), detection_interval=1
    )
    assert summary["frames_total"] == 8
    assert summary["frames_processed"] == 8
    assert summary["detector"]["available"] is True
    assert output.exists() and output.stat().st_size > 0

    capture = cv2.VideoCapture(str(output))
    assert capture.isOpened()
    frames = int(capture.get(cv2.CAP_PROP_FRAME_COUNT))
    capture.release()
    assert frames >= 8
