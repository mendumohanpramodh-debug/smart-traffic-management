from __future__ import annotations

import time

import pytest

from tests.conftest import SAMPLE_VIDEO


@pytest.mark.skipif(not SAMPLE_VIDEO.exists(), reason="sample video is not available")
def test_live_worker_paces_file_playback(system):
    from dashboard.worker import LiveWorker

    worker = LiveWorker(
        system, source=str(SAMPLE_VIDEO), max_process_fps=5, stream_fps=10
    )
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
