"""Weight-free unit tests for track ID stability and short-occlusion recovery."""

from __future__ import annotations

import math

import pytest

from detection.track_stability import OcclusionAwareTracker, StableTrackState, bbox_iou


def det(x1: float, y1: float, x2: float, y2: float, name: str = "car", confidence: float = 0.9) -> dict:
    return {"bbox": [x1, y1, x2, y2], "class_id": 2, "name": name, "confidence": confidence}


def box_at(cx: float, cy: float, width: float = 40.0, height: float = 40.0) -> dict:
    half_w = width / 2.0
    half_h = height / 2.0
    return det(cx - half_w, cy - half_h, cx + half_w, cy + half_h)


# ---------------------------------------------------------------------------
# Dataclass, IoU, and validation tests
# ---------------------------------------------------------------------------


def test_stable_track_state_fields_and_prediction():
    state = StableTrackState(
        track_id=7,
        bbox=(10.0, 20.0, 50.0, 60.0),
        velocity_xy=(5.0, -2.0),
        missed_frames=1,
        hits=3,
        confirmed=True,
        last_seen_ts=123.5,
    )
    assert state.track_id == 7
    assert state.bbox == (10.0, 20.0, 50.0, 60.0)
    assert state.velocity_xy == (5.0, -2.0)
    assert state.missed_frames == 1
    assert state.hits == 3
    assert state.confirmed is True
    assert state.last_seen_ts == 123.5
    assert state.centroid == pytest.approx((30.0, 40.0))
    assert state.predicted_bbox(steps=2) == pytest.approx((20.0, 16.0, 60.0, 56.0))


def test_bbox_iou_handles_valid_and_degenerate_boxes():
    assert bbox_iou([0, 0, 10, 10], [0, 0, 10, 10]) == pytest.approx(1.0)
    assert bbox_iou([0, 0, 10, 10], [5, 0, 15, 10]) == pytest.approx(50.0 / 150.0)
    assert bbox_iou([0, 0, 10, 10], [20, 20, 30, 30]) == 0.0
    assert bbox_iou([10, 10, 10, 20], [10, 10, 20, 20]) == 0.0  # zero width
    assert bbox_iou([10, 10, 20, 10], [10, 10, 20, 20]) == 0.0  # zero height
    assert bbox_iou([20, 20, 10, 10], [10, 10, 20, 20]) == 0.0  # inverted
    assert bbox_iou([0, 0, math.nan, 10], [0, 0, 10, 10]) == 0.0
    assert bbox_iou([0, 0, math.inf, 10], [0, 0, 10, 10]) == 0.0


@pytest.mark.parametrize(
    "kwargs",
    [
        {"iou_threshold": -0.1},
        {"iou_threshold": 1.1},
        {"iou_threshold": math.nan},
        {"max_missed": -1},
        {"min_hits": 0},
        {"velocity_alpha": -0.01},
        {"velocity_alpha": 1.5},
        {"velocity_alpha": math.inf},
    ],
)
def test_tracker_rejects_invalid_parameters(kwargs):
    with pytest.raises(ValueError):
        OcclusionAwareTracker(**kwargs)


# ---------------------------------------------------------------------------
# Steady motion tracking
# ---------------------------------------------------------------------------


def test_steady_motion_preserves_track_id_and_estimates_velocity():
    tracker = OcclusionAwareTracker(iou_threshold=0.3, max_missed=5, min_hits=2, velocity_alpha=0.5)

    track_ids = []
    for frame_idx in range(6):
        cx = 100.0 + frame_idx * 12.0
        cy = 50.0 + frame_idx * 4.0
        ts = 10.0 + frame_idx * 0.1
        results = tracker.update([box_at(cx, cy)], timestamp=ts)
        assert len(results) == 1
        state = results[0]
        track_ids.append(state.track_id)
        assert state.hits == frame_idx + 1
        assert state.missed_frames == 0
        assert state.last_seen_ts == pytest.approx(ts)

    assert len(set(track_ids)) == 1
    final_track = tracker.get_track(track_ids[0])
    assert final_track is not None
    assert final_track.confirmed is True
    assert final_track.velocity_xy == pytest.approx((12.0, 4.0))

    metrics = tracker.metrics()
    assert metrics == {
        "active_tracks": 1,
        "recovered_occlusions": 0,
        "id_switches_avoided": 0,
        "total_tracks_created": 1,
    }


