from __future__ import annotations

import numpy as np
import pytest

from detection.camera_health import (
    CameraHealthConfig,
    CameraHealthMonitor,
    CameraHealthStatus,
)


def _textured_frame(seed: int, height: int = 180, width: int = 320, channels: int = 3) -> np.ndarray:
    """Generate a high-contrast textured frame that varies with ``seed``."""
    rng = np.random.default_rng(seed)
    if channels == 1:
        frame = rng.integers(30, 225, size=(height, width), dtype=np.uint8)
    else:
        frame = rng.integers(30, 225, size=(height, width, channels), dtype=np.uint8)
    # Add a moving bright block to simulate scene motion with sharp edges.
    offset = (seed * 17) % (width - 40)
    frame[40:120, offset : offset + 40] = 250
    return frame


def test_healthy_textured_moving_frames_bgr_and_grayscale():
    monitor = CameraHealthMonitor()

    for idx in range(5):
        status = monitor.inspect(_textured_frame(idx), now=100.0 + idx)
        assert isinstance(status, CameraHealthStatus)
        assert status.healthy is True
        assert status.state == "ok"
        assert status.issues == []
        assert status.brightness > monitor.config.black_luma_threshold
        assert status.blur_score >= monitor.config.blur_variance_threshold
        assert status.consecutive_black == 0
        assert status.consecutive_frozen == 0
        assert status.frames_inspected == idx + 1
        assert status.timestamp == pytest.approx(100.0 + idx)

    # Grayscale (2D) frames are also supported directly.
    gray_monitor = CameraHealthMonitor()
    for idx in range(3):
        status = gray_monitor.inspect(_textured_frame(idx + 10, channels=1), now=200.0 + idx)
        assert status.healthy is True
        assert status.state == "ok"
        assert status.issues == []
        assert status.frames_inspected == idx + 1


def test_sustained_black_frames_trigger_black_frame_fault():
    cfg = CameraHealthConfig(black_luma_threshold=12.0, black_frame_limit=5, freeze_frame_limit=20)
    monitor = CameraHealthMonitor(cfg)
    black = np.zeros((180, 320, 3), dtype=np.uint8)

    for idx in range(1, cfg.black_frame_limit):
        status = monitor.inspect(black, now=float(idx))
        assert status.consecutive_black == idx
        assert status.state == "ok"
        assert status.healthy is True
        assert "black_frame" not in status.issues

    fault = monitor.inspect(black, now=5.0)
    assert fault.consecutive_black == cfg.black_frame_limit
    assert fault.healthy is False
    assert fault.state == "fault"
    assert "black_frame" in fault.issues
    assert fault.brightness == pytest.approx(0.0)


def test_identical_repeated_frames_trigger_frozen_feed_fault():
    cfg = CameraHealthConfig(freeze_diff_threshold=1.0, freeze_frame_limit=15)
    monitor = CameraHealthMonitor(cfg)
    still = _textured_frame(42)

    first = monitor.inspect(still, now=1.0)
    assert first.state == "ok"
    assert first.consecutive_frozen == 0

    for idx in range(1, cfg.freeze_frame_limit):
        status = monitor.inspect(still, now=1.0 + idx)
        assert status.consecutive_frozen == idx
        assert status.state == "ok"
        assert status.healthy is True

    frozen = monitor.inspect(still, now=20.0)
    assert frozen.consecutive_frozen == cfg.freeze_frame_limit
    assert frozen.healthy is False
    assert frozen.state == "fault"
    assert "frozen_feed" in frozen.issues


def test_uniform_and_blurred_frames_trigger_blur_or_occluded():
    cfg = CameraHealthConfig(blur_variance_threshold=15.0)
    monitor = CameraHealthMonitor(cfg)

    # Uniform bright gray frame simulates an occluded/covered lens.
    uniform = np.full((180, 320, 3), 128, dtype=np.uint8)
    status = monitor.inspect(uniform, now=10.0)
    assert status.healthy is False
    assert status.state == "degraded"
    assert status.issues == ["blur_or_occluded"]
    assert status.brightness == pytest.approx(128.0)
    assert status.blur_score == pytest.approx(0.0)

    # Smooth linear gradient also has near-zero Laplacian variance.
    ramp = np.tile(np.linspace(40, 200, 320, dtype=np.uint8), (180, 1))
    status_ramp = monitor.inspect(ramp, now=11.0)
    assert status_ramp.healthy is False
    assert status_ramp.state == "degraded"
    assert "blur_or_occluded" in status_ramp.issues
    assert status_ramp.blur_score < cfg.blur_variance_threshold


