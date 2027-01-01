from __future__ import annotations

import time

import pytest

from tests.conftest import SAMPLE_VIDEO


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


def test_live_worker_gates_rendering_on_active_viewers(system, tiny_video, monkeypatch):
    import cv2

    from dashboard.worker import LiveWorker

    draw_calls = 0
    encode_calls = 0

    orig_draw = system.draw_complete_analysis
    orig_imencode = cv2.imencode

    def counted_draw(frame, results, *args, **kwargs):
        nonlocal draw_calls
        draw_calls += 1
        return orig_draw(frame, results, *args, **kwargs)

    def counted_imencode(*args, **kwargs):
        nonlocal encode_calls
        encode_calls += 1
        return orig_imencode(*args, **kwargs)

    monkeypatch.setattr(system, "draw_complete_analysis", counted_draw)
    monkeypatch.setattr(cv2, "imencode", counted_imencode)

    worker = LiveWorker(system, source=str(tiny_video), max_process_fps=5, stream_fps=15)
    worker.start()
    try:
        # Wait for startup bootstrap and a short idle window with 0 viewers.
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and (system.latest_frame_jpeg is None or worker.frames_read < 3):
            time.sleep(0.02)

        assert system.latest_frame_jpeg is not None
        assert worker.active_viewers == 0
        assert worker.status()["active_viewers"] == 0
        assert draw_calls <= 1
        assert encode_calls == 1

        first_frame_at = worker.last_frame_at
        first_frames_read = worker.frames_read
        time.sleep(0.45)

        # Still idle: frames keep advancing and last_frame_at stays fresh,
        # but rendering and JPEG encoding stay paused.
        assert worker.frames_read > first_frames_read
        assert worker.last_frame_at > first_frame_at
        assert worker.status()["last_frame_age_seconds"] is not None
        assert draw_calls <= 1
        assert encode_calls == 1

        # Connecting a viewer wakes rendering and JPEG encoding at stream_fps.
        assert worker.add_viewer() == 1
        assert worker.status()["active_viewers"] == 1
        time.sleep(0.45)
        assert encode_calls >= 3
        assert draw_calls >= 2

        # Disconnecting the viewer pauses rendering and encoding again.
        assert worker.remove_viewer() == 0
        assert worker.remove_viewer() == 0  # clamped at zero
        time.sleep(0.15)  # allow any in-flight tick to finish
        settled_draws = draw_calls
        settled_encodes = encode_calls
        time.sleep(0.45)
        assert draw_calls == settled_draws
        assert encode_calls == settled_encodes
    finally:
        worker.stop()


def test_live_worker_render_snapshot_on_demand(system, tiny_video):
    from dashboard.worker import LiveWorker

    worker = LiveWorker(system, source=str(tiny_video), max_process_fps=5, stream_fps=15)
    worker.start()
    try:
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and (worker.frames_read < 2 or system.latest_frame_jpeg is None):
            time.sleep(0.02)
        assert system.latest_frame_jpeg is not None

        # Clear the bootstrap JPEG while idle: _run() must not re-encode it.
        system.set_latest_jpeg(None)
        time.sleep(0.25)
        assert system.latest_frame_jpeg is None

        # On-demand snapshot renders from the latest raw frame and updates latest_frame_jpeg.
        jpeg = worker.render_snapshot()
        assert jpeg is not None
        assert jpeg.startswith(b"\xff\xd8")
        assert system.latest_frame_jpeg == jpeg
    finally:
        worker.stop()


def test_process_video_file_skips_render_without_output_path(system, tiny_video, tmp_path, monkeypatch):
    from main import SmartTrafficManagementSystem

    draw_calls = 0
    orig_draw = SmartTrafficManagementSystem.draw_complete_analysis

    def counted_draw(self, frame, results):
        nonlocal draw_calls
        draw_calls += 1
        return orig_draw(self, frame, results)

    monkeypatch.setattr(SmartTrafficManagementSystem, "draw_complete_analysis", counted_draw)

    summary = system.process_video_file(str(tiny_video), output_path=None, detection_interval=1)
    assert summary["frames_total"] == 8
    assert summary["frames_processed"] == 8
    assert draw_calls == 0

    output = tmp_path / "annotated.mp4"
    summary_with_output = system.process_video_file(str(tiny_video), output_path=str(output), detection_interval=1)
    assert summary_with_output["frames_total"] == 8
    assert summary_with_output["frames_processed"] == 8
    assert draw_calls == 8
    assert output.exists() and output.stat().st_size > 0


def test_run_system_skips_render_when_headless(system, tiny_video, monkeypatch):
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    system.config["loop_video"] = False
    system.config["detection_interval"] = 1

    process_calls = 0
    draw_calls = 0
    orig_process = system.process_frame
    orig_draw = system.draw_complete_analysis

    def counted_process(frame, *args, **kwargs):
        nonlocal process_calls
        process_calls += 1
        return orig_process(frame, *args, **kwargs)

    def counted_draw(frame, results, *args, **kwargs):
        nonlocal draw_calls
        draw_calls += 1
        return orig_draw(frame, results, *args, **kwargs)

    monkeypatch.setattr(system, "process_frame", counted_process)
    monkeypatch.setattr(system, "draw_complete_analysis", counted_draw)

    system.run_system(str(tiny_video))
    assert process_calls == 8
    assert draw_calls == 0