def test_accepts_raw_bbox_sequences_and_zero_timestamp():
    tracker = OcclusionAwareTracker(min_hits=1)
    first = tracker.update([[10, 10, 50, 50]], timestamp=0.0)
    assert len(first) == 1
    assert first[0].last_seen_ts == 0.0
    assert first[0].confirmed is True

    second = tracker.update([(20, 10, 60, 50)], timestamp=0.5)
    assert len(second) == 1
    assert second[0].track_id == first[0].track_id
    assert second[0].velocity_xy == pytest.approx((10.0, 0.0))
    assert second[0].last_seen_ts == 0.5


def test_velocity_alpha_smooths_sudden_velocity_change():
    tracker = OcclusionAwareTracker(velocity_alpha=0.5, min_hits=2)
    tracker.update([box_at(100.0, 100.0)], timestamp=1.0)
    # First displacement bootstraps velocity to (10, 0).
    t2 = tracker.update([box_at(110.0, 100.0)], timestamp=2.0)[0]
    assert t2.velocity_xy == pytest.approx((10.0, 0.0))

    # Next displacement is (20, 0); with alpha=0.5 smoothed velocity is (15, 0).
    t3 = tracker.update([box_at(130.0, 100.0)], timestamp=3.0)[0]
    assert t3.velocity_xy == pytest.approx((15.0, 0.0))


# ---------------------------------------------------------------------------
# Short occlusion recovery (1..3 frames) & expiration after max_missed
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("occluded_frames", [1, 2, 3])
def test_short_occlusion_recovery_preserves_original_track_id(occluded_frames):
    """A moving vehicle occluded for 1..3 frames moves far enough that static IoU
    would be 0, yet constant-velocity prediction re-associates the original ID.
    """
    tracker = OcclusionAwareTracker(iou_threshold=0.3, max_missed=5, min_hits=2, velocity_alpha=0.5)
    vx, vy = 15.0, 5.0

    # Establish steady motion over 3 frames (t=0, 1, 2).
    initial_id = None
    for step in range(3):
        res = tracker.update([box_at(100.0 + step * vx, 100.0 + step * vy)], timestamp=float(step))
        initial_id = res[0].track_id

    last_seen_before_occlusion = 2.0

    # Simulate occlusion for 1..3 frames.
    for miss_idx in range(1, occluded_frames + 1):
        res = tracker.update([], timestamp=last_seen_before_occlusion + miss_idx)
        assert res == []
        held = tracker.get_track(initial_id)
        assert held is not None
        assert held.missed_frames == miss_idx
        assert held.last_seen_ts == pytest.approx(last_seen_before_occlusion)

    # Vehicle reappears at its constant-velocity projected position.
    reappear_step = 3 + occluded_frames
    reappeared = tracker.update(
        [box_at(100.0 + reappear_step * vx, 100.0 + reappear_step * vy)],
        timestamp=float(reappear_step),
    )
    assert len(reappeared) == 1
    recovered = reappeared[0]
    assert recovered.track_id == initial_id
    assert recovered.missed_frames == 0
    assert recovered.hits == 4
    assert recovered.confirmed is True
    assert recovered.last_seen_ts == pytest.approx(float(reappear_step))
    assert recovered.velocity_xy == pytest.approx((vx, vy))

    metrics = tracker.metrics()
    assert metrics["active_tracks"] == 1
    assert metrics["recovered_occlusions"] == 1
    assert metrics["id_switches_avoided"] == 1
    assert metrics["total_tracks_created"] == 1


