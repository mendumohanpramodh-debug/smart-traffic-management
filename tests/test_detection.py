from __future__ import annotations

import numpy as np
import pytest

from detection.tracker import SimpleTracker, iou
from detection.traffic_density import TrafficDensityDetector, categorize
from detection.violations import ViolationDetector

QUADRANTS = {
    "north": {"name": "north", "region": [[0, 0], [0.5, 0], [0.5, 0.5], [0, 0.5]]},
    "east": {"name": "east", "region": [[0.5, 0], [1, 0], [1, 0.5], [0.5, 0.5]]},
    "south": {"name": "south", "region": [[0.5, 0.5], [1, 0.5], [1, 1], [0.5, 1]]},
    "west": {"name": "west", "region": [[0, 0.5], [0.5, 0.5], [0.5, 1], [0, 1]]},
}


def detector_config():
    return {
        "models": {
            "detector": "models/does-not-exist.pt",
            "confidence": 0.35,
            "device": "cpu",
            "vehicle_classes": ["car", "motorcycle", "truck"],
            "allow_download": False,
        },
        "lanes": QUADRANTS,
        "stopline": {"enabled": True, "y": 0.5, "lane": "south"},
        "violations": {"red_light": True, "footpath": True, "cooldown_seconds": 8},
        "footpath_regions": {},
    }


def det(bbox, name="car", confidence=0.9):
    return {"bbox": bbox, "class_id": 2, "name": name, "confidence": confidence}


def test_density_levels():
    assert categorize(0) == "CLEAR"
    assert categorize(3) == "CLEAR"
    assert categorize(4) == "LIGHT"
    assert categorize(8) == "LIGHT"
    assert categorize(9) == "MODERATE"
    assert categorize(15) == "MODERATE"
    assert categorize(16) == "HEAVY"
    assert categorize(25) == "HEAVY"
    assert categorize(26) == "CONGESTED"


def test_lane_assignment_uses_ground_point():
    density = TrafficDensityDetector(detector_config())
    frame = np.zeros((100, 100, 3), dtype=np.uint8)
    detections = [
        det([10, 10, 30, 40]),   # bottom-centre (20, 40) -> north
        det([70, 20, 90, 40]),   # (80, 40) -> east
        det([70, 70, 90, 90]),   # (80, 90) -> south
        det([10, 70, 30, 90]),   # (20, 90) -> west
        det([45, 10, 55, 20]),   # (50, 20) on a boundary, not inside any
    ]
    analysis = density.process_frame(frame, detections)
    assert analysis["lane_counts"] == {"north": 1, "east": 1, "south": 1, "west": 1}
    assert analysis["total_vehicles"] == 4
    assert set(analysis["density_levels"]) == set(QUADRANTS)
    assert density.lane_for_point((20, 40), 100, 100) == "north"
    assert density.lane_for_point((80, 90), 100, 100) == "south"
    assert density.lane_for_point((50, 50), 100, 100) is None


def test_detector_reports_missing_model_instead_of_downloading():
    density = TrafficDensityDetector(detector_config())
    assert density.available is False
    info = density.model_info()
    assert info["available"] is False
    assert "no model file found" in info["error"]
    assert density.detect(np.zeros((10, 10, 3), dtype=np.uint8)) == []


def test_iou_and_tracker_identity():
    assert iou([0, 0, 10, 10], [0, 0, 10, 10]) == pytest.approx(1.0)
    assert iou([0, 0, 10, 10], [20, 20, 30, 30]) == 0.0

    tracker = SimpleTracker(iou_threshold=0.3, max_age=2)
    first = tracker.update([det([10, 10, 30, 30])])
    assert len(first) == 1
    track_id = first[0].track_id

    second = tracker.update([det([12, 12, 32, 32])])
    assert second[0].track_id == track_id
    assert second[0].hits == 2

    # A track survives up to max_age missed frames and is then dropped.
    tracker.update([])
    tracker.update([])
    assert tracker.active() != []
    tracker.update([])
    assert tracker.active() == []
    assert tracker.update([det([12, 12, 32, 32])])[0].track_id != track_id


def test_iou_matrix_matches_scalar_iou_and_handles_degenerate_boxes():
    import warnings
    from detection.tracker import _iou_matrix

    det_boxes = [
        [0, 0, 10, 10],
        [5, 0, 15, 10],
        [20, 20, 30, 30],
        [10, 10, 10, 20],  # zero width
        [10, 10, 20, 10],  # zero height
        [10, 10, 10, 10],  # zero area
        [20, 20, 10, 10],  # inverted
    ]
    track_boxes = [
        [0, 0, 10, 10],
        [5, 5, 15, 15],
        [10, 10, 10, 10],
        [100, 100, 120, 120],
    ]

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        matrix = _iou_matrix(det_boxes, track_boxes)

    assert not caught
    assert matrix.shape == (len(det_boxes), len(track_boxes))
    for i, db in enumerate(det_boxes):
        for j, tb in enumerate(track_boxes):
            assert matrix[i, j] == pytest.approx(iou(db, tb))

    assert _iou_matrix([], track_boxes).shape == (0, len(track_boxes))
    assert _iou_matrix(det_boxes, []).shape == (len(det_boxes), 0)


