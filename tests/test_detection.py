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


def test_detector_locks_serialize_concurrent_model_predict():
    import threading
    import time

    from detection.emergency import EmergencyAccidentDetector

    class FakeModel:
        def __init__(self):
            self.names = {0: "car", 1: "ambulance"}
            self.in_flight = 0
            self.max_in_flight = 0
            self.guard = threading.Lock()

        def predict(self, **kwargs):
            with self.guard:
                self.in_flight += 1
                self.max_in_flight = max(self.max_in_flight, self.in_flight)
            try:
                time.sleep(0.03)
                return []
            finally:
                with self.guard:
                    self.in_flight -= 1

    density = TrafficDensityDetector(detector_config())
    density.model = FakeModel()
    emergency = EmergencyAccidentDetector(detector_config())
    emergency.model = FakeModel()
    frame = np.zeros((64, 64, 3), dtype=np.uint8)

    errors = []

    def call_density():
        try:
            density.detect(frame)
        except Exception as exc:
            errors.append(exc)

    def call_emergency():
        try:
            emergency.analyze_emergency_situation(frame)
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=call_density) for _ in range(4)] + [
        threading.Thread(target=call_emergency) for _ in range(4)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5.0)

    assert errors == []
    assert density.model.max_in_flight == 1
    assert emergency.model.max_in_flight == 1
