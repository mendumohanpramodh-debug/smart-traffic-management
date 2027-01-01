from __future__ import annotations

import pytest

from detection.speed_estimator import SpeedAndDwellEstimator, SpeedCalibration
from detection.tracker import SimpleTracker


def test_speed_calibration_defaults_and_validation():
    cal = SpeedCalibration()
    assert cal.pixels_per_meter == 12.0
    assert cal.min_dt == 0.05
    assert cal.max_speed_kmh == 160.0
    assert cal.stationary_threshold_kmh == 3.0
    assert cal.smoothing_alpha == 0.4

    with pytest.raises(ValueError, match="pixels_per_meter"):
        SpeedCalibration(pixels_per_meter=0.0)
    with pytest.raises(ValueError, match="min_dt"):
        SpeedCalibration(min_dt=-0.1)
    with pytest.raises(ValueError, match="max_speed_kmh"):
        SpeedCalibration(max_speed_kmh=0.0)
    with pytest.raises(ValueError, match="stationary_threshold_kmh"):
        SpeedCalibration(stationary_threshold_kmh=-1.0)
    with pytest.raises(ValueError, match="smoothing_alpha"):
        SpeedCalibration(smoothing_alpha=0.0)
    with pytest.raises(ValueError, match="smoothing_alpha"):
        SpeedCalibration(smoothing_alpha=1.5)


def test_known_pixel_displacement_exact_kmh_conversion_and_smoothing():
    # 12 px/m => 120 px in 1.0s = 10 m/s = 36.0 km/h
    est = SpeedAndDwellEstimator(SpeedCalibration(pixels_per_meter=12.0, smoothing_alpha=0.4))

    s0 = est.update(1, (0.0, 0.0), now=10.0, lane="north")
    assert s0.speed_kmh == 0.0
    assert s0.speed_samples == 0
    assert s0.stationary is False

    # First displacement initializes smoothed speed directly (no artificial blend with 0).
    s1 = est.update(1, (120.0, 0.0), now=11.0, lane="north")
    assert s1.raw_speed_kmh == pytest.approx(36.0)
    assert s1.speed_kmh == pytest.approx(36.0)
    assert s1.speed_samples == 1
    assert s1.stationary is False

    # Diagonal 3-4-5 triangle: 36 px in x, 48 px in y => 60 px in 1.0s = 5 m/s = 18.0 km/h.
    # EMA: 0.4 * 18.0 + 0.6 * 36.0 = 7.2 + 21.6 = 28.8 km/h.
    s2 = est.update(1, (156.0, 48.0), now=12.0, lane="north")
    assert s2.raw_speed_kmh == pytest.approx(18.0)
    assert s2.speed_kmh == pytest.approx(28.8)
    assert s2.speed_samples == 2


def test_stationary_vehicle_detection_and_transition():
    cal = SpeedCalibration(pixels_per_meter=12.0, stationary_threshold_kmh=3.0, smoothing_alpha=1.0)
    est = SpeedAndDwellEstimator(cal)

    est.update(1, (100.0, 100.0), now=0.0, lane="south")
    # Zero displacement => 0.0 km/h <= 3.0 km/h => stationary.
    s1 = est.update(1, (100.0, 100.0), now=1.0, lane="south")
    assert s1.speed_kmh == pytest.approx(0.0)
    assert s1.stationary is True
    assert [t.track_id for t in est.stationary_tracks()] == [1]
    assert [t.track_id for t in est.stationary_tracks(lane="south")] == [1]
    assert est.stationary_tracks(lane="north") == []

    # Exactly at threshold: 3.0 km/h = 10/12 m/s = 10 px/s => 10 px in 1.0s.
    s2 = est.update(1, (110.0, 100.0), now=2.0, lane="south")
    assert s2.speed_kmh == pytest.approx(3.0)
    assert s2.stationary is True

    # Moving above threshold: 60 px in 1.0s = 5 m/s = 18.0 km/h => no longer stationary.
    s3 = est.update(1, (170.0, 100.0), now=3.0, lane="south")
    assert s3.speed_kmh == pytest.approx(18.0)
    assert s3.stationary is False
    assert est.stationary_tracks() == []