def test_automatic_recovery_when_healthy_frames_resume():
    cfg = CameraHealthConfig(black_frame_limit=3, freeze_frame_limit=3)
    monitor = CameraHealthMonitor(cfg)

    # 1. Trigger black_frame fault, then recover.
    black = np.zeros((120, 160, 3), dtype=np.uint8)
    for idx in range(3):
        status = monitor.inspect(black, now=float(idx))
    assert status.state == "fault"
    assert "black_frame" in status.issues

    recovered = monitor.inspect(_textured_frame(1, 120, 160), now=10.0)
    assert recovered.healthy is True
    assert recovered.state == "ok"
    assert recovered.issues == []
    assert recovered.consecutive_black == 0
    assert recovered.consecutive_frozen == 0

    # 2. Trigger frozen_feed fault, then recover with a different moving frame.
    still = _textured_frame(2, 120, 160)
    for idx in range(4):
        status = monitor.inspect(still, now=20.0 + idx)
    assert status.state == "fault"
    assert "frozen_feed" in status.issues

    recovered_frozen = monitor.inspect(_textured_frame(3, 120, 160), now=30.0)
    assert recovered_frozen.healthy is True
    assert recovered_frozen.state == "ok"
    assert recovered_frozen.issues == []
    assert recovered_frozen.consecutive_frozen == 0

    # 3. Trigger blur_or_occluded degraded state, then recover.
    uniform = np.full((120, 160, 3), 140, dtype=np.uint8)
    degraded = monitor.inspect(uniform, now=40.0)
    assert degraded.state == "degraded"
    assert "blur_or_occluded" in degraded.issues

    recovered_blur = monitor.inspect(_textured_frame(4, 120, 160), now=50.0)
    assert recovered_blur.healthy is True
    assert recovered_blur.state == "ok"
    assert recovered_blur.issues == []


def test_none_and_empty_frame_handling():
    monitor = CameraHealthMonitor()

    none_status = monitor.inspect(None, now=5.0)
    assert none_status.healthy is False
    assert none_status.state == "fault"
    assert none_status.issues == ["missing_frame"]
    assert none_status.frames_inspected == 0
    assert none_status.timestamp == pytest.approx(5.0)

    empty_status = monitor.inspect(np.empty((0, 0, 3), dtype=np.uint8), now=6.0)
    assert empty_status.healthy is False
    assert empty_status.state == "fault"
    assert empty_status.issues == ["empty_frame"]
    assert empty_status.frames_inspected == 0

    invalid_dim = monitor.inspect(np.array([1, 2, 3], dtype=np.uint8), now=7.0)
    assert invalid_dim.healthy is False
    assert invalid_dim.state == "fault"
    assert invalid_dim.issues == ["empty_frame"]
    assert invalid_dim.frames_inspected == 0

    # Valid frame after dropouts succeeds cleanly.
    ok_status = monitor.inspect(_textured_frame(9), now=8.0)
    assert ok_status.healthy is True
    assert ok_status.state == "ok"
    assert ok_status.frames_inspected == 1


def test_status_to_dict_and_reset_and_config_validation():
    monitor = CameraHealthMonitor()
    status = monitor.inspect(_textured_frame(7), now=42.5)
    payload = status.to_dict()

    assert payload == {
        "healthy": True,
        "state": "ok",
        "issues": [],
        "brightness": status.brightness,
        "blur_score": status.blur_score,
        "consecutive_black": 0,
        "consecutive_frozen": 0,
        "frames_inspected": 1,
        "timestamp": 42.5,
    }
    assert monitor.last_status is status

    monitor.reset()
    assert monitor.last_status is None
    after_reset = monitor.inspect(_textured_frame(7), now=43.5)
    assert after_reset.frames_inspected == 1
    assert after_reset.consecutive_frozen == 0

    with pytest.raises(ValueError):
        CameraHealthConfig(black_frame_limit=0)
    with pytest.raises(ValueError):
        CameraHealthConfig(freeze_frame_limit=0)
    with pytest.raises(ValueError):
        CameraHealthConfig(black_luma_threshold=-1.0)
    with pytest.raises(ValueError):
        CameraHealthConfig(freeze_diff_threshold=-0.5)
    with pytest.raises(ValueError):
        CameraHealthConfig(blur_variance_threshold=-1.0)


def test_numpy_fallback_without_cv2(monkeypatch):
    import detection.camera_health as health_mod

    monkeypatch.setattr(health_mod, "cv2", None)
    monitor = CameraHealthMonitor()
    status = monitor.inspect(_textured_frame(1, height=360, width=640), now=1.0)
    assert status.healthy is True
    assert status.state == "ok"
    assert status.blur_score >= monitor.config.blur_variance_threshold
