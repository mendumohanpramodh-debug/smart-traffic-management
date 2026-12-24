"""Comprehensive unit tests for detection/violations.py and detection/emergency.py."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import cv2
import numpy as np
import pytest

import detection.emergency as emergency_mod
from detection.emergency import EmergencyAccidentDetector
from detection.tracker import SimpleTracker, Track
from detection.traffic_density import TrafficDensityDetector
from detection.violations import ViolationDetector

# ---------------------------------------------------------------------------
# Shared helpers & fakes
# ---------------------------------------------------------------------------

QUADRANT_LANES = {
    "north": {"name": "North approach", "region": [[0.0, 0.0], [0.5, 0.0], [0.5, 0.5], [0.0, 0.5]]},
    "east": {"name": "East approach", "region": [[0.5, 0.0], [1.0, 0.0], [1.0, 0.5], [0.5, 0.5]]},
    "south": {"name": "South approach", "region": [[0.5, 0.5], [1.0, 0.5], [1.0, 1.0], [0.5, 1.0]]},
    "west": {"name": "West approach", "region": [[0.0, 0.5], [0.5, 0.5], [0.5, 1.0], [0.0, 1.0]]},
}


def _violation_config(**overrides) -> dict:
    cfg = {
        "stopline": {"enabled": True, "y": 0.5, "lane": "south", "y_by_lane": {}},
        "violations": {
            "red_light": True,
            "footpath": True,
            "cooldown_seconds": 8.0,
            "min_confidence": 0.4,
        },
        "footpath_regions": {
            "left_walk": [[0.0, 0.0], [0.3, 0.0], [0.3, 1.0], [0.0, 1.0]],
        },
    }
    cfg.update(overrides)
    return cfg


def _make_track(
    track_id: int,
    bbox: list[int],
    *,
    prev_bbox: list[int] | None = None,
    name: str = "car",
    confidence: float = 0.85,
) -> Track:
    centroid = Track._centroid(bbox)
    track = Track(
        track_id=track_id,
        bbox=list(bbox),
        name=name,
        confidence=confidence,
        centroid=centroid,
        first_seen=1,
        last_seen=2 if prev_bbox is not None else 1,
        hits=2 if prev_bbox is not None else 1,
    )
    if prev_bbox is not None:
        track.history.append((1, Track._centroid(prev_bbox)))
        track.history.append((2, centroid))
    else:
        track.history.append((1, centroid))
    return track


def _det(bbox: list[int], name: str = "car", confidence: float = 0.9) -> dict:
    return {"bbox": bbox, "class_id": 2, "name": name, "confidence": confidence}


class _FakeScalar:
    def __init__(self, value: float | int):
        self._value = value

    def item(self) -> float | int:
        return self._value


class _FakeCoords:
    def __init__(self, coords: list[float]):
        self._coords = coords

    def tolist(self) -> list[float]:
        return list(self._coords)


class _FakeBox:
    def __init__(self, xyxy: list[float], cls_id: int, conf: float):
        self.xyxy = [_FakeCoords(xyxy)]
        self.cls = [_FakeScalar(cls_id)]
        self.conf = [_FakeScalar(conf)]


class _FakeEmergencyModel:
    def __init__(self, boxes: list[_FakeBox] | None = None, names: dict[int, str] | list[str] | None = None):
        self._boxes = boxes
        self.names = names if names is not None else {0: "ambulance", 1: "fire_truck", 2: "police"}
        self.calls: list[dict] = []

    def predict(self, source=None, verbose: bool = False):
        self.calls.append({"source": source, "verbose": verbose})
        return [SimpleNamespace(boxes=self._boxes)]


# ===========================================================================
# detection/violations.py — Footpath / restricted-zone detection
# ===========================================================================


class TestFootpathViolations:
    def test_inside_vs_outside_and_boundary_of_normalized_polygon(self, tmp_path):
        detector = ViolationDetector(_violation_config(), snapshot_dir=tmp_path)
        frame = np.zeros((100, 100, 3), dtype=np.uint8)

        # left_walk covers x in [0, 30], y in [0, 100]
        inside = _make_track(1, [5, 20, 25, 40], name="motorcycle", confidence=0.81234)  # centroid (15, 30)
        outside = _make_track(2, [50, 20, 70, 40], name="car", confidence=0.9)  # centroid (60, 30)
        on_boundary = _make_track(3, [20, 20, 40, 40], name="car", confidence=0.9)  # centroid (30, 30)

        result = detector.analyze(frame, [inside, outside, on_boundary], {"south": "GREEN"}, now=100.0)

        assert result["total_violations"] == 1
        assert result["counts"] == {"red_light": 0, "footpath": 1, "helmet": 0}
        assert result["helmet_violations"] == []
        assert result["red_light_violations"] == []
        assert len(result["footpath_violations"]) == 1

        event = result["footpath_violations"][0]
        assert event["track_id"] == 1
        assert event["lane_id"] == "left_walk"
        assert event["type"] == "FOOTPATH"
        assert event["vehicle_class"] == "motorcycle"
        assert event["confidence"] == 0.8123
        assert event["bbox"] == [5, 20, 25, 40]
        assert event["snapshot"] is not None
        assert Path(event["snapshot"]).exists()
        # Timestamp is valid ISO-8601 UTC
        datetime.fromisoformat(result["timestamp"])

    def test_pixel_coordinate_footpath_polygon(self, tmp_path):
        cfg = _violation_config(
            footpath_regions={"pixel_walk": [[10, 10], [80, 10], [80, 90], [10, 90]]},
        )
        detector = ViolationDetector(cfg, snapshot_dir=tmp_path)
        frame = np.zeros((200, 200, 3), dtype=np.uint8)

        inside = _make_track(10, [30, 30, 50, 50])  # centroid (40, 40)
        outside = _make_track(11, [100, 100, 140, 140])  # centroid (120, 120)

        result = detector.analyze(frame, [inside, outside], now=100.0)
        assert result["counts"]["footpath"] == 1
        assert result["footpath_violations"][0]["track_id"] == 10
        assert result["footpath_violations"][0]["lane_id"] == "pixel_walk"

    def test_footpath_disabled_in_config_emits_no_violations(self, tmp_path):
        cfg = _violation_config()
        cfg["violations"]["footpath"] = False
        detector = ViolationDetector(cfg, snapshot_dir=tmp_path)
        frame = np.zeros((100, 100, 3), dtype=np.uint8)

        inside = _make_track(1, [5, 20, 25, 40], confidence=0.95)
        result = detector.analyze(frame, [inside], now=100.0)
        assert result["total_violations"] == 0
        assert result["footpath_violations"] == []

    @pytest.mark.parametrize(
        ("confidence", "expected_count"),
        [
            (0.0, 0),
            (0.39, 0),
            (0.3999, 0),
            (0.4, 1),  # exact threshold passes
            (0.75, 1),
        ],
    )
    def test_confidence_threshold_filtering_for_footpath(self, tmp_path, confidence, expected_count):
        cfg = _violation_config()
        cfg["violations"]["min_confidence"] = 0.4
        detector = ViolationDetector(cfg, snapshot_dir=tmp_path)
        frame = np.zeros((100, 100, 3), dtype=np.uint8)

        track = _make_track(1, [5, 20, 25, 40], confidence=confidence)
        result = detector.analyze(frame, [track], now=100.0)
        assert result["counts"]["footpath"] == expected_count

    def test_confidence_threshold_filtering_for_red_light(self, tmp_path):
        cfg = _violation_config(footpath_regions={})
        cfg["violations"]["min_confidence"] = 0.6
        detector = ViolationDetector(cfg, snapshot_dir=tmp_path)
        frame = np.zeros((100, 100, 3), dtype=np.uint8)

        low_conf = _make_track(1, [10, 45, 30, 75], prev_bbox=[10, 10, 30, 40], confidence=0.59)
        exact_conf = _make_track(2, [50, 45, 70, 75], prev_bbox=[50, 10, 70, 40], confidence=0.60)

        result = detector.analyze(
            frame,
            [low_conf, exact_conf],
            {"south": "RED"},
            lane_for_point=lambda pt: "south",
            now=100.0,
        )
        assert result["counts"]["red_light"] == 1
        assert result["red_light_violations"][0]["track_id"] == 2

    def test_multiple_footpath_regions_flagged_independently_for_same_track(self, tmp_path):
        cfg = _violation_config(
            footpath_regions={
                "left_walk": [[0.0, 0.0], [0.3, 0.0], [0.3, 1.0], [0.0, 1.0]],
                "right_walk": [[0.7, 0.0], [1.0, 0.0], [1.0, 1.0], [0.7, 1.0]],
            }
        )
        detector = ViolationDetector(cfg, snapshot_dir=tmp_path)
        frame = np.zeros((100, 100, 3), dtype=np.uint8)

        track = _make_track(7, [5, 20, 25, 40])  # inside left_walk
        first = detector.analyze(frame, [track], now=100.0)
        assert [v["lane_id"] for v in first["footpath_violations"]] == ["left_walk"]

        # Same track moves into right_walk in the next frame
        track.update(_det([75, 20, 95, 40]), frame_index=2)
        second = detector.analyze(frame, [track], now=101.0)
        assert [v["lane_id"] for v in second["footpath_violations"]] == ["right_walk"]


# ===========================================================================
# detection/violations.py — Cooldown and deduplication behavior
# ===========================================================================


class TestCooldownAndDeduplication:
    def test_same_track_deduplicated_across_consecutive_frames_even_after_cooldown(self, tmp_path):
        cfg = _violation_config()
        cfg["violations"]["cooldown_seconds"] = 5.0
        detector = ViolationDetector(cfg, snapshot_dir=tmp_path)
        frame = np.zeros((100, 100, 3), dtype=np.uint8)

        tracker = SimpleTracker(iou_threshold=0.3, max_age=5)
        tracks_f1 = tracker.update([_det([5, 20, 25, 40])])
        r1 = detector.analyze(frame, tracks_f1, now=100.0)
        assert r1["counts"]["footpath"] == 1
        assert f"foot:{tracks_f1[0].track_id}:left_walk" in tracks_f1[0].flagged

        # Consecutive frame within cooldown
        tracks_f2 = tracker.update([_det([6, 21, 26, 41])])
        assert tracks_f2[0].track_id == tracks_f1[0].track_id
        r2 = detector.analyze(frame, tracks_f2, now=101.0)
        assert r2["counts"]["footpath"] == 0

        # Consecutive frame well after cooldown: still suppressed by track.flagged
        tracks_f3 = tracker.update([_det([7, 22, 27, 42])])
        r3 = detector.analyze(frame, tracks_f3, now=200.0)
        assert r3["counts"]["footpath"] == 0

    def test_cooldown_window_for_recreated_track_with_same_id(self, tmp_path):
        cfg = _violation_config()
        cfg["violations"]["cooldown_seconds"] = 10.0
        detector = ViolationDetector(cfg, snapshot_dir=tmp_path)
        frame = np.zeros((100, 100, 3), dtype=np.uint8)

        # Fresh Track objects with the same track_id exercise _cooldown_ok directly
        r1 = detector.analyze(frame, [_make_track(42, [5, 20, 25, 40])], now=100.0)
        assert r1["counts"]["footpath"] == 1

        # Inside cooldown (elapsed = 9.99 < 10.0) -> suppressed
        r2 = detector.analyze(frame, [_make_track(42, [5, 20, 25, 40])], now=109.99)
        assert r2["counts"]["footpath"] == 0

        # Exact cooldown boundary (elapsed = 10.0 >= 10.0) -> allowed again
        r3 = detector.analyze(frame, [_make_track(42, [5, 20, 25, 40])], now=110.0)
        assert r3["counts"]["footpath"] == 1

    def test_cooldown_is_independent_across_distinct_track_ids(self, tmp_path):
        cfg = _violation_config()
        cfg["violations"]["cooldown_seconds"] = 30.0
        detector = ViolationDetector(cfg, snapshot_dir=tmp_path)
        frame = np.zeros((100, 100, 3), dtype=np.uint8)

        r1 = detector.analyze(frame, [_make_track(1, [5, 20, 25, 40])], now=100.0)
        r2 = detector.analyze(frame, [_make_track(2, [5, 50, 25, 70])], now=101.0)
        assert r1["counts"]["footpath"] == 1
        assert r2["counts"]["footpath"] == 1
        assert r1["footpath_violations"][0]["track_id"] == 1
        assert r2["footpath_violations"][0]["track_id"] == 2

    def test_red_light_crossing_direction_signal_states_and_fallback_lane(self, tmp_path):
        cfg = _violation_config(
            stopline={"enabled": True, "y": 50, "lane": "south", "y_by_lane": {"north": 0.3}},
            footpath_regions={},
        )
        detector = ViolationDetector(cfg, snapshot_dir=tmp_path)
        frame = np.zeros((100, 100, 3), dtype=np.uint8)

        # Upward crossing (prev_y=60 -> curr_y=40) must NOT trigger
        upward = _make_track(1, [10, 30, 30, 50], prev_bbox=[10, 50, 30, 70])
        assert detector.analyze(frame, [upward], {"south": "RED"}, now=100.0)["total_violations"] == 0

        # Single-frame track (no previous_centroid) must NOT trigger
        single = _make_track(2, [10, 45, 30, 75])
        assert detector.analyze(frame, [single], {"south": "RED"}, now=100.0)["total_violations"] == 0

        # Downward crossing on YELLOW must NOT trigger
        yellow = _make_track(3, [10, 45, 30, 75], prev_bbox=[10, 20, 30, 40])
        assert detector.analyze(frame, [yellow], {"south": "YELLOW"}, now=100.0)["total_violations"] == 0

        # Downward crossing on RED with lane_for_point=None falls back to stopline.lane ("south")
        fallback = _make_track(4, [10, 45, 30, 75], prev_bbox=[10, 20, 30, 40])
        r_fallback = detector.analyze(frame, [fallback], {"south": "RED"}, now=100.0)
        assert r_fallback["counts"]["red_light"] == 1
        assert r_fallback["red_light_violations"][0]["lane_id"] == "south"

        # Per-lane stopline y_by_lane["north"] = 0.3 -> y=30
        north_cross = _make_track(5, [10, 25, 30, 45], prev_bbox=[10, 5, 30, 25])  # y: 15 -> 35
        r_north = detector.analyze(
            frame,
            [north_cross],
            {"north": "RED", "south": "GREEN"},
            lane_for_point=lambda pt: "north",
            now=100.0,
        )
        assert r_north["counts"]["red_light"] == 1
        assert r_north["red_light_violations"][0]["lane_id"] == "north"

    def test_red_light_disabled_in_config(self, tmp_path):
        cfg = _violation_config(footpath_regions={})
        cfg["violations"]["red_light"] = False
        detector = ViolationDetector(cfg, snapshot_dir=tmp_path)
        frame = np.zeros((100, 100, 3), dtype=np.uint8)

        crossing = _make_track(1, [10, 45, 30, 75], prev_bbox=[10, 10, 30, 40])
        result = detector.analyze(frame, [crossing], {"south": "RED"}, now=100.0)
        assert result["total_violations"] == 0


# ===========================================================================
# detection/violations.py — Empty inputs, missing polygons, edge-case boxes
# ===========================================================================


class TestViolationEdgeCases:
    def test_empty_tracks_and_none_signal_states(self, tmp_path):
        detector = ViolationDetector(_violation_config(), snapshot_dir=tmp_path)
        frame = np.zeros((100, 100, 3), dtype=np.uint8)

        result = detector.analyze(frame, [], None, now=100.0)
        assert result["total_violations"] == 0
        assert result["red_light_violations"] == []
        assert result["footpath_violations"] == []
        assert result["helmet_violations"] == []
        assert result["counts"] == {"red_light": 0, "footpath": 0, "helmet": 0}

    @pytest.mark.parametrize(
        "footpath_regions",
        [
            None,
            {},
            {"empty": []},
            {"one_point": [[0.1, 0.1]]},
            {"two_points": [[0.1, 0.1], [0.5, 0.5]]},
        ],
    )
    def test_missing_or_invalid_footpath_polygons_do_not_crash(self, tmp_path, footpath_regions):
        cfg = _violation_config()
        if footpath_regions is None:
            cfg.pop("footpath_regions", None)
        else:
            cfg["footpath_regions"] = footpath_regions
        detector = ViolationDetector(cfg, snapshot_dir=tmp_path)
        frame = np.zeros((100, 100, 3), dtype=np.uint8)

        track = _make_track(1, [5, 20, 25, 40])
        result = detector.analyze(frame, [track], {"south": "GREEN"}, now=100.0)
        assert result["counts"]["footpath"] == 0

    def test_minimal_empty_config_uses_safe_defaults(self, tmp_path):
        detector = ViolationDetector({}, snapshot_dir=tmp_path)
        frame = np.zeros((100, 100, 3), dtype=np.uint8)
        assert detector.stopline_enabled is True
        assert detector.red_light_enabled is True
        assert detector.footpath_enabled is True
        result = detector.analyze(frame, [], now=100.0)
        assert result["total_violations"] == 0

    @pytest.mark.parametrize(
        ("bbox", "expect_footpath"),
        [
            ([15, 30, 15, 50], True),  # zero-width box, centroid (15, 40) inside left_walk
            ([10, 40, 20, 40], True),  # zero-height box, centroid (15, 40) inside left_walk
            ([15, 40, 15, 40], True),  # zero-area point box inside left_walk
            ([25, 50, 5, 30], True),  # inverted coordinates, centroid (15, 40) inside left_walk
            ([-50, -50, -10, -10], False),  # fully negative out-of-frame coordinates
            ([5000, 5000, 5100, 5100], False),  # far outside frame bounds
        ],
    )
    def test_edge_case_bounding_boxes(self, tmp_path, bbox, expect_footpath):
        detector = ViolationDetector(_violation_config(), snapshot_dir=tmp_path)
        frame = np.zeros((100, 100, 3), dtype=np.uint8)
        track = _make_track(1, bbox)

        result = detector.analyze(frame, [track], {"south": "GREEN"}, now=100.0)
        assert result["counts"]["footpath"] == (1 if expect_footpath else 0)

    def test_snapshot_write_failure_returns_none_without_dropping_violation(self, tmp_path, monkeypatch):
        detector = ViolationDetector(_violation_config(), snapshot_dir=tmp_path)
        frame = np.zeros((100, 100, 3), dtype=np.uint8)

        def fail_imwrite(*args, **kwargs):
            raise OSError("disk full")

        monkeypatch.setattr(cv2, "imwrite", fail_imwrite)
        result = detector.analyze(frame, [_make_track(1, [5, 20, 25, 40])], now=100.0)
        assert result["counts"]["footpath"] == 1
        assert result["footpath_violations"][0]["snapshot"] is None

    def test_draw_violations_renders_overlays_and_respects_stopline_toggle(self, tmp_path):
        cfg = _violation_config()
        detector = ViolationDetector(cfg, snapshot_dir=tmp_path)
        base = np.zeros((120, 160, 3), dtype=np.uint8)
        frame = base.copy()
        violations = {
            "red_light_violations": [{"track_id": 1, "bbox": [20, 40, 60, 80]}],
            "footpath_violations": [{"track_id": 2, "bbox": [5, 10, 30, 50]}],
        }
        returned = detector.draw_violations(frame, violations)
        assert returned is frame
        assert not np.array_equal(frame, base)

        # With stopline disabled and no violations, frame stays untouched
        cfg_disabled = _violation_config(stopline={"enabled": False, "y": 0.5, "lane": "south"})
        detector_off = ViolationDetector(cfg_disabled, snapshot_dir=tmp_path)
        untouched = base.copy()
        detector_off.draw_violations(untouched, {"red_light_violations": [], "footpath_violations": []})
        assert np.array_equal(untouched, base)


# ===========================================================================
# detection/emergency.py — Availability, detection, negative cases, multi-lane
# ===========================================================================


class TestEmergencyAvailabilityAndLoading:
    def test_unavailable_by_default_when_no_emergency_model_configured(self):
        detector = EmergencyAccidentDetector({"models": {"emergency": None}})
        assert detector.available is False
        assert detector.model is None
        assert detector.model_path is None
        assert "stock COCO" in detector.reason

        frame = np.zeros((100, 100, 3), dtype=np.uint8)
        result = detector.analyze_emergency_situation(frame)
        assert result["available"] is False
        assert result["_status"] == "unavailable_v1"
        assert result["emergency_vehicles"] == []
        assert result["accidents"] == []
        assert result["_reason"] == detector.reason
        datetime.fromisoformat(result["timestamp"])

    def test_unavailable_when_configured_model_file_does_not_exist(self, tmp_path):
        missing = tmp_path / "missing_emergency.pt"
        detector = EmergencyAccidentDetector({"models": {"emergency": str(missing)}})
        assert detector.available is False
        assert detector.model is None

    def test_unavailable_when_yolo_import_is_none(self, tmp_path, monkeypatch):
        weights = tmp_path / "emergency.pt"
        weights.write_bytes(b"fake")
        monkeypatch.setattr(emergency_mod, "YOLO", None)

        detector = EmergencyAccidentDetector({"models": {"emergency": str(weights)}})
        assert detector.available is False

    def test_load_failure_sets_reason_and_remains_unavailable(self, tmp_path, monkeypatch):
        weights = tmp_path / "corrupt.pt"
        weights.write_bytes(b"corrupt")

        def broken_yolo(path: str):
            raise RuntimeError("invalid weights file")

        monkeypatch.setattr(emergency_mod, "YOLO", broken_yolo)
        detector = EmergencyAccidentDetector({"models": {"emergency": str(weights)}})
        assert detector.available is False
        assert "failed to load emergency model" in detector.reason
        assert "invalid weights file" in detector.reason

    def test_loads_custom_model_successfully_when_file_exists(self, tmp_path, monkeypatch):
        weights = tmp_path / "emergency.pt"
        weights.write_bytes(b"weights")
        fake_model = _FakeEmergencyModel(boxes=[])

        monkeypatch.setattr(emergency_mod, "YOLO", lambda path: fake_model)
        detector = EmergencyAccidentDetector({"models": {"emergency": str(weights)}})
        assert detector.available is True
        assert detector.model is fake_model
        assert detector.model_path == weights
        assert detector.reason == ""


class TestEmergencyDetectionAndNegativeCases:
    def _detector_with_model(self, tmp_path, monkeypatch, fake_model: _FakeEmergencyModel) -> EmergencyAccidentDetector:
        weights = tmp_path / "emergency.pt"
        weights.write_bytes(b"weights")
        monkeypatch.setattr(emergency_mod, "YOLO", lambda path: fake_model)
        return EmergencyAccidentDetector({"models": {"emergency": str(weights)}})

    def test_detects_emergency_classes_formats_fields_and_confidence(self, tmp_path, monkeypatch):
        boxes = [
            _FakeBox([10.9, 20.1, 50.8, 60.4], cls_id=0, conf=0.912345),
            _FakeBox([100.0, 40.0, 180.0, 120.0], cls_id=1, conf=0.654321),
        ]
        fake_model = _FakeEmergencyModel(boxes=boxes, names={0: "ambulance", 1: "fire_truck"})
        detector = self._detector_with_model(tmp_path, monkeypatch, fake_model)

        frame = np.zeros((200, 200, 3), dtype=np.uint8)
        result = detector.analyze_emergency_situation(frame)

        assert result["available"] is True
        assert result["_status"] == "active"
        assert result["_reason"] == ""
        assert result["accidents"] == []
        assert len(result["emergency_vehicles"]) == 2
        assert fake_model.calls[0]["verbose"] is False

        first, second = result["emergency_vehicles"]
        assert first == {
            "type": "AMBULANCE",
            "bbox": [10, 20, 50, 60],
            "center": (30, 40),
            "confidence": 0.9123,
        }
        assert second == {
            "type": "FIRE_TRUCK",
            "bbox": [100, 40, 180, 120],
            "center": (140, 80),
            "confidence": 0.6543,
        }

    def test_unknown_class_id_and_non_dict_names_fallback_to_string_id(self, tmp_path, monkeypatch):
        boxes = [_FakeBox([0, 0, 20, 20], cls_id=9, conf=0.5)]
        fake_model = _FakeEmergencyModel(boxes=boxes, names=["ambulance"])  # list, not dict
        detector = self._detector_with_model(tmp_path, monkeypatch, fake_model)

        result = detector.analyze_emergency_situation(np.zeros((50, 50, 3), dtype=np.uint8))
        assert result["emergency_vehicles"][0]["type"] == "9"

        # Dict missing the class_id also falls back to str(class_id)
        fake_model.names = {0: "ambulance"}
        result2 = detector.analyze_emergency_situation(np.zeros((50, 50, 3), dtype=np.uint8))
        assert result2["emergency_vehicles"][0]["type"] == "9"

    def test_low_confidence_detection_is_rounded_and_returned_without_crash(self, tmp_path, monkeypatch):
        # EmergencyAccidentDetector does not apply an internal confidence threshold;
        # it forwards and rounds the model's detections faithfully.
        boxes = [_FakeBox([10, 10, 30, 30], cls_id=0, conf=0.05126)]
        fake_model = _FakeEmergencyModel(boxes=boxes, names={0: "ambulance"})
        detector = self._detector_with_model(tmp_path, monkeypatch, fake_model)

        result = detector.analyze_emergency_situation(np.zeros((100, 100, 3), dtype=np.uint8))
        assert len(result["emergency_vehicles"]) == 1
        assert result["emergency_vehicles"][0]["confidence"] == 0.0513

    def test_negative_normal_vehicles_in_detections_do_not_trigger_emergency(self, tmp_path, monkeypatch):
        normal_detections = [
            _det([10, 10, 50, 50], name="car", confidence=0.95),
            _det([60, 10, 120, 80], name="truck", confidence=0.92),
            _det([130, 20, 190, 90], name="bus", confidence=0.89),
        ]
        frame = np.zeros((200, 200, 3), dtype=np.uint8)

        # Case 1: Unavailable detector (no emergency weights)
        unavailable = EmergencyAccidentDetector({"models": {"emergency": None}})
        res_unavail = unavailable.analyze_emergency_situation(frame, detections=normal_detections)
        assert res_unavail["emergency_vehicles"] == []

        # Case 2: Active emergency model that detects no emergency vehicles in the frame
        fake_model = _FakeEmergencyModel(boxes=[])
        active = self._detector_with_model(tmp_path, monkeypatch, fake_model)
        res_active = active.analyze_emergency_situation(frame, detections=normal_detections)
        assert res_active["available"] is True
        assert res_active["emergency_vehicles"] == []

    def test_negative_red_blue_flashing_colors_do_not_trigger_heuristics(self, tmp_path, monkeypatch):
        # Verify no color/flashing heuristic produces false positives when no emergency box is predicted.
        flashing_frame = np.zeros((100, 100, 3), dtype=np.uint8)
        flashing_frame[:, :50] = (255, 0, 0)  # bright blue (BGR)
        flashing_frame[:, 50:] = (0, 0, 255)  # bright red (BGR)

        unavail = EmergencyAccidentDetector({})
        assert unavail.analyze_emergency_situation(flashing_frame)["emergency_vehicles"] == []

        active = self._detector_with_model(tmp_path, monkeypatch, _FakeEmergencyModel(boxes=[]))
        assert active.analyze_emergency_situation(flashing_frame)["emergency_vehicles"] == []

    def test_negative_empty_none_frame_skips_inference(self, tmp_path, monkeypatch):
        fake_model = _FakeEmergencyModel(boxes=[_FakeBox([0, 0, 10, 10], 0, 0.99)])
        detector = self._detector_with_model(tmp_path, monkeypatch, fake_model)

        result = detector.analyze_emergency_situation(None)
        assert result["available"] is True
        assert result["emergency_vehicles"] == []
        assert fake_model.calls == []

    def test_negative_boxes_none_and_inference_exception_handled_gracefully(self, tmp_path, monkeypatch):
        fake_model = _FakeEmergencyModel(boxes=None)
        detector = self._detector_with_model(tmp_path, monkeypatch, fake_model)
        frame = np.zeros((100, 100, 3), dtype=np.uint8)

        assert detector.analyze_emergency_situation(frame)["emergency_vehicles"] == []

        def boom(*args, **kwargs):
            raise RuntimeError("inference OOM")

        monkeypatch.setattr(fake_model, "predict", boom)
        res = detector.analyze_emergency_situation(frame)
        assert res["available"] is True
        assert res["_status"] == "active"
        assert res["emergency_vehicles"] == []


class TestMultiLaneEmergencyAssociation:
    def test_multiple_emergencies_associated_across_four_lanes_and_unmapped_boundary(self, tmp_path, monkeypatch):
        # 200x200 frame with four quadrant lanes:
        # north: x in (0, 100), y in (0, 100)
        # east:  x in (100, 200), y in (0, 100)
        # south: x in (100, 200), y in (100, 200)
        # west:  x in (0, 100), y in (100, 200)
        boxes = [
            _FakeBox([20, 20, 60, 60], cls_id=0, conf=0.92),      # center (40, 40) -> north
            _FakeBox([120, 20, 160, 60], cls_id=1, conf=0.88),    # center (140, 40) -> east
            _FakeBox([130, 130, 170, 170], cls_id=2, conf=0.81),  # center (150, 150) -> south
            _FakeBox([20, 130, 60, 170], cls_id=0, conf=0.77),    # center (40, 150) -> west
            _FakeBox([90, 90, 110, 110], cls_id=0, conf=0.90),    # center (100, 100) -> boundary (None)
        ]
        weights = tmp_path / "emergency.pt"
        weights.write_bytes(b"weights")
        fake_model = _FakeEmergencyModel(boxes=boxes, names={0: "ambulance", 1: "fire_truck", 2: "police"})
        monkeypatch.setattr(emergency_mod, "YOLO", lambda path: fake_model)

        emergency_detector = EmergencyAccidentDetector({"models": {"emergency": str(weights)}})
        density_detector = TrafficDensityDetector(
            {
                "models": {"detector": "models/nonexistent.pt", "allow_download": False},
                "lanes": QUADRANT_LANES,
            }
        )

        frame = np.zeros((200, 200, 3), dtype=np.uint8)
        analysis = emergency_detector.analyze_emergency_situation(frame)
        height, width = frame.shape[:2]

        associated = [
            (item["type"], density_detector.lane_for_point(item["center"], width, height))
            for item in analysis["emergency_vehicles"]
        ]
        assert associated == [
            ("AMBULANCE", "north"),
            ("FIRE_TRUCK", "east"),
            ("POLICE", "south"),
            ("AMBULANCE", "west"),
            ("AMBULANCE", None),
        ]

    def test_draw_emergency_analysis_draws_boxes_and_handles_empty(self):
        detector = EmergencyAccidentDetector({})
        base = np.zeros((100, 100, 3), dtype=np.uint8)

        empty_frame = base.copy()
        returned_empty = detector.draw_emergency_analysis(empty_frame, {"emergency_vehicles": []})
        assert returned_empty is empty_frame
        assert np.array_equal(empty_frame, base)

        annotated = base.copy()
        analysis = {
            "emergency_vehicles": [
                {"type": "AMBULANCE", "bbox": [10, 20, 60, 70], "center": (35, 45), "confidence": 0.91}
            ]
        }
        returned = detector.draw_emergency_analysis(annotated, analysis)
        assert returned is annotated
        assert not np.array_equal(annotated, base)
        # Red channel (index 2 in BGR) should be drawn at box border
        assert int(annotated[20, 10, 2]) == 255