def test_tracker_multi_vehicle_matching_and_numpy_fallback_equivalence(monkeypatch):
    import detection.tracker as tracker_mod

    frames = [
        [det([10, 10, 50, 50]), det([100, 10, 140, 50]), det([200, 100, 250, 140])],
        [det([12, 12, 52, 52]), det([205, 102, 255, 142]), det([300, 300, 340, 340])],
        [],  # missed frame retains tracks
        [det([14, 14, 54, 54]), det([102, 12, 142, 52]), det([208, 104, 258, 144])],
        [det([400, 400, 440, 440])],  # new vehicle only
    ]

    def run_sequence():
        tracker = SimpleTracker(iou_threshold=0.3, max_age=2)
        snapshots = []
        for frame_dets in frames:
            tracks = tracker.update(frame_dets)
            snapshots.append(
                ([(t.track_id, t.bbox, t.hits, t.last_seen) for t in tracks], sorted(tracker.tracks.keys()))
            )
        return snapshots

    vectorized_result = run_sequence()

    monkeypatch.setattr(tracker_mod, "np", None)
    fallback_result = run_sequence()

    assert vectorized_result == fallback_result
    # Vehicle 1 persisted across frames 0, 1, 3 with ID 1
    assert vectorized_result[0][0][0][0] == 1
    assert vectorized_result[1][0][0][0] == 1
    assert vectorized_result[3][0][0][0] == 1
    assert vectorized_result[3][0][0][2] == 3
    # Vehicle 2 was missed in frame 1 & 2 (age 2 <= max_age=2) and re-matched in frame 3
    assert vectorized_result[3][0][1][0] == 2


def test_tracker_exact_iou_threshold_and_edge_cases(monkeypatch):
    import warnings
    import detection.tracker as tracker_mod

    # [0,0,10,10] vs [5,0,15,10]: inter=50, union=150 -> IoU = 1/3
    exact_threshold = 50.0 / 150.0

    for use_numpy in (True, False):
        if not use_numpy:
            monkeypatch.setattr(tracker_mod, "np", None)

        tracker = SimpleTracker(iou_threshold=exact_threshold, max_age=1)
        # Empty detections on empty tracker
        assert tracker.update([]) == []
        assert tracker.frame_index == 1

        # Create track directly when self.tracks is empty
        t1 = tracker.update([det([0, 0, 10, 10])])
        assert len(t1) == 1
        first_id = t1[0].track_id

        # Score == iou_threshold must match
        t2 = tracker.update([det([5, 0, 15, 10])])
        assert t2[0].track_id == first_id
        assert t2[0].hits == 2

        # Degenerate zero-area boxes must not raise warnings or falsely match
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            t3 = tracker.update([det([5, 0, 5, 10]), det([5, 0, 15, 0])])
        assert not caught
        assert len(t3) == 2
        assert all(t.track_id != first_id for t in t3)

        # Two empty frames prune tracks with max_age=1
        assert tracker.update([]) == []
        assert tracker.update([]) == []
        assert tracker.tracks == {}


def _crossing_tracker():
    tracker = SimpleTracker(iou_threshold=0.3, max_age=5)
    tracker.update([det([10, 20, 30, 60])])
    return tracker.update([det([10, 40, 30, 80])])


def test_red_light_violation_fires_once_on_stop_line_crossing(tmp_path):
    config = detector_config()
    config["stopline"] = {"enabled": True, "y": 0.5, "lane": "south"}
    detector = ViolationDetector(config, snapshot_dir=tmp_path)
    frame = np.zeros((100, 100, 3), dtype=np.uint8)
    tracks = _crossing_tracker()

    result = detector.analyze(
        frame,
        tracks,
        {"south": "RED"},
        lane_for_point=lambda point: "south",
        now=100.0,
    )
    assert result["total_violations"] == 1
    violation = result["red_light_violations"][0]
    assert violation["type"] == "RED_LIGHT"
    assert violation["lane_id"] == "south"
    assert violation["snapshot"] and (tmp_path / violation["snapshot"].split("/")[-1]).exists()

    # The same track must not be flagged twice.
    again = detector.analyze(
        frame,
        tracks,
        {"south": "RED"},
        lane_for_point=lambda point: "south",
        now=200.0,
    )
    assert again["total_violations"] == 0


def test_no_violation_when_signal_is_green(tmp_path):
    config = detector_config()
    detector = ViolationDetector(config, snapshot_dir=tmp_path)
    frame = np.zeros((100, 100, 3), dtype=np.uint8)
    result = detector.analyze(
        frame,
        _crossing_tracker(),
        {"south": "GREEN"},
        lane_for_point=lambda point: "south",
        now=100.0,
    )
    assert result["total_violations"] == 0


def test_unmapped_vehicle_cannot_trigger_red_light(tmp_path):
    config = detector_config()
    detector = ViolationDetector(config, snapshot_dir=tmp_path)
    frame = np.zeros((100, 100, 3), dtype=np.uint8)
    result = detector.analyze(
        frame,
        _crossing_tracker(),
        {"south": "RED"},
        lane_for_point=lambda point: None,
        now=100.0,
    )
    assert result["total_violations"] == 0


def test_per_lane_stop_lines(tmp_path):
    config = detector_config()
    config["stopline"] = {"enabled": True, "y": 0.6, "lane": "south", "y_by_lane": {"north": 0.4}}
    detector = ViolationDetector(config, snapshot_dir=tmp_path)
    assert detector._line_y(100, "north") == pytest.approx(40.0)
    assert detector._line_y(100, "south") == pytest.approx(60.0)
    assert detector._line_y(100) == pytest.approx(60.0)


def test_footpath_region_violation(tmp_path):
    config = detector_config()
    config["footpath_regions"] = {"sidewalk": [[0, 0], [1, 0], [1, 1], [0, 1]]}
    detector = ViolationDetector(config, snapshot_dir=tmp_path)
    frame = np.zeros((100, 100, 3), dtype=np.uint8)
    result = detector.analyze(
        frame,
        _crossing_tracker(),
        {"south": "GREEN"},
        lane_for_point=lambda point: "south",
        now=100.0,
    )
    assert result["counts"]["footpath"] == 1