def test_dwell_time_accumulation_and_lane_change_reset():
    est = SpeedAndDwellEstimator()

    s0 = est.update(1, (10.0, 10.0), now=100.0, lane="east")
    assert s0.dwell_seconds == pytest.approx(0.0)

    s1 = est.update(1, (10.0, 10.0), now=102.5, lane="east")
    assert s1.dwell_seconds == pytest.approx(2.5)

    s2 = est.update(1, (10.0, 10.0), now=106.0, lane="east")
    assert s2.dwell_seconds == pytest.approx(6.0)

    # Moving into a new lane resets dwell time for the new lane.
    s3 = est.update(1, (50.0, 10.0), now=108.0, lane="south")
    assert s3.lane == "south"
    assert s3.dwell_seconds == pytest.approx(0.0)

    s4 = est.update(1, (50.0, 10.0), now=111.0, lane="south")
    assert s4.dwell_seconds == pytest.approx(3.0)

    # Leaving all lanes clears lane and dwell time.
    s5 = est.update(1, (90.0, 10.0), now=112.0, lane=None)
    assert s5.lane is None
    assert s5.dwell_seconds == pytest.approx(0.0)


def test_speed_clamping_to_max_speed_kmh():
    cal = SpeedCalibration(pixels_per_meter=12.0, max_speed_kmh=120.0, smoothing_alpha=1.0)
    est = SpeedAndDwellEstimator(cal)

    est.update(1, (0.0, 0.0), now=0.0, lane="west")
    # 1200 px in 0.5s = 100 m / 0.5s = 200 m/s = 720 km/h -> clamped to 120 km/h.
    s1 = est.update(1, (1200.0, 0.0), now=0.5, lane="west")
    assert s1.raw_speed_kmh == pytest.approx(120.0)
    assert s1.speed_kmh == pytest.approx(120.0)


def test_dt_non_positive_safety_and_sub_min_dt_accumulation():
    cal = SpeedCalibration(pixels_per_meter=12.0, min_dt=0.05, smoothing_alpha=1.0)
    est = SpeedAndDwellEstimator(cal)

    est.update(1, (0.0, 0.0), now=10.0, lane="north")
    s1 = est.update(1, (120.0, 0.0), now=11.0, lane="north")
    assert s1.speed_kmh == pytest.approx(36.0)
    assert s1.dwell_seconds == pytest.approx(1.0)

    # Duplicate timestamp (dt == 0) must not divide by zero or alter state.
    s_dup = est.update(1, (500.0, 500.0), now=11.0, lane="north")
    assert s_dup.speed_kmh == pytest.approx(36.0)
    assert s_dup.dwell_seconds == pytest.approx(1.0)
    assert s_dup.last_seen == pytest.approx(11.0)
    assert s_dup.last_center == (120.0, 0.0)

    # Out-of-order timestamp (dt < 0) must be ignored safely.
    s_back = est.update(1, (900.0, 900.0), now=9.5, lane="south")
    assert s_back.speed_kmh == pytest.approx(36.0)
    assert s_back.dwell_seconds == pytest.approx(1.0)
    assert s_back.lane == "north"
    assert s_back.last_seen == pytest.approx(11.0)

    # High-FPS updates with dt < min_dt accumulate dwell and anchor displacement
    # until total elapsed time since the last speed anchor reaches min_dt.
    s_sub = est.update(1, (122.4, 0.0), now=11.02, lane="north")
    assert s_sub.speed_samples == 1  # skipped speed computation because 0.02 < 0.05
    assert s_sub.dwell_seconds == pytest.approx(1.02)

    # Total dt since anchor (t=11.0, x=120.0) is 0.06s >= 0.05s; dx = 7.2 px = 0.6 m => 10 m/s = 36 km/h.
    s_reached = est.update(1, (127.2, 0.0), now=11.06, lane="north")
    assert s_reached.speed_samples == 2
    assert s_reached.speed_kmh == pytest.approx(36.0)
    assert s_reached.dwell_seconds == pytest.approx(1.06)


def test_prune_stale_tracks():
    est = SpeedAndDwellEstimator()
    est.update(1, (0.0, 0.0), now=10.0, lane="north")
    est.update(2, (10.0, 0.0), now=20.0, lane="north")
    est.update(3, (20.0, 0.0), now=40.0, lane="south")

    # At now=40.0, max_age=30.0:
    # track 1 age = 30.0 (not > 30.0, kept)
    assert est.prune_stale(now=40.0, max_age=30.0) == []
    assert set(est.tracks) == {1, 2, 3}

    # At now=40.1, max_age=30.0: track 1 age = 30.1 > 30.0 -> pruned.
    pruned = est.prune_stale(now=40.1, max_age=30.0)
    assert pruned == [1]
    assert est.get_track(1) is None
    assert set(est.tracks) == {2, 3}

    # At now=55.0, max_age=30.0: track 2 age = 35.0 -> pruned; track 3 age = 15.0 -> kept.
    assert est.prune_stale(now=55.0, max_age=30.0) == [2]
    assert set(est.tracks) == {3}

    with pytest.raises(ValueError, match="max_age"):
        est.prune_stale(now=60.0, max_age=-1.0)


