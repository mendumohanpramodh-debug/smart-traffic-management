from __future__ import annotations

import re
import time

import numpy as np


def test_draw_complete_analysis_include_hud_option(system):
    frame = np.zeros((360, 640, 3), dtype=np.uint8)
    results = system.process_frame(frame, persist=False)

    with_hud = system.draw_complete_analysis(frame.copy(), results)
    without_hud = system.draw_complete_analysis(
        frame.copy(), results, include_hud=False
    )

    assert with_hud.shape == frame.shape
    assert without_hud.shape == frame.shape

    # Bottom-left HUD text block sits at y in [height - 62 - 14, height - 8] and x >= 10.
    hud_slice_with = with_hud[360 - 76 :, :420]
    hud_slice_without = without_hud[360 - 76 :, :420]

    # When include_hud=True, white HUD text pixels are drawn over the bottom-left region.
    diff = np.abs(hud_slice_with.astype(np.int16) - hud_slice_without.astype(np.int16))
    assert int(np.count_nonzero(diff)) > 200

    # Top portion of the frame (signal status / lane overlays) should be identical.
    assert np.array_equal(with_hud[:160, :], without_hud[:160, :])


def test_live_worker_omits_burned_in_hud(system, tiny_video, monkeypatch):
    from dashboard.worker import LiveWorker

    calls: list[dict] = []
    original_draw = system.draw_complete_analysis

    def spy_draw(frame, results, include_hud=True):
        calls.append({"include_hud": include_hud})
        return original_draw(frame, results, include_hud=include_hud)

    monkeypatch.setattr(system, "draw_complete_analysis", spy_draw)

    worker = LiveWorker(
        system, source=str(tiny_video), max_process_fps=10.0, stream_fps=15.0
    )
    worker.start()
    try:
        deadline = time.monotonic() + 3.0
        while not calls and time.monotonic() < deadline:
            time.sleep(0.05)
    finally:
        worker.stop()

    assert calls, "expected LiveWorker to render at least one frame"
    assert all(call["include_hud"] is False for call in calls)


def test_process_frame_reports_zero_fps_when_detector_unavailable(system, monkeypatch):
    monkeypatch.setattr(system.density_detector, "model", None)
    assert system.density_detector.available is False

    frame = np.zeros((240, 320, 3), dtype=np.uint8)
    for _ in range(5):
        results = system.process_frame(frame, persist=False)
        assert results["detector"]["available"] is False
        assert results["stats"]["fps"] == 0.0
        assert system.stats()["fps"] == 0.0
        assert system._fps_window == []


def test_process_frame_reports_positive_fps_when_detector_available(
    system, monkeypatch
):
    monkeypatch.setattr(
        type(system.density_detector), "available", property(lambda self: True)
    )
    monkeypatch.setattr(system.density_detector, "detect", lambda frame: [])

    frame = np.zeros((240, 320, 3), dtype=np.uint8)
    results = system.process_frame(frame, persist=False)
    assert results["detector"]["available"] is True
    assert results["stats"]["fps"] > 0.0
    assert len(system._fps_window) == 1


def test_api_stats_reports_zero_fps_and_unavailable_detector(
    admin_client, app, monkeypatch
):
    system = app.extensions["traffic"]["system"]
    monkeypatch.setattr(system.density_detector, "model", None)
    system.density_detector.load_error = "no model file found"

    frame = np.zeros((240, 320, 3), dtype=np.uint8)
    system.process_frame(frame, persist=False)

    resp = admin_client.get("/api/stats")
    assert resp.status_code == 200
    data = resp.json
    assert data["fps"] == 0.0
    assert data["detector"]["available"] is False
    assert data["detector"]["error"] == "no model file found"


def test_index_renders_degraded_banner_and_static_video_meta(
    admin_client, app, monkeypatch
):
    system = app.extensions["traffic"]["system"]

    # Case 1: detector unavailable -> degraded banner visible, DEGRADED badge rendered
    monkeypatch.setattr(system.density_detector, "model", None)
    system.density_detector.load_error = "weights missing in models/"
    html_degraded = admin_client.get("/").get_data(as_text=True)

    assert 'id="degraded-banner"' in html_degraded
    assert 'class="banner banner-degraded"' in html_degraded
    assert 'role="status" aria-live="off"' in html_degraded
    assert "Automated detection offline" in html_degraded
    assert "weights missing in models/" in html_degraded
    assert (
        '<span id="live-badge" class="badge badge-degraded">DEGRADED</span>'
        in html_degraded
    )

    # .video-meta must be rendered after .video-wrap closes and before .legend
    wrap_start = html_degraded.index('<div class="video-wrap">')
    wrap_end = html_degraded.index("</div>", wrap_start)
    meta_start = html_degraded.index('<div class="video-meta">')
    legend_start = html_degraded.index('<div class="legend">')
    assert wrap_end < meta_start < legend_start

    # Case 2: detector available -> degraded banner hidden, LIVE badge rendered
    monkeypatch.setattr(
        type(system.density_detector), "available", property(lambda self: True)
    )
    html_live = admin_client.get("/").get_data(as_text=True)
    assert 'class="banner banner-degraded hidden"' in html_live
    assert '<span id="live-badge" class="badge badge-live">LIVE</span>' in html_live

    # CSS defines degraded tokens and static .video-meta (no position: absolute)
    css = admin_client.get("/static/css/style.css").get_data(as_text=True)
    assert ".dot.degraded" in css
    assert ".badge-degraded" in css
    assert ".banner-degraded" in css
    meta_rule = re.search(r"(?m)^\.video-meta\s*\{([^}]*)\}", css)
    assert meta_rule is not None
    assert "position" not in meta_rule.group(1)
