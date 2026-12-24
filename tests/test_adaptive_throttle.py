from __future__ import annotations

import math

import pytest

from detection.adaptive_throttle import AdaptiveThrottle


def test_steady_fast_inference_stays_at_min_interval():
    throttle = AdaptiveThrottle(
        target_fps=15.0,
        min_interval=1,
        max_interval=8,
        window_size=10,
        high_watermark=0.85,
        low_watermark=0.50,
        cooldown_frames=5,
    )
    # 15 FPS -> frame budget ~66.7ms; 10ms inference is well below low_watermark.
    for frame_idx in range(40):
        assert throttle.should_detect(frame_idx) is True
        throttle.record_inference(0.010)

    assert throttle.current_interval == 1
    stats = throttle.stats()
    assert stats["avg_inference_ms"] == pytest.approx(10.0)
    assert stats["p95_inference_ms"] == pytest.approx(10.0)
    assert stats["effective_detect_fps"] == pytest.approx(15.0)
    assert stats["skipped_frames"] == 0
    assert stats["throttle_adjustments"] == 0


def test_sustained_slow_inference_steps_up_to_max_interval():
    throttle = AdaptiveThrottle(
        target_fps=15.0,
        min_interval=1,
        max_interval=4,
        window_size=5,
        high_watermark=0.85,
        low_watermark=0.50,
        cooldown_frames=4,
    )
    # 100ms inference exceeds 0.85 * (1/15) ~= 56.7ms.
    intervals_seen = []
    for _ in range(30):
        intervals_seen.append(throttle.record_inference(0.100))

    assert throttle.current_interval == 4
    # Must step up monotonically by +1 until clamped at max_interval.
    assert intervals_seen[0] == 2
    assert max(intervals_seen) == 4
    assert all(b >= a for a, b in zip(intervals_seen, intervals_seen[1:]))

    stats = throttle.stats()
    assert stats["throttle_adjustments"] == 3  # 1->2, 2->3, 3->4
    assert stats["effective_detect_fps"] == pytest.approx(15.0 / 4)
    assert stats["avg_inference_ms"] == pytest.approx(100.0)


def test_recovery_back_down_when_latency_drops():
    throttle = AdaptiveThrottle(
        target_fps=10.0,
        min_interval=1,
        max_interval=5,
        window_size=4,
        high_watermark=0.85,
        low_watermark=0.50,
        cooldown_frames=3,
    )
    # Frame budget is 100ms; high=85ms, low=50ms.
    for _ in range(20):
        throttle.record_inference(0.120)
    assert throttle.current_interval == 5
    adjustments_at_peak = throttle.stats()["throttle_adjustments"]
    assert adjustments_at_peak == 4

    # Latency drops to 10ms -> should step back down to min_interval=1.
    for _ in range(25):
        throttle.record_inference(0.010)
    assert throttle.current_interval == 1
    assert throttle.stats()["throttle_adjustments"] == adjustments_at_peak + 4
    assert throttle.stats()["effective_detect_fps"] == pytest.approx(10.0)


def test_cooldown_hysteresis_prevents_rapid_flapping():
    throttle = AdaptiveThrottle(
        target_fps=10.0,
        min_interval=1,
        max_interval=6,
        window_size=1,
        high_watermark=0.85,
        low_watermark=0.50,
        cooldown_frames=5,
    )
    # First slow sample steps interval from 1 -> 2 and starts 5-frame cooldown.
    assert throttle.record_inference(0.120) == 2
    assert throttle.stats()["throttle_adjustments"] == 1

    # During the next 4 frames (frames 1..4 since adjustment), even alternating
    # fast/slow latencies must NOT change the interval.
    for duration in (0.010, 0.120, 0.010, 0.120):
        assert throttle.record_inference(duration) == 2
    assert throttle.stats()["throttle_adjustments"] == 1

    # On the 5th frame since adjustment, cooldown expires and slow sample steps up to 3.
    assert throttle.record_inference(0.120) == 3
    assert throttle.stats()["throttle_adjustments"] == 2

    # Deadband check: latency between low (50ms) and high (85ms) never adjusts.
    for _ in range(15):
        assert throttle.record_inference(0.070) == 3
    assert throttle.stats()["throttle_adjustments"] == 2


