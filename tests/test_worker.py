from __future__ import annotations

import time

import pytest

from tests.conftest import SAMPLE_VIDEO


@pytest.mark.skipif(not SAMPLE_VIDEO.exists(), reason="sample video is not available")
def test_live_worker_paces_file_playback(system, monkeypatch):
    from dashboard.worker import LiveWorker

    # Stub process_frame so the test measures LiveWorker's file-playback pacing
    # rather than CPU-only YOLO11 cold-start inference latency.
    monkeypatch.setattr(system, "process_frame", lambda frame: {})

    worker = LiveWorker(system, source=str(SAMPLE_VIDEO), max_process_fps=5, stream_fps=10)
    worker.start()
    try:
        deadline = time.monotonic() + 5.0
        while worker.frames_processed < 1 and not worker.last_error and time.monotonic() < deadline:
            time.sleep(0.02)
        assert worker.frames_processed >= 1, f"worker did not process initial frame (last_error={worker.last_error!r})"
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