def test_track_expires_after_max_missed_and_mints_new_id():
    tracker = OcclusionAwareTracker(iou_threshold=0.3, max_missed=3, min_hits=2)

    t1 = tracker.update([box_at(100.0, 100.0)], timestamp=0.0)[0]
    t2 = tracker.update([box_at(110.0, 100.0)], timestamp=1.0)[0]
    original_id = t1.track_id
    assert t2.track_id == original_id

    # Up to max_missed (3) empty frames: track must remain active.
    for miss in range(1, 4):
        assert tracker.update([], timestamp=1.0 + miss) == []
        assert tracker.get_track(original_id) is not None
        assert tracker.get_track(original_id).missed_frames == miss
        assert tracker.metrics()["active_tracks"] == 1

    # (max_missed + 1)-th missed frame: track expires.
    assert tracker.update([], timestamp=5.0) == []
    assert tracker.get_track(original_id) is None
    assert tracker.get_active_tracks() == []
    assert tracker.metrics()["active_tracks"] == 0

    # Reappearance after expiration must mint a new track_id, not recover.
    reborn = tracker.update([box_at(160.0, 100.0)], timestamp=6.0)[0]
    assert reborn.track_id != original_id
    assert reborn.hits == 1
    assert reborn.confirmed is False
    assert tracker.metrics()["recovered_occlusions"] == 0
    assert tracker.metrics()["total_tracks_created"] == 2


# ---------------------------------------------------------------------------
# min_hits tentative-track confirmation
# ---------------------------------------------------------------------------


def test_min_hits_tentative_track_confirmation():
    tracker = OcclusionAwareTracker(iou_threshold=0.3, max_missed=5, min_hits=3)

    r1 = tracker.update([box_at(50.0, 50.0)], timestamp=1.0)[0]
    assert r1.hits == 1
    assert r1.confirmed is False
    assert tracker.get_confirmed_tracks() == []

    r2 = tracker.update([box_at(60.0, 50.0)], timestamp=2.0)[0]
    assert r2.track_id == r1.track_id
    assert r2.hits == 2
    assert r2.confirmed is False
    assert tracker.get_confirmed_tracks() == []

    r3 = tracker.update([box_at(70.0, 50.0)], timestamp=3.0)[0]
    assert r3.track_id == r1.track_id
    assert r3.hits == 3
    assert r3.confirmed is True
    confirmed = tracker.get_confirmed_tracks()
    assert len(confirmed) == 1
    assert confirmed[0].track_id == r1.track_id

    # Remains confirmed across a short occlusion.
    tracker.update([], timestamp=4.0)
    assert len(tracker.get_confirmed_tracks()) == 1
    assert tracker.get_confirmed_tracks()[0].missed_frames == 1


# ---------------------------------------------------------------------------
# Multiple crossing tracks
# ---------------------------------------------------------------------------


def test_multiple_crossing_tracks_maintain_distinct_ids():
    """Two vehicles crossing paths horizontally (with a brief 1-frame occlusion
    for one vehicle at the crossing point) retain their original IDs without
    swapping.
    """
    tracker = OcclusionAwareTracker(iou_threshold=0.3, max_missed=5, min_hits=2, velocity_alpha=0.5)

    # Track A moves right (+18 px/frame), Track B moves left (-18 px/frame).
    # Slight vertical offset creates heavy overlap near the crossing point.
    a_start_x, a_y, a_vx = 100.0, 100.0, 18.0
    b_start_x, b_y, b_vx = 244.0, 106.0, -18.0

    init = tracker.update(
        [box_at(a_start_x, a_y), box_at(b_start_x, b_y)],
        timestamp=0.0,
    )
    id_a, id_b = init[0].track_id, init[1].track_id
    assert id_a != id_b

    for step in range(1, 9):
        ax = a_start_x + step * a_vx
        bx = b_start_x + step * b_vx

        if step == 4:
            # Vehicle A is occluded by Vehicle B right at the crossing frame.
            res = tracker.update([box_at(bx, b_y)], timestamp=float(step))
            assert len(res) == 1
            assert res[0].track_id == id_b
            continue

        # Alternate input order to ensure matching does not depend on list order.
        if step % 2 == 0:
            res = tracker.update([box_at(bx, b_y), box_at(ax, a_y)], timestamp=float(step))
            assert res[0].track_id == id_b
            assert res[1].track_id == id_a
        else:
            res = tracker.update([box_at(ax, a_y), box_at(bx, b_y)], timestamp=float(step))
            assert res[0].track_id == id_a
            assert res[1].track_id == id_b

    metrics = tracker.metrics()
    assert metrics["active_tracks"] == 2
    assert metrics["total_tracks_created"] == 2
    assert metrics["recovered_occlusions"] == 1
    assert metrics["id_switches_avoided"] >= 1


