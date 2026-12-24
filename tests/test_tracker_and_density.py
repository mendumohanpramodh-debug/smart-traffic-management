"""Comprehensive unit tests for ``detection/tracker.py`` and ``detection/traffic_density.py``."""

from __future__ import annotations

import warnings
from datetime import datetime

import numpy as np
import pytest

import detection.tracker as tracker_mod
from detection.tracker import SimpleTracker, Track, _iou_matrix, iou
from detection.traffic_density import (
    DENSITY_COLORS,
    LEVELS,
    TrafficDensityDetector,
    _is_normalized,
    categorize,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _det(
    bbox: list[int],
    name: str = "car",
    confidence: float = 0.9,
    class_id: int = 2,
) -> dict:
    return {
        "bbox": bbox,
        "class_id": class_id,
        "name": name,
        "confidence": confidence,
    }


def _density_config(lanes: dict | list | None = None) -> dict:
    if lanes is None:
        lanes = {
            "north": {"name": "north", "region": [[0.0, 0.0], [0.5, 0.0], [0.5, 0.5], [0.0, 0.5]]},
            "east": {"name": "east", "region": [[0.5, 0.0], [1.0, 0.0], [1.0, 0.5], [0.5, 0.5]]},
            "south": {"name": "south", "region": [[0.5, 0.5], [1.0, 0.5], [1.0, 1.0], [0.5, 1.0]]},
            "west": {"name": "west", "region": [[0.0, 0.5], [0.5, 0.5], [0.5, 1.0], [0.0, 1.0]]},
        }
    return {
        "models": {
            "detector": "models/nonexistent-unit-test-model.pt",
            "fallback": "",
            "confidence": 0.35,
            "device": "cpu",
            "vehicle_classes": ["car", "motorcycle", "bus", "truck"],
            "allow_download": False,
        },
        "lanes": lanes,
    }


# ===========================================================================
# detection/tracker.py tests
# ===========================================================================


class TestIoUAndMatrix:
    def test_iou_standard_geometries(self):
        # Identical boxes
        assert iou([10, 10, 50, 50], [10, 10, 50, 50]) == pytest.approx(1.0)
        # Disjoint boxes
        assert iou([0, 0, 10, 10], [20, 20, 30, 30]) == 0.0
        # Touching on an edge or corner has zero intersection area
        assert iou([0, 0, 10, 10], [10, 0, 20, 10]) == 0.0
        assert iou([0, 0, 10, 10], [10, 10, 20, 20]) == 0.0
        # Half horizontal overlap: inter = 5*10 = 50, union = 100 + 100 - 50 = 150
        assert iou([0, 0, 10, 10], [5, 0, 15, 10]) == pytest.approx(50.0 / 150.0)
        # Concentric boxes: inner 10x10 inside outer 20x20 -> 100 / 400 = 0.25
        assert iou([0, 0, 20, 20], [5, 5, 15, 15]) == pytest.approx(0.25)
        # Symmetry
        a, b = [2, 4, 18, 24], [10, 12, 30, 32]
        assert iou(a, b) == pytest.approx(iou(b, a))

    @pytest.mark.parametrize(
        "box_a, box_b",
        [
            ([10, 10, 10, 20], [10, 10, 20, 20]),  # zero width
            ([10, 10, 20, 10], [10, 10, 20, 20]),  # zero height
            ([10, 10, 10, 10], [10, 10, 10, 10]),  # zero-area point vs point
            ([20, 20, 10, 10], [10, 10, 20, 20]),  # inverted vs normal
            ([30, 30, 10, 10], [25, 25, 15, 15]),  # inverted vs inverted
            ([20, 0, 10, 10], [0, 0, 20, 10]),  # x-inverted only
            ([0, 20, 10, 10], [0, 0, 10, 20]),  # y-inverted only
        ],
    )
    def test_iou_degenerate_and_inverted_boxes_return_zero(self, box_a, box_b):
        assert iou(box_a, box_b) == 0.0
        assert iou(box_b, box_a) == 0.0

    def test_iou_matrix_empty_inputs(self):
        assert _iou_matrix([], []).shape == (0, 0)
        assert _iou_matrix([], [[0, 0, 10, 10]]).shape == (0, 1)
        assert _iou_matrix([[0, 0, 10, 10], [1, 1, 5, 5]], []).shape == (2, 0)

    def test_iou_matrix_matches_scalar_without_warnings(self):
        det_boxes = [
            [0, 0, 10, 10],
            [5, 0, 15, 10],
            [10, 0, 20, 10],  # touching
            [50, 50, 60, 60],  # disjoint
            [10, 10, 10, 20],  # zero width
            [10, 10, 20, 10],  # zero height
            [10, 10, 10, 10],  # point
            [20, 20, 10, 10],  # inverted
        ]
        track_boxes = [
            [0, 0, 10, 10],
            [2, 2, 8, 8],
            [10, 10, 10, 10],
            [20, 20, 10, 10],
        ]
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            mat = _iou_matrix(det_boxes, track_boxes)

        assert not caught
        assert mat.shape == (len(det_boxes), len(track_boxes))
        assert mat.dtype == np.float64
        for i, db in enumerate(det_boxes):
            for j, tb in enumerate(track_boxes):
                assert mat[i, j] == pytest.approx(iou(db, tb))


class TestTrackDataclass:
    def test_centroid_update_and_previous_centroid(self):
        track = Track(
            track_id=1,
            bbox=[10, 20, 30, 60],
            name="car",
            confidence=0.85,
            centroid=Track._centroid([10, 20, 30, 60]),
            first_seen=1,
            last_seen=1,
        )
        track.history.append((1, track.centroid))

        assert track.centroid == (20.0, 40.0)
        assert track.previous_centroid() is None
        assert track.hits == 1
        assert track.flagged == set()

        track.update(_det([14, 24, 34, 64], name="truck", confidence=0.92), frame_index=2)
        assert track.bbox == [14, 24, 34, 64]
        assert track.name == "truck"
        assert track.confidence == pytest.approx(0.92)
        assert track.centroid == (24.0, 44.0)
        assert track.previous_centroid() == (20.0, 40.0)
        assert track.first_seen == 1
        assert track.last_seen == 2
        assert track.hits == 2

    def test_history_is_bounded_to_30_entries(self):
        tracker = SimpleTracker(iou_threshold=0.3, max_age=5)
        for step in range(35):
            tracks = tracker.update([_det([10 + step, 10, 60 + step, 60])])
        assert len(tracks) == 1
        track = tracks[0]
        assert track.hits == 35
        assert len(track.history) == 30
        assert track.history[0][0] == 6
        assert track.history[-1][0] == 35
        assert track.previous_centroid() == track.history[-2][1]


class TestSimpleTracker:
    def test_empty_frames_on_empty_tracker(self):
        tracker = SimpleTracker(iou_threshold=0.3, max_age=5)
        assert tracker.frame_index == 0
        assert tracker.active() == []

        assert tracker.update([]) == []
        assert tracker.frame_index == 1
        assert tracker.tracks == {}
        assert tracker.active() == []

        assert tracker.update([]) == []
        assert tracker.frame_index == 2
        assert tracker.tracks == {}

    def test_single_and_multiple_detections_create_distinct_tracks(self):
        tracker = SimpleTracker(iou_threshold=0.3, max_age=5)

        t1 = tracker.update([_det([10, 10, 50, 50], name="car", confidence=0.88)])
        assert len(t1) == 1
        assert t1[0].track_id == 1
        assert t1[0].first_seen == 1
        assert t1[0].last_seen == 1
        assert t1[0].hits == 1
        assert t1[0].centroid == (30.0, 30.0)
        assert t1[0].previous_centroid() is None

        # Second frame adds two new non-overlapping objects alongside the first
        t2 = tracker.update(
            [
                _det([12, 12, 52, 52], name="car", confidence=0.91),
                _det([100, 100, 160, 160], name="bus", confidence=0.77),
                _det([250, 40, 300, 90], name="truck", confidence=0.83),
            ]
        )
        assert [t.track_id for t in t2] == [1, 2, 3]
        assert t2[0].hits == 2
        assert t2[1].hits == 1 and t2[1].name == "bus"
        assert t2[2].hits == 1 and t2[2].name == "truck"
        assert len(tracker.active()) == 3

    def test_consistent_track_id_preservation_across_small_motion(self):
        tracker = SimpleTracker(iou_threshold=0.3, max_age=5)
        box_a = [10, 20, 70, 80]
        box_b = [200, 150, 260, 210]

        first = tracker.update([_det(box_a), _det(box_b)])
        id_a, id_b = first[0].track_id, first[1].track_id

        for step in range(1, 12):
            moved_a = [box_a[0] + step * 3, box_a[1] + step * 2, box_a[2] + step * 3, box_a[3] + step * 2]
            moved_b = [box_b[0] - step * 3, box_b[1] + step * 2, box_b[2] - step * 3, box_b[3] + step * 2]
            # Alternate detection order every other frame to ensure order independence
            dets = [_det(moved_a), _det(moved_b)] if step % 2 == 0 else [_det(moved_b), _det(moved_a)]
            tracks = tracker.update(dets)
            expected_ids = [id_a, id_b] if step % 2 == 0 else [id_b, id_a]
            assert [t.track_id for t in tracks] == expected_ids

        assert tracker.tracks[id_a].hits == 12
        assert tracker.tracks[id_b].hits == 12
        assert tracker.tracks[id_a].previous_centroid() is not None
        assert tracker.tracks[id_b].previous_centroid() is not None

    def test_track_expiration_at_exact_max_age_boundary(self):
        tracker = SimpleTracker(iou_threshold=0.3, max_age=3)
        t0 = tracker.update([_det([10, 10, 50, 50])])  # frame 1, last_seen=1
        original_id = t0[0].track_id

        # Missed frames 2, 3, 4 -> ages 1, 2, 3 (all <= max_age=3, must survive)
        for expected_frame in (2, 3, 4):
            assert tracker.update([]) == []
            assert tracker.frame_index == expected_frame
            assert original_id in tracker.tracks
            assert [t.track_id for t in tracker.active()] == [original_id]

        # Missed frame 5 -> age = 5 - 1 = 4 > max_age=3, pruned
        assert tracker.update([]) == []
        assert original_id not in tracker.tracks
        assert tracker.active() == []

        # Re-appearing at the exact same location must create a brand-new ID
        reappeared = tracker.update([_det([10, 10, 50, 50])])
        assert len(reappeared) == 1
        assert reappeared[0].track_id != original_id
        assert reappeared[0].track_id == original_id + 1
        assert reappeared[0].hits == 1

    def test_track_rematched_on_final_allowed_age_frame(self):
        tracker = SimpleTracker(iou_threshold=0.3, max_age=2)
        original_id = tracker.update([_det([10, 10, 50, 50])])[0].track_id  # frame 1
        tracker.update([])  # frame 2 (age 1)
        # Frame 3: age would be 2 (<= max_age) and detection matches -> preserved
        rematched = tracker.update([_det([12, 12, 52, 52])])
        assert rematched[0].track_id == original_id
        assert rematched[0].hits == 2
        assert rematched[0].last_seen == 3

    def test_max_age_zero_expires_after_single_missed_frame(self):
        tracker = SimpleTracker(iou_threshold=0.3, max_age=0)
        first_id = tracker.update([_det([10, 10, 50, 50])])[0].track_id
        assert len(tracker.active()) == 1

        tracker.update([])
        assert tracker.tracks == {}
        assert tracker.active() == []

        next_id = tracker.update([_det([10, 10, 50, 50])])[0].track_id
        assert next_id == first_id + 1

    def test_stale_track_pruned_during_non_empty_frame(self):
        tracker = SimpleTracker(iou_threshold=0.3, max_age=1)
        initial = tracker.update([_det([10, 10, 50, 50]), _det([200, 200, 240, 240])])
        keep_id, drop_id = initial[0].track_id, initial[1].track_id

        # Frame 2: only keep_id seen; drop_id age = 1 <= 1 (retained)
        tracker.update([_det([11, 11, 51, 51])])
        assert set(tracker.tracks.keys()) == {keep_id, drop_id}

        # Frame 3: only keep_id seen; drop_id age = 2 > 1 (pruned)
        tracker.update([_det([12, 12, 52, 52])])
        assert set(tracker.tracks.keys()) == {keep_id}

    def test_exact_iou_threshold_boundary(self):
        # [0, 0, 10, 10] vs [5, 0, 15, 10] -> IoU = 50 / 150 = 1/3
        exact = 50.0 / 150.0

        t_match = SimpleTracker(iou_threshold=exact, max_age=2)
        first_id = t_match.update([_det([0, 0, 10, 10])])[0].track_id
        second = t_match.update([_det([5, 0, 15, 10])])
        assert second[0].track_id == first_id

        t_no_match = SimpleTracker(iou_threshold=exact + 1e-6, max_age=2)
        first_id = t_no_match.update([_det([0, 0, 10, 10])])[0].track_id
        second = t_no_match.update([_det([5, 0, 15, 10])])
        assert second[0].track_id != first_id

    @pytest.mark.parametrize("use_numpy", [True, False])
    def test_degenerate_zero_area_and_inverted_boxes_no_warnings_or_false_matches(
        self, monkeypatch, use_numpy
    ):
        if not use_numpy:
            monkeypatch.setattr(tracker_mod, "np", None)

        tracker = SimpleTracker(iou_threshold=0.3, max_age=2)
        valid = tracker.update([_det([10, 10, 50, 50])])
        valid_id = valid[0].track_id

        degenerate_dets = [
            _det([20, 20, 20, 40]),  # zero width
            _det([20, 20, 40, 20]),  # zero height
            _det([25, 25, 25, 25]),  # zero-area point
            _det([50, 50, 10, 10]),  # inverted box over same coordinates
        ]
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            out = tracker.update(degenerate_dets)

        assert not caught
        assert len(out) == len(degenerate_dets)
        # None of the degenerate detections may falsely match the valid track
        assert all(t.track_id != valid_id for t in out)
        assert len({t.track_id for t in out}) == len(degenerate_dets)

        # Next frame: a valid detection at [12, 12, 52, 52] must still match valid_id
        # and not any of the degenerate tracks.
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            rematched = tracker.update([_det([12, 12, 52, 52])])

        assert not caught
        assert rematched[0].track_id == valid_id

    @pytest.mark.parametrize("use_numpy", [True, False])
    def test_high_overlap_multi_object_matching_is_one_to_one(self, monkeypatch, use_numpy):
        if not use_numpy:
            monkeypatch.setattr(tracker_mod, "np", None)

        tracker = SimpleTracker(iou_threshold=0.3, max_age=5)
        # Two heavily overlapping existing tracks (IoU ~ 0.68)
        initial = tracker.update([_det([0, 0, 100, 100]), _det([10, 10, 110, 110])])
        id1, id2 = initial[0].track_id, initial[1].track_id

        # Frame 2: two detections shifted slightly; each overlaps both tracks above 0.3,
        # but each has strictly higher IoU with its own track.
        f2 = tracker.update([_det([2, 2, 102, 102]), _det([12, 12, 112, 112])])
        assert [t.track_id for t in f2] == [id1, id2]

        # Frame 3: three detections all heavily overlapping the same two tracks.
        # Each existing track can be claimed at most once; the 3rd spawns a new track.
        f3 = tracker.update(
            [
                _det([3, 3, 103, 103]),
                _det([4, 4, 104, 104]),
                _det([13, 13, 113, 113]),
            ]
        )
        assigned_ids = [t.track_id for t in f3]
        assert len(set(assigned_ids)) == 3
        assert assigned_ids[0] == id1
        assert assigned_ids[1] == id2
        assert assigned_ids[2] not in (id1, id2)

    def test_numpy_and_python_fallback_equivalence(self, monkeypatch):
        sequence = [
            [_det([10, 10, 60, 60]), _det([30, 30, 80, 80]), _det([200, 200, 260, 260])],
            [_det([12, 12, 62, 62]), _det([32, 32, 82, 82]), _det([300, 10, 350, 60])],
            [],
            [_det([14, 14, 64, 64]), _det([202, 202, 262, 262]), _det([40, 40, 40, 40])],
            [_det([16, 16, 66, 66])],
            [],
            [],
            [_det([18, 18, 68, 68]), _det([500, 500, 540, 540])],
        ]

        def run_all() -> list:
            tracker = SimpleTracker(iou_threshold=0.3, max_age=2)
            out = []
            for frame_dets in sequence:
                tracks = tracker.update(frame_dets)
                out.append(
                    (
                        tracker.frame_index,
                        [(t.track_id, t.bbox, t.hits, t.last_seen) for t in tracks],
                        sorted(tracker.tracks.keys()),
                        sorted(t.track_id for t in tracker.active()),
                    )
                )
            return out

        numpy_result = run_all()
        monkeypatch.setattr(tracker_mod, "np", None)
        python_result = run_all()

        assert numpy_result == python_result

    def test_reset_clears_tracks_and_frame_index(self):
        tracker = SimpleTracker(iou_threshold=0.3, max_age=5)
        first = tracker.update([_det([10, 10, 50, 50]), _det([100, 100, 140, 140])])
        assert len(first) == 2
        assert tracker.frame_index == 1

        tracker.reset()
        assert tracker.tracks == {}
        assert tracker.frame_index == 0
        assert tracker.active() == []

        after = tracker.update([_det([10, 10, 50, 50])])
        assert tracker.frame_index == 1
        assert after[0].first_seen == 1
        assert after[0].hits == 1


# ===========================================================================
# detection/traffic_density.py tests
# ===========================================================================


class TestDensityClassificationAndHelpers:
    def test_levels_and_density_colors_are_consistent(self):
        assert LEVELS == ("CLEAR", "LIGHT", "MODERATE", "HEAVY", "CONGESTED")
        assert set(DENSITY_COLORS.keys()) == set(LEVELS)
        for color in DENSITY_COLORS.values():
            assert isinstance(color, tuple) and len(color) == 3
            assert all(isinstance(c, int) and 0 <= c <= 255 for c in color)

    @pytest.mark.parametrize(
        "count, expected",
        [
            (-5, "CLEAR"),
            (0, "CLEAR"),
            (1, "CLEAR"),
            (3, "CLEAR"),
            (4, "LIGHT"),
            (6, "LIGHT"),
            (8, "LIGHT"),
            (9, "MODERATE"),
            (12, "MODERATE"),
            (15, "MODERATE"),
            (16, "HEAVY"),
            (20, "HEAVY"),
            (25, "HEAVY"),
            (26, "CONGESTED"),
            (100, "CONGESTED"),
        ],
    )
    def test_categorize_all_levels_and_exact_boundaries(self, count, expected):
        assert categorize(count) == expected

    @pytest.mark.parametrize(
        "region, expected",
        [
            ([[0.0, 0.0], [1.0, 0.0], [1.0, 1.0], [0.0, 1.0]], True),
            ([[0.25, 0.5], [0.75, 0.5], [0.5, 0.9]], True),
            ([], True),
            ([[0, 0], [100, 0], [100, 100], [0, 100]], False),
            ([[0.0, 0.0], [1.01, 0.0], [0.5, 0.5]], False),
            ([[-0.1, 0.0], [0.5, 0.0], [0.5, 0.5]], False),
        ],
    )
    def test_is_normalized(self, region, expected):
        assert _is_normalized(region) is expected


class TestTrafficDensityPolygonsAndCounting:
    def test_init_with_list_empty_and_degenerate_lanes(self):
        # List of lane names
        det_list = TrafficDensityDetector(_density_config(lanes=["north", "south"]))
        assert set(det_list.lanes.keys()) == {"north", "south"}
        assert det_list.lane_polys["north"] is None
        assert det_list._lane_polygon("north", 100, 100) is None
        assert det_list._lane_pts("north", 100, 100) is None

        # Empty lanes dict
        det_empty = TrafficDensityDetector(_density_config(lanes={}))
        assert det_empty.lanes == {}
        frame = np.zeros((100, 100, 3), dtype=np.uint8)
        result = det_empty.process_frame(frame, [_det([10, 10, 30, 30])])
        assert result["total_vehicles"] == 0
        assert result["lane_counts"] == {}
        assert result["density_levels"] == {}

        # Degenerate (< 3 vertices) region
        det_degen = TrafficDensityDetector(
            _density_config(
                lanes={
                    "zero": {"region": []},
                    "one": {"region": [[0.2, 0.2]]},
                    "two": {"region": [[0.1, 0.1], [0.9, 0.9]]},
                }
            )
        )
        for lane in ("zero", "one", "two"):
            assert det_degen.lane_polys[lane] is None
            assert det_degen._lane_polygon(lane, 200, 200) is None
            assert det_degen._lane_pts(lane, 200, 200) is None
        assert det_degen.lane_for_point((50.0, 50.0), 200, 200) is None

    def test_lane_for_point_inside_outside_and_boundary_normalized(self):
        detector = TrafficDensityDetector(_density_config())
        w, h = 200, 100

        # Strictly inside each quadrant
        assert detector.lane_for_point((50.0, 25.0), w, h) == "north"
        assert detector.lane_for_point((150.0, 25.0), w, h) == "east"
        assert detector.lane_for_point((150.0, 75.0), w, h) == "south"
        assert detector.lane_for_point((50.0, 75.0), w, h) == "west"

        # Strictly outside frame bounds
        assert detector.lane_for_point((-1.0, 25.0), w, h) is None
        assert detector.lane_for_point((201.0, 25.0), w, h) is None
        assert detector.lane_for_point((50.0, 105.0), w, h) is None

        # On polygon boundary edges and vertices (shapely contains() is strictly interior)
        assert detector.lane_for_point((100.0, 25.0), w, h) is None  # shared vertical edge
        assert detector.lane_for_point((50.0, 50.0), w, h) is None  # shared horizontal edge
        assert detector.lane_for_point((100.0, 50.0), w, h) is None  # center vertex
        assert detector.lane_for_point((0.0, 0.0), w, h) is None  # outer corner vertex

    def test_pixel_coordinate_polygons_and_concave_shape(self):
        # Pixel coordinates (> 1.0) must not be rescaled by frame width/height
        lanes = {
            "l_shape": {
                "region": [
                    [10, 10],
                    [110, 10],
                    [110, 50],
                    [50, 50],
                    [50, 110],
                    [10, 110],
                ]
            }
        }
        detector = TrafficDensityDetector(_density_config(lanes=lanes))
        assert detector.normalized["l_shape"] is False

        # Inside horizontal arm and vertical arm of the L
        assert detector.lane_for_point((90.0, 30.0), 640, 480) == "l_shape"
        assert detector.lane_for_point((30.0, 90.0), 640, 480) == "l_shape"
        # Inside the concave notch (outside polygon)
        assert detector.lane_for_point((80.0, 80.0), 640, 480) is None
        # On boundary edge of the notch
        assert detector.lane_for_point((50.0, 80.0), 640, 480) is None

    def test_overlapping_polygons_assign_first_defined_lane(self):
        lanes = {
            "first": {"region": [[0.0, 0.0], [0.7, 0.0], [0.7, 1.0], [0.0, 1.0]]},
            "second": {"region": [[0.3, 0.0], [1.0, 0.0], [1.0, 1.0], [0.3, 1.0]]},
        }
        detector = TrafficDensityDetector(_density_config(lanes=lanes))
        # Point (50, 50) in 100x100 is inside both -> assigned to "first"
        assert detector.lane_for_point((50.0, 50.0), 100, 100) == "first"
        # Point (85, 50) is only inside "second"
        assert detector.lane_for_point((85.0, 50.0), 100, 100) == "second"

    def test_polygon_and_pts_caches_keyed_by_dimensions(self):
        detector = TrafficDensityDetector(_density_config())
        poly_a1 = detector._lane_polygon("north", 100, 100)
        poly_a2 = detector._lane_polygon("north", 100, 100)
        poly_b = detector._lane_polygon("north", 200, 100)
        assert poly_a1 is poly_a2
        assert poly_a1 is not poly_b

        pts_a1 = detector._lane_pts("north", 100, 100)
        pts_a2 = detector._lane_pts("north", 100, 100)
        pts_b = detector._lane_pts("north", 200, 100)
        assert pts_a1 is pts_a2
        assert pts_a1 is not pts_b
        assert pts_b.dtype == np.int32
        assert pts_b.tolist() == [[0, 0], [100, 0], [100, 50], [0, 50]]

    def test_process_frame_uses_ground_point_and_returns_expected_schema(self):
        detector = TrafficDensityDetector(_density_config())
        frame = np.zeros((100, 100, 3), dtype=np.uint8)

        detections = [
            # Box spans north/west vertically, center at (25, 45) in north,
            # but bottom-center ground point is (25, 70) -> west!
            _det([15, 20, 35, 70], name="car", confidence=0.91),
            # Ground point (25, 30) -> north
            _det([15, 10, 35, 30], name="truck", confidence=0.82),
            # Ground point (75, 40) -> east
            _det([65, 15, 85, 40], name="bus", confidence=0.76),
            # Ground point (50, 25) -> on boundary between north and east -> excluded
            _det([40, 5, 60, 25], name="car", confidence=0.95),
            # Ground point (120, 25) -> outside all polygons -> excluded
            _det([110, 5, 130, 25], name="car", confidence=0.88),
        ]

        result = detector.process_frame(frame, detections)

        assert set(result.keys()) == {
            "timestamp",
            "total_vehicles",
            "lane_counts",
            "lane_vehicles",
            "density_levels",
            "signal_recommendations",
            "detector",
        }
        # Timestamp is valid ISO-8601
        parsed_ts = datetime.fromisoformat(result["timestamp"])
        assert parsed_ts.tzinfo is not None

        assert result["lane_counts"] == {"north": 1, "east": 1, "south": 0, "west": 1}
        assert result["total_vehicles"] == 3
        assert result["lane_vehicles"]["west"] == [
            {"bbox": [15, 20, 35, 70], "class_name": "car", "confidence": 0.91}
        ]
        assert result["lane_vehicles"]["north"] == [
            {"bbox": [15, 10, 35, 30], "class_name": "truck", "confidence": 0.82}
        ]
        assert result["lane_vehicles"]["south"] == []

    def test_process_frame_density_levels_and_signal_recommendations(self):
        # Single full-frame lane to test exact counts -> levels & signal recommendations
        lanes = {"main": {"region": [[0.0, 0.0], [1.0, 0.0], [1.0, 1.0], [0.0, 1.0]]}}
        detector = TrafficDensityDetector(_density_config(lanes=lanes))
        frame = np.zeros((100, 100, 3), dtype=np.uint8)

        cases = [
            # (count, expected_level, expected_green, expected_suggested_green)
            (0, "CLEAR", False, 8),
            (3, "CLEAR", False, 14),
            (4, "LIGHT", False, 16),
            (5, "LIGHT", False, 18),
            (6, "LIGHT", True, 20),
            (8, "LIGHT", True, 24),
            (9, "MODERATE", True, 26),
            (15, "MODERATE", True, 38),
            (16, "HEAVY", True, 40),
            (18, "HEAVY", True, 44),
            (19, "HEAVY", True, 45),  # clamped at 45
            (25, "HEAVY", True, 45),
            (26, "CONGESTED", True, 45),
        ]

        for count, level, green, suggested_green in cases:
            dets = [_det([20, 20, 40, 40]) for _ in range(count)]
            res = detector.process_frame(frame, dets)
            assert res["total_vehicles"] == count
            assert res["density_levels"]["main"] == {"vehicle_count": count, "level": level}
            assert res["signal_recommendations"]["main"] == {
                "green": green,
                "suggested_green": suggested_green,
            }

    def test_process_frame_calls_detect_when_detections_is_none(self, monkeypatch):
        detector = TrafficDensityDetector(_density_config())
        frame = np.zeros((100, 100, 3), dtype=np.uint8)
        called = []

        def fake_detect(img):
            called.append(img.shape)
            return [_det([10, 10, 30, 30], name="car", confidence=0.85)]

        monkeypatch.setattr(detector, "detect", fake_detect)
        result = detector.process_frame(frame, detections=None)

        assert called == [(100, 100, 3)]
        assert result["total_vehicles"] == 1
        assert result["lane_counts"]["north"] == 1


class TestDrawDetectionsOverlay:
    def test_draw_detections_with_empty_and_none_detections(self):
        detector = TrafficDensityDetector(_density_config())

        for dets in (None, []):
            frame = np.zeros((240, 320, 3), dtype=np.uint8)
            analysis = detector.process_frame(frame, [])
            rendered = detector.draw_detections(frame, analysis, detections=dets)

            assert rendered is frame
            assert rendered.shape == (240, 320, 3)
            assert rendered.dtype == np.uint8
            # Lane overlays and labels should draw onto the blank frame
            assert np.any(rendered > 0)

    def test_draw_detections_with_populated_detections_and_all_levels(self):
        lanes = {
            f"lane_{i}": {
                "region": [
                    [i * 0.2, 0.1],
                    [(i + 1) * 0.2, 0.1],
                    [(i + 1) * 0.2, 0.9],
                    [i * 0.2, 0.9],
                ]
            }
            for i in range(len(LEVELS))
        }
        detector = TrafficDensityDetector(_density_config(lanes=lanes))
        frame = np.full((300, 500, 3), 20, dtype=np.uint8)
        baseline = frame.copy()

        analysis = {
            "lane_counts": {f"lane_{i}": i * 7 for i in range(len(LEVELS))},
            "density_levels": {
                f"lane_{i}": {"vehicle_count": i * 7, "level": level}
                for i, level in enumerate(LEVELS)
            },
        }
        detections = [
            _det([10, 2, 60, 50], name="car", confidence=0.95),  # near top edge (y1 < 14)
            _det([120, 80, 200, 160], name="truck", confidence=0.73),
            _det([300, 150, 380, 240], name="bus", confidence=0.88),
        ]

        rendered = detector.draw_detections(frame, analysis, detections=detections)

        assert rendered.shape == (300, 500, 3)
        assert rendered.dtype == np.uint8
        assert not np.array_equal(rendered, baseline)

    def test_draw_detections_handles_empty_analysis_unknown_level_and_no_drawable_lanes(self):
        # Unknown level falls back to default color without raising KeyError
        detector = TrafficDensityDetector(_density_config())
        frame = np.zeros((160, 200, 3), dtype=np.uint8)
        rendered = detector.draw_detections(
            frame,
            analysis={"density_levels": {"north": {"level": "UNKNOWN_LEVEL"}}},
            detections=[],
        )
        assert rendered.shape == (160, 200, 3)
        assert rendered.dtype == np.uint8

        # Empty analysis dict
        frame2 = np.zeros((160, 200, 3), dtype=np.uint8)
        rendered2 = detector.draw_detections(frame2, analysis={}, detections=None)
        assert rendered2.shape == (160, 200, 3)
        assert rendered2.dtype == np.uint8

        # No drawable lanes (empty or < 3 points) + no detections leaves frame intact
        empty_detector = TrafficDensityDetector(
            _density_config(lanes={"bad": {"region": [[0.1, 0.1], [0.5, 0.5]]}})
        )
        frame3 = np.full((120, 160, 3), 42, dtype=np.uint8)
        expected = frame3.copy()
        rendered3 = empty_detector.draw_detections(frame3, analysis={}, detections=[])
        assert rendered3.shape == (120, 160, 3)
        assert rendered3.dtype == np.uint8
        assert np.array_equal(rendered3, expected)