def test_per_lane_summary_metrics():
    cal = SpeedCalibration(pixels_per_meter=12.0, stationary_threshold_kmh=3.0, smoothing_alpha=1.0)
    est = SpeedAndDwellEstimator(cal)

    # Lane "north":
    # - Track 1: moving at 36.0 km/h, dwell = 2.0s, not stationary
    # - Track 2: stationary (0.0 km/h), dwell = 4.0s, stationary
    # - Track 3: single-frame track (no speed sample yet), dwell = 0.0s, not stationary
    est.update(1, (0.0, 0.0), now=0.0, lane="north")
    est.update(1, (240.0, 0.0), now=2.0, lane="north")  # 20m / 2s = 10 m/s = 36 km/h

    est.update(2, (50.0, 50.0), now=0.0, lane="north")
    est.update(2, (50.0, 50.0), now=4.0, lane="north")  # 0 km/h, stationary

    est.update(3, (10.0, 10.0), now=4.0, lane="north")  # first frame only

    # Lane "south":
    # - Track 4: moving at 54.0 km/h (15 m/s = 180 px/s), dwell = 1.0s
    est.update(4, (0.0, 0.0), now=3.0, lane="south")
    est.update(4, (180.0, 0.0), now=4.0, lane="south")

    # Unassigned track (lane=None) should not appear in per-lane summaries.
    est.update(5, (0.0, 0.0), now=3.0, lane=None)
    est.update(5, (120.0, 0.0), now=4.0, lane=None)

    summary = est.lane_summary()
    assert set(summary) == {"north", "south"}

    north = summary["north"]
    assert north["track_count"] == 3
    assert north["avg_speed_kmh"] == pytest.approx(18.0)  # mean(36.0, 0.0), excluding unsampled track 3
    assert north["max_speed_kmh"] == pytest.approx(36.0)
    assert north["stationary_count"] == 1
    assert north["avg_dwell_seconds"] == pytest.approx(2.0)  # mean(2.0, 4.0, 0.0)

    south = summary["south"]
    assert south["track_count"] == 1
    assert south["avg_speed_kmh"] == pytest.approx(54.0)
    assert south["max_speed_kmh"] == pytest.approx(54.0)
    assert south["stationary_count"] == 0
    assert south["avg_dwell_seconds"] == pytest.approx(1.0)

    # Requesting specific lanes includes empty lanes with zeroed stats.
    requested = est.lane_summary(lanes=["north", "east"])
    assert set(requested) == {"north", "east"}
    assert requested["east"] == {
        "track_count": 0,
        "avg_speed_kmh": 0.0,
        "max_speed_kmh": 0.0,
        "stationary_count": 0,
        "avg_dwell_seconds": 0.0,
    }


def test_update_tracks_integrates_with_simple_tracker_and_reset():
    tracker = SimpleTracker(iou_threshold=0.3, max_age=5)
    est = SpeedAndDwellEstimator(SpeedCalibration(pixels_per_meter=10.0, smoothing_alpha=1.0))

    t1 = tracker.update([{"bbox": [0, 0, 20, 20], "name": "car", "confidence": 0.9}])
    est.update_tracks(t1, now=0.0, lane_for_point=lambda pt: "north")

    # Move bbox by +10 px in x over 1.0s => 1.0 m/s = 3.6 km/h (IoU > 0.3 so same track ID).
    t2 = tracker.update([{"bbox": [10, 0, 30, 20], "name": "car", "confidence": 0.9}])
    updated = est.update_tracks(t2, now=1.0, lane_for_point=lambda pt: "north")

    tid = t1[0].track_id
    assert tid in updated
    assert updated[tid].speed_kmh == pytest.approx(3.6)
    assert updated[tid].dwell_seconds == pytest.approx(1.0)
    assert updated[tid].stationary is False

    est.reset()
    assert est.tracks == {}
    assert est.lane_summary() == {}