def test_should_detect_cadence_and_skipped_frames():
    throttle = AdaptiveThrottle(
        target_fps=15.0,
        min_interval=2,
        max_interval=6,
        window_size=5,
        cooldown_frames=10,
    )
    # At interval 2: even frames detect, odd frames skip.
    decisions = [throttle.should_detect(i) for i in range(10)]
    assert decisions == [True, False, True, False, True, False, True, False, True, False]
    assert throttle.stats()["skipped_frames"] == 5

    # Step up to interval 3 with sustained slow inference.
    throttle.record_inference(0.200)
    assert throttle.current_interval == 3
    decisions_3 = [throttle.should_detect(i) for i in range(9)]
    assert decisions_3 == [True, False, False, True, False, False, True, False, False]
    assert throttle.stats()["skipped_frames"] == 5 + 6


def test_skipped_frames_advance_cooldown_in_frame_loop():
    throttle = AdaptiveThrottle(
        target_fps=10.0,
        min_interval=1,
        max_interval=4,
        window_size=1,
        cooldown_frames=4,
    )
    # Frame 0: detect + slow -> steps to interval 2, cooldown resets to 0.
    assert throttle.should_detect(0) is True
    assert throttle.record_inference(0.150) == 2

    # Frame 1: skipped (+1 cooldown frame)
    assert throttle.should_detect(1) is False
    # Frame 2: detect (+1 -> 2 cooldown frames, still < 4 -> stays at 2)
    assert throttle.should_detect(2) is True
    assert throttle.record_inference(0.150) == 2
    # Frame 3: skipped (+1 -> 3 cooldown frames)
    assert throttle.should_detect(3) is False
    # Frame 4: detect (+1 -> 4 cooldown frames >= 4 -> steps up to 3)
    assert throttle.should_detect(4) is True
    assert throttle.record_inference(0.150) == 3


def test_stats_initial_p95_and_reset():
    throttle = AdaptiveThrottle(target_fps=20.0, min_interval=1, max_interval=4, window_size=20)
    initial = throttle.stats()
    assert initial == {
        "avg_inference_ms": 0.0,
        "p95_inference_ms": 0.0,
        "effective_detect_fps": 20.0,
        "skipped_frames": 0,
        "throttle_adjustments": 0,
    }

    # Record 20 durations from 1ms to 20ms (all below 50ms budget * 0.50 = 25ms).
    for ms in range(1, 21):
        throttle.record_inference(ms / 1000.0)

    stats = throttle.stats()
    assert stats["avg_inference_ms"] == pytest.approx(10.5)
    # Linear-interpolated 95th percentile of 1..20 is 19.05ms.
    assert stats["p95_inference_ms"] == pytest.approx(19.05)
    assert stats["effective_detect_fps"] == pytest.approx(20.0)

    throttle.reset()
    assert throttle.current_interval == 1
    assert throttle.stats() == initial


@pytest.mark.parametrize(
    "kwargs",
    [
        {"target_fps": 0},
        {"target_fps": -5.0},
        {"target_fps": math.nan},
        {"target_fps": math.inf},
        {"target_fps": True},
        {"min_interval": 0},
        {"min_interval": -1},
        {"min_interval": 1.5},
        {"min_interval": True},
        {"min_interval": 4, "max_interval": 3},
        {"max_interval": 0},
        {"max_interval": 2.5},
        {"window_size": 0},
        {"window_size": -3},
        {"window_size": 2.0},
        {"low_watermark": 0.0},
        {"low_watermark": -0.1},
        {"low_watermark": math.nan},
        {"high_watermark": 0.50, "low_watermark": 0.50},
        {"high_watermark": 0.40, "low_watermark": 0.50},
        {"high_watermark": math.inf},
        {"cooldown_frames": -1},
        {"cooldown_frames": 1.5},
        {"cooldown_frames": False},
    ],
)
def test_invalid_init_parameters_raise_value_error(kwargs):
    with pytest.raises(ValueError):
        AdaptiveThrottle(**kwargs)


@pytest.mark.parametrize("bad_duration", [-0.001, math.nan, math.inf, -math.inf, True])
def test_record_inference_rejects_invalid_duration(bad_duration):
    throttle = AdaptiveThrottle()
    with pytest.raises(ValueError):
        throttle.record_inference(bad_duration)


@pytest.mark.parametrize("bad_frame_index", [-1, 1.5, True, "0"])
def test_should_detect_rejects_invalid_frame_index(bad_frame_index):
    throttle = AdaptiveThrottle()
    with pytest.raises(ValueError):
        throttle.should_detect(bad_frame_index)