def test_diagonal_crossing_tracks_no_id_swap():
    """Two vehicles crossing diagonally through the exact same center point."""
    tracker = OcclusionAwareTracker(iou_threshold=0.3, max_missed=4, min_hits=2)

    # Track 1: top-left -> bottom-right (+10, +10)
    # Track 2: bottom-left -> top-right (+10, -10)
    # They coincide at (140, 140) on step 4.
    first = tracker.update([box_at(100.0, 100.0), box_at(100.0, 180.0)], timestamp=0.0)
    id1, id2 = first[0].track_id, first[1].track_id

    for step in range(1, 9):
        p1 = (100.0 + step * 10.0, 100.0 + step * 10.0)
        p2 = (100.0 + step * 10.0, 180.0 - step * 10.0)
        if step == 4:
            # At exact overlap, only one merged detection is visible; the other
            # is occluded for 1 frame and recovers on step 5 via velocity.
            res = tracker.update([box_at(*p1)], timestamp=float(step))
            assert len(res) == 1
            assert res[0].track_id in (id1, id2)
            continue

        res = tracker.update([box_at(*p1), box_at(*p2)], timestamp=float(step))
        assert [t.track_id for t in res] == [id1, id2]

    assert tracker.metrics()["total_tracks_created"] == 2
    assert tracker.metrics()["recovered_occlusions"] == 1


# ---------------------------------------------------------------------------
# Empty / degenerate inputs and reset
# ---------------------------------------------------------------------------


def test_empty_and_degenerate_inputs_are_handled_safely():
    tracker = OcclusionAwareTracker(iou_threshold=0.3, max_missed=2, min_hits=2)

    # Empty and None frames on an empty tracker.
    assert tracker.update([]) == []
    assert tracker.update(None) == []
    assert tracker.metrics()["total_tracks_created"] == 0

    # Degenerate and malformed detections must be skipped without creating tracks.
    bad_inputs = [
        None,
        {},
        {"bbox": None},
        {"bbox": [10, 10, 20]},  # wrong length
        {"bbox": [10, 10, 10, 50]},  # zero width
        {"bbox": [10, 10, 50, 10]},  # zero height
        {"bbox": [50, 50, 10, 10]},  # inverted
        {"bbox": [0, 0, math.nan, 40]},
        {"bbox": [0, 0, math.inf, 40]},
        {"bbox": [True, 0, 40, 40]},  # bool in bbox
        "not-a-bbox",
        [10, 10, 10, 10],
    ]
    assert tracker.update(bad_inputs, timestamp=1.0) == []
    assert tracker.metrics()["active_tracks"] == 0
    assert tracker.metrics()["total_tracks_created"] == 0

    # Mixed valid + degenerate detections: only valid boxes are tracked.
    mixed = [det(10, 10, 10, 50), det(20, 20, 60, 60), {"bbox": [50, 50, 10, 10]}]
    res = tracker.update(mixed, timestamp=2.0)
    assert len(res) == 1
    assert res[0].bbox == (20.0, 20.0, 60.0, 60.0)
    assert tracker.metrics()["active_tracks"] == 1
    assert tracker.metrics()["total_tracks_created"] == 1


def test_reset_clears_state_and_metrics():
    tracker = OcclusionAwareTracker(iou_threshold=0.3, max_missed=3, min_hits=1)
    tracker.update([box_at(100.0, 100.0)], timestamp=1.0)
    tracker.update([], timestamp=2.0)
    tracker.update([box_at(100.0, 100.0)], timestamp=3.0)
    assert tracker.metrics()["recovered_occlusions"] == 1

    tracker.reset()
    assert tracker.get_active_tracks() == []
    assert tracker.metrics() == {
        "active_tracks": 0,
        "recovered_occlusions": 0,
        "id_switches_avoided": 0,
        "total_tracks_created": 0,
    }
    fresh = tracker.update([box_at(100.0, 100.0)], timestamp=4.0)
    assert fresh[0].track_id == 1
