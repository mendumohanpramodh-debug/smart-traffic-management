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


@pytest.mark.parametrize(
    ("value", "height", "expected"),
    [
        (0, 720, 0.0),
        (0.6, 720, 432.0),
        (1, 720, 720.0),
        (450, 720, 450.0),
        (450.5, 720, 450.5),
    ],
)
def test_stopline_y_to_pixels_normalized_and_pixel_values(value, height, expected):
    from core.config import stopline_y_to_pixels

    result = stopline_y_to_pixels(value, height)
    assert isinstance(result, float)
    assert result == pytest.approx(expected)


def test_parse_stopline_config_defaults_and_overrides():
    from core.config import parse_stopline_config

    # Canonical default (0.6) when stopline section is absent or None.
    for raw in ({}, {"stopline": None}, {"stopline": {"y_by_lane": None}}):
        enabled, y, lane, y_by_lane = parse_stopline_config(raw)
        assert enabled is True
        assert y == pytest.approx(0.6)
        assert lane == "south"
        assert y_by_lane == {}

    # Explicit default_y override (used by ViolationDetector for raw configs).
    enabled, y, lane, y_by_lane = parse_stopline_config({}, default_y=0.72)
    assert enabled is True
    assert y == pytest.approx(0.72)
    assert lane == "south"
    assert y_by_lane == {}

    # Configured values take precedence over default_y, including y=0.
    cfg = {
        "stopline": {
            "enabled": False,
            "y": 0,
            "lane": "west",
            "y_by_lane": {"north": "0.45", "east": 500},
        }
    }
    parsed = parse_stopline_config(cfg, default_y=0.72)
    assert parsed.enabled is False
    assert parsed.y == pytest.approx(0.0)
    assert parsed.lane == "west"
    assert parsed.y_by_lane == {"north": pytest.approx(0.45), "east": pytest.approx(500.0)}


def test_active_stoplines_handles_empty_none_and_populated_maps():
    from core.config import active_stoplines

    assert active_stoplines(None, "south", 0.6) == {"south": 0.6}
    assert active_stoplines({}, "south", 0.72) == {"south": 0.72}

    per_lane = {"north": 0.4, "east": 420.0}
    selected = active_stoplines(per_lane, "south", 0.6)
    assert selected == {"north": 0.4, "east": 420.0}
    assert selected is not per_lane


def test_violation_detector_stopline_defaults_and_unlisted_lane_fallback(tmp_path):
    # Raw config without stopline preserves ViolationDetector's 0.72 fallback.
    raw_detector = ViolationDetector({}, snapshot_dir=tmp_path)
    assert raw_detector.stopline_enabled is True
    assert raw_detector.stopline_y == pytest.approx(0.72)
    assert raw_detector.stopline_lane == "south"
    assert raw_detector.stopline_by_lane == {}
    assert raw_detector._line_y(100) == pytest.approx(72.0)

    # Explicit y_by_lane=None does not raise and falls back to stopline.y.
    none_map_detector = ViolationDetector(
        {"stopline": {"enabled": True, "y": 480, "lane": "east", "y_by_lane": None}},
        snapshot_dir=tmp_path,
    )
    assert none_map_detector.stopline_by_lane == {}
    assert none_map_detector._line_y(720, "north") == pytest.approx(480.0)

    # Unlisted lane falls back to stopline.y while listed lane uses y_by_lane.
    per_lane_detector = ViolationDetector(
        {"stopline": {"enabled": True, "y": 0.6, "lane": "south", "y_by_lane": {"north": 0.4}}},
        snapshot_dir=tmp_path,
    )
    assert per_lane_detector._line_y(200, "north") == pytest.approx(80.0)
    assert per_lane_detector._line_y(200, "west") == pytest.approx(120.0)

    # draw_violations renders active stoplines at integer pixel Y coordinates.
    frame = np.zeros((200, 300, 3), dtype=np.uint8)
    per_lane_detector.draw_violations(frame, {})
    assert tuple(frame[80, 150]) == (0, 200, 255)
    assert tuple(frame[120, 150]) == (0, 0, 0)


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


def test_violation_detector_caches_prepared_footpath_polygons_and_rebuilds_on_resize(tmp_path, monkeypatch):
    from shapely.prepared import PreparedGeometry

    import detection.violations as violations_mod

    config = detector_config()
    config["footpath_regions"] = {
        "west_walk": [[0, 0], [0.4, 0], [0.4, 1], [0, 1]],
        "east_walk": [[0.6, 0], [1, 0], [1, 1], [0.6, 1]],
    }
    detector = ViolationDetector(config, snapshot_dir=tmp_path)

    poly_calls = 0
    orig_polygon = detector._polygon

    def counting_polygon(region, width, height):
        nonlocal poly_calls
        poly_calls += 1
        return orig_polygon(region, width, height)

    monkeypatch.setattr(detector, "_polygon", counting_polygon)

    point_calls = 0
    orig_point = violations_mod.Point

    def counting_point(*args, **kwargs):
        nonlocal point_calls
        point_calls += 1
        return orig_point(*args, **kwargs)

    monkeypatch.setattr(violations_mod, "Point", counting_point)

    tracker = SimpleTracker(iou_threshold=0.3, max_age=5)
    tracks = tracker.update([det([10, 10, 30, 30]), det([70, 10, 90, 30])])
    frame_100 = np.zeros((100, 100, 3), dtype=np.uint8)

    first = detector.analyze(frame_100, tracks, {"south": "GREEN"}, now=100.0)
    assert first["counts"]["footpath"] == 2
    # Built once per region for (100, 100), not once per (track x region).
    assert poly_calls == 2
    # Point constructed once per track, not once per (track x region).
    assert point_calls == 2
    assert isinstance(detector._poly_cache[("west_walk", 100, 100)], PreparedGeometry)
    assert isinstance(detector._poly_cache[("east_walk", 100, 100)], PreparedGeometry)

    # Subsequent frame of the same dimensions reuses cached prepared polygons.
    detector.analyze(frame_100, tracks, {"south": "GREEN"}, now=101.0)
    assert poly_calls == 2
    assert point_calls == 4

    # Frame resize rebuilds scaled prepared polygons once per region for the new dimensions.
    frame_200 = np.zeros((150, 200, 3), dtype=np.uint8)
    detector.analyze(frame_200, tracks, {"south": "GREEN"}, now=102.0)
    assert poly_calls == 4
    assert isinstance(detector._poly_cache[("west_walk", 200, 150)], PreparedGeometry)
    assert isinstance(detector._poly_cache[("east_walk", 200, 150)], PreparedGeometry)

    # Calling _polygon directly still returns a raw Polygon.
    from shapely.geometry import Polygon

    raw = orig_polygon(config["footpath_regions"]["west_walk"], 100, 100)
    assert isinstance(raw, Polygon)


def test_violation_detector_skips_invalid_footpath_regions_and_caches_none(tmp_path, monkeypatch):
    import detection.violations as violations_mod

    config = detector_config()
    config["footpath_regions"] = {
        "empty": [],
        "degenerate": [[0, 0], [1, 1]],
    }
    detector = ViolationDetector(config, snapshot_dir=tmp_path)

    poly_calls = 0
    orig_polygon = detector._polygon

    def counting_polygon(region, width, height):
        nonlocal poly_calls
        poly_calls += 1
        return orig_polygon(region, width, height)

    monkeypatch.setattr(detector, "_polygon", counting_polygon)

    point_calls = 0
    orig_point = violations_mod.Point

    def counting_point(*args, **kwargs):
        nonlocal point_calls
        point_calls += 1
        return orig_point(*args, **kwargs)

    monkeypatch.setattr(violations_mod, "Point", counting_point)

    frame = np.zeros((100, 100, 3), dtype=np.uint8)
    tracks = _crossing_tracker()

    res1 = detector.analyze(frame, tracks, {"south": "GREEN"}, now=100.0)
    res2 = detector.analyze(frame, tracks, {"south": "GREEN"}, now=101.0)
    assert res1["counts"]["footpath"] == 0
    assert res2["counts"]["footpath"] == 0
    # Each invalid region is evaluated once and cached as None.
    assert poly_calls == 2
    assert detector._poly_cache[("empty", 100, 100)] is None
    assert detector._poly_cache[("degenerate", 100, 100)] is None
    # No valid footpath polygons exist, so Point is never constructed.
    assert point_calls == 0


def test_traffic_density_caches_prepared_lane_polygons(monkeypatch):
    from shapely.prepared import PreparedGeometry

    import detection.traffic_density as density_mod

    density = TrafficDensityDetector(detector_config())

    polygon_calls = 0
    orig_polygon = density_mod.Polygon

    def counting_polygon(*args, **kwargs):
        nonlocal polygon_calls
        polygon_calls += 1
        return orig_polygon(*args, **kwargs)

    monkeypatch.setattr(density_mod, "Polygon", counting_polygon)

    frame_100 = np.zeros((100, 100, 3), dtype=np.uint8)
    detections = [det([10, 10, 30, 40]), det([70, 70, 90, 90])]

    density.process_frame(frame_100, detections)
    assert polygon_calls == len(QUADRANTS)
    for lane in QUADRANTS:
        assert isinstance(density._poly_cache[(lane, 100, 100)], PreparedGeometry)

    # Repeated process_frame and lane_for_point calls reuse the cached prepared polygons.
    density.process_frame(frame_100, detections)
    assert density.lane_for_point((20, 40), 100, 100) == "north"
    assert density.lane_for_point((80, 90), 100, 100) == "south"
    assert density.lane_for_point((50, 50), 100, 100) is None
    assert polygon_calls == len(QUADRANTS)

    # Resized frame builds prepared polygons once for the new dimensions.
    frame_200 = np.zeros((200, 200, 3), dtype=np.uint8)
    density.process_frame(frame_200, detections)
    assert polygon_calls == len(QUADRANTS) * 2
    for lane in QUADRANTS:
        assert isinstance(density._poly_cache[(lane, 200, 200)], PreparedGeometry)


def test_draw_detections_matches_reference_for_non_overlapping_lanes():
    import cv2
    from detection.traffic_density import DENSITY_COLORS

    config = detector_config()
    config["lanes"] = {
        "north": {"name": "north", "region": [[0.05, 0.05], [0.40, 0.05], [0.40, 0.40], [0.05, 0.40]]},
        "east": {"name": "east", "region": [[0.60, 0.05], [0.95, 0.05], [0.95, 0.40], [0.60, 0.40]]},
        "south": {"name": "south", "region": [[0.60, 0.60], [0.95, 0.60], [0.95, 0.95], [0.60, 0.95]]},
        "west": {"name": "west", "region": [[0.05, 0.60], [0.40, 0.60], [0.40, 0.95], [0.05, 0.95]]},
    }
    density = TrafficDensityDetector(config)
    analysis = {
        "density_levels": {
            "north": {"level": "CLEAR"},
            "east": {"level": "LIGHT"},
            "south": {"level": "MODERATE"},
            "west": {"level": "CONGESTED"},
        },
        "lane_counts": {"north": 1, "east": 5, "south": 12, "west": 30},
    }
    detections = [det([40, 40, 90, 90], name="car", confidence=0.88)]

    rng = np.random.default_rng(42)
    base = rng.integers(0, 256, size=(400, 600, 3), dtype=np.uint8)
    actual = base.copy()
    returned = density.draw_detections(actual, analysis, detections)
    assert returned is actual

    # Build expected output using the original per-lane copy/blend loop.
    expected = base.copy()
    height, width = expected.shape[:2]
    for lane in density.lanes:
        region = density._pixel_region(lane, width, height)
        pts = np.array(region, dtype=np.int32)
        level = analysis["density_levels"][lane]["level"]
        count = analysis["lane_counts"][lane]
        color = DENSITY_COLORS[level]
        overlay = expected.copy()
        cv2.fillPoly(overlay, [pts], color)
        cv2.addWeighted(overlay, 0.12, expected, 0.88, 0, expected)
        cv2.polylines(expected, [pts], True, color, 2)
        label = f"{lane.upper()} {count} {level}"
        x, y = int(region[0][0]), max(18, int(region[0][1]) - 8)
        cv2.putText(expected, label, (x, y), cv2.FONT_HERSHEY_SIMPLEX, 0.55, (0, 0, 0), 3, cv2.LINE_AA)
        cv2.putText(expected, label, (x, y), cv2.FONT_HERSHEY_SIMPLEX, 0.55, color, 1, cv2.LINE_AA)
    for d in detections:
        x1, y1, x2, y2 = d["bbox"]
        cv2.rectangle(expected, (x1, y1), (x2, y2), (0, 220, 0), 2)
        tag = f'{d["name"]} {d["confidence"]:.2f}'
        cv2.putText(expected, tag, (x1, max(14, y1 - 5)), cv2.FONT_HERSHEY_SIMPLEX, 0.45, (0, 0, 0), 2, cv2.LINE_AA)
        cv2.putText(expected, tag, (x1, max(14, y1 - 5)), cv2.FONT_HERSHEY_SIMPLEX, 0.45, (0, 255, 0), 1, cv2.LINE_AA)

    assert np.array_equal(actual, expected)


def test_draw_detections_blends_once_for_four_lanes(monkeypatch):
    import cv2

    density = TrafficDensityDetector(detector_config())
    frame = np.full((240, 320, 3), 80, dtype=np.uint8)
    analysis = {
        "density_levels": {lane: {"level": "LIGHT"} for lane in QUADRANTS},
        "lane_counts": {lane: 5 for lane in QUADRANTS},
    }

    calls = 0
    real_add_weighted = cv2.addWeighted

    def counting_add_weighted(*args, **kwargs):
        nonlocal calls
        calls += 1
        return real_add_weighted(*args, **kwargs)

    monkeypatch.setattr(cv2, "addWeighted", counting_add_weighted)
    density.draw_detections(frame, analysis)
    assert calls == 1


@pytest.mark.parametrize(
    "lanes",
    [
        {},
        {"empty": {"name": "empty", "region": []}, "line": {"name": "line", "region": [[0, 0], [1, 1]]}},
    ],
)
def test_draw_detections_skips_blending_when_no_valid_lanes(monkeypatch, lanes):
    import cv2

    config = detector_config()
    config["lanes"] = lanes
    density = TrafficDensityDetector(config)
    original = np.full((120, 160, 3), 50, dtype=np.uint8)
    frame = original.copy()

    calls = 0

    def fail_add_weighted(*args, **kwargs):
        nonlocal calls
        calls += 1
        raise AssertionError("cv2.addWeighted should not be called when no valid lanes exist")

    monkeypatch.setattr(cv2, "addWeighted", fail_add_weighted)
    density.draw_detections(frame, {})
    assert calls == 0
    assert np.array_equal(frame, original)


def test_draw_detections_reuses_cached_lane_pts_and_handles_resize():
    density = TrafficDensityDetector(detector_config())
    frame_small = np.zeros((240, 320, 3), dtype=np.uint8)
    density.draw_detections(frame_small, {})

    cached_first = {lane: density._pts_cache[(lane, 320, 240)] for lane in QUADRANTS}
    assert all(pts is not None and pts.dtype == np.int32 for pts in cached_first.values())

    # Second call at the same dimensions must reuse the exact cached arrays.
    density.draw_detections(frame_small, {})
    for lane, first_pts in cached_first.items():
        assert density._lane_pts(lane, 320, 240) is first_pts

    # Calling with new dimensions recomputes and caches scaled coordinates separately.
    frame_hd = np.zeros((720, 1280, 3), dtype=np.uint8)
    density.draw_detections(frame_hd, {})
    for lane, first_pts in cached_first.items():
        hd_pts = density._lane_pts(lane, 1280, 720)
        assert hd_pts is not None
        assert hd_pts is not first_pts
        assert not np.array_equal(hd_pts, first_pts)


def test_unique_vehicles_counter_tracks_new_rematched_and_reset_without_retaining_ids(config_dict, monkeypatch):
    from detection.tracker import Track
    from main import SmartTrafficManagementSystem

    system = SmartTrafficManagementSystem(config=config_dict, setup_logs=False, persist=False)
    assert not hasattr(system, "_unique_tracks")

    frame = np.zeros((100, 100, 3), dtype=np.uint8)
    scripted_detections = [
        [det([10, 10, 40, 40]), det([60, 10, 90, 40])],  # 2 new tracks (ids 1, 2)
        [det([12, 12, 42, 42]), det([60, 60, 90, 90])],  # 1 re-matched (id 1) + 1 new (id 3)
        [det([14, 14, 44, 44]), det([62, 62, 92, 92])],  # 2 re-matched (ids 1, 3)
        [],  # empty frame
    ]
    idx = 0

    def fake_detect(_frame):
        nonlocal idx
        batch = scripted_detections[idx]
        idx += 1
        return batch

    monkeypatch.setattr(system.density_detector, "detect", fake_detect)

    r1 = system.process_frame(frame, now=100.0, persist=False)
    assert r1["stats"]["unique_vehicles"] == 2
    r2 = system.process_frame(frame, now=101.0, persist=False)
    assert r2["stats"]["unique_vehicles"] == 3
    r3 = system.process_frame(frame, now=102.0, persist=False)
    assert r3["stats"]["unique_vehicles"] == 3
    r4 = system.process_frame(frame, now=103.0, persist=False)
    assert r4["stats"]["unique_vehicles"] == 3

    # After tracker.reset(), SimpleTracker continues issuing monotonic IDs; count stays accurate.
    system.tracker.reset()
    scripted_detections.append([det([10, 10, 40, 40]), det([60, 10, 90, 40])])
    r5 = system.process_frame(frame, now=104.0, persist=False)
    assert r5["stats"]["unique_vehicles"] == 5

    # Multiple new tracks returned out of ID order in one frame must all be counted.
    unordered_tracks = [
        Track(track_id=12, bbox=[10, 10, 30, 30], name="car", confidence=0.9, centroid=(20.0, 20.0), first_seen=1, last_seen=1),
        Track(track_id=10, bbox=[40, 10, 60, 30], name="car", confidence=0.9, centroid=(50.0, 20.0), first_seen=1, last_seen=1),
        Track(track_id=4, bbox=[70, 10, 90, 30], name="car", confidence=0.9, centroid=(80.0, 20.0), first_seen=1, last_seen=1),
    ]
    scripted_detections.append([])
    monkeypatch.setattr(system.tracker, "update", lambda _dets: unordered_tracks)
    r6 = system.process_frame(frame, now=105.0, persist=False)
    assert r6["stats"]["unique_vehicles"] == 7
    assert system._highest_track_id == 12


def test_violation_detector_prunes_expired_cooldowns_and_handles_non_monotonic_now(tmp_path):
    config = detector_config()
    config["violations"]["cooldown_seconds"] = 8
    detector = ViolationDetector(config, snapshot_dir=tmp_path)
    frame = np.zeros((100, 100, 3), dtype=np.uint8)

    assert detector._cooldown_ok("red:1", 100.0) is True
    assert detector._cooldown_ok("red:1", 107.9) is False
    assert detector._cooldown_ok("red:2", 105.0) is True

    # Synthetic non-monotonic timestamp must not evict unexpired keys.
    assert detector._cooldown_ok("red:3", 102.0) is True
    assert "red:1" in detector._last_seen
    assert "red:2" in detector._last_seen
    assert "red:3" in detector._last_seen

    # Once red:1 reaches cooldown (108.0 - 100.0 >= 8.0), it is pruned while red:2 stays.
    assert detector._cooldown_ok("red:4", 108.0) is True
    assert "red:1" not in detector._last_seen
    assert "red:2" in detector._last_seen
    assert "red:4" in detector._last_seen

    # Quiet period: analyze() with no tracks prunes all expired cooldown keys.
    detector.analyze(frame, [], {"south": "GREEN"}, now=120.0)
    assert detector._last_seen == {}

    # Re-triggering the same key after expiry succeeds and keeps insertion order monotonic.
    assert detector._cooldown_ok("red:1", 120.0) is True
    assert detector._cooldown_ok("red:2", 124.0) is True
    assert detector._cooldown_ok("red:1", 128.0) is True
    assert list(detector._last_seen.keys()) == ["red:2", "red:1"]


class _FakeTensor:
    def __init__(self, data):
        self._arr = np.asarray(data)
        self.detach_calls = 0
        self.cpu_calls = 0
        self.numpy_calls = 0

    def detach(self):
        self.detach_calls += 1
        return self

    def cpu(self):
        self.cpu_calls += 1
        return self

    def numpy(self):
        self.numpy_calls += 1
        return self._arr


class _BatchedBoxes:
    """Mock Ultralytics Boxes supporting batch tensor access while forbidding per-box iteration."""

    def __init__(self, xyxy, cls, conf):
        self.xyxy = _FakeTensor(xyxy)
        self.cls = _FakeTensor(cls)
        self.conf = _FakeTensor(conf)
        self._len = len(xyxy)

    def __len__(self):
        return self._len

    def __iter__(self):
        raise AssertionError("Per-box iteration should not be used when batched tensors are present")


class _PlainBox:
    """Legacy per-box mock without batched container attributes."""

    def __init__(self, xyxy, cls_id, conf):
        self.xyxy = [np.asarray(xyxy, dtype=float)]
        self.cls = [np.asarray(cls_id, dtype=float)]
        self.conf = [np.asarray(conf, dtype=float)]


class _FakeResult:
    def __init__(self, boxes):
        self.boxes = boxes


class _FakeModel:
    def __init__(self, names, results_factory):
        self.names = names
        self._results_factory = results_factory
        self.calls: list[dict] = []

    def predict(self, **kwargs):
        self.calls.append(kwargs)
        return self._results_factory(kwargs)


@pytest.mark.parametrize(
    "names",
    [
        {0: "person", 2: "car", 3: "motorcycle", 7: "truck"},
        ["person", "bicycle", "car", "motorcycle", "airplane", "bus", "train", "truck"],
        ("person", "bicycle", "car", "motorcycle", "airplane", "bus", "train", "truck"),
    ],
)
def test_base_detector_caches_device_filters_classes_and_batches_boxes(monkeypatch, names):
    from detection.base_detector import BaseDetector

    resolve_calls = 0

    def fake_resolve(self):
        nonlocal resolve_calls
        resolve_calls += 1
        return "cpu"

    monkeypatch.setattr(BaseDetector, "_resolve_device", fake_resolve)

    cfg = detector_config()
    cfg["models"]["device"] = "auto"
    cfg["models"]["vehicle_classes"] = ["truck", "car", "motorcycle"]
    detector = BaseDetector(cfg)

    assert resolve_calls == 1
    assert detector.model_info()["device"] == "auto"

    boxes_obj = _BatchedBoxes(
        xyxy=[
            [-5.2, -2.0, 40.9, 50.1],  # car -> clamped to [0, 0, 40, 50]
            [10.0, 10.0, 120.0, 130.0],  # truck -> clamped to [10, 10, 99, 99]
            [15.0, 15.0, 45.0, 45.0],  # person -> filtered out by fallback vehicle_classes check
            [50.0, 50.0, 50.0, 80.0],  # degenerate zero-width box -> skipped
            [99.0, 20.0, 110.0, 40.0],  # clamped to x1=99, x2=99 -> skipped
        ],
        cls=[2.0, 7.0, 0.0, 3.0, 2.0],
        conf=[0.87654, 0.65432, 0.99, 0.91, 0.85],
    )
    fake_model = _FakeModel(names=names, results_factory=lambda _kw: [_FakeResult(boxes_obj)])
    detector.model = fake_model

    detector.warmup()
    frame = np.zeros((100, 100, 3), dtype=np.uint8)
    first = detector.detect(frame)
    second = detector.detect(frame)

    # Device is resolved once in __init__, never again in warmup() or detect().
    assert resolve_calls == 1
    assert fake_model.calls[0]["device"] == "cpu"
    assert "classes" not in fake_model.calls[0]  # warmup call

    # Both detect calls pass sorted allowed class IDs and cached device.
    for call in fake_model.calls[1:]:
        assert call["device"] == "cpu"
        assert call["classes"] == [2, 3, 7]

    # Batched tensors converted once per detect() call (2 detect calls -> 2 conversions).
    assert boxes_obj.xyxy.detach_calls == 2
    assert boxes_obj.cls.cpu_calls == 2
    assert boxes_obj.conf.numpy_calls == 2

    expected = [
        {"bbox": [0, 0, 40, 50], "class_id": 2, "name": "car", "confidence": 0.8765},
        {"bbox": [10, 10, 99, 99], "class_id": 7, "name": "truck", "confidence": 0.6543},
    ]
    assert first == expected
    assert second == expected


def test_base_detector_class_filter_edge_cases_and_fallback_boxes():
    from detection.base_detector import BaseDetector

    frame = np.zeros((100, 100, 3), dtype=np.uint8)

    # 1. Empty vehicle_classes omits `classes` and keeps all detections.
    cfg_empty = detector_config()
    cfg_empty["models"]["vehicle_classes"] = []
    det_empty = BaseDetector(cfg_empty)
    model_empty = _FakeModel(
        names={0: "person", 2: "car"},
        results_factory=lambda _kw: [
            _FakeResult([_PlainBox([5, 5, 25, 25], 0, 0.8), _PlainBox([30, 30, 60, 60], 2, 0.9)])
        ],
    )
    det_empty.model = model_empty
    out_empty = det_empty.detect(frame)
    assert "classes" not in model_empty.calls[0]
    assert out_empty == [
        {"bbox": [5, 5, 25, 25], "class_id": 0, "name": "person", "confidence": 0.8},
        {"bbox": [30, 30, 60, 60], "class_id": 2, "name": "car", "confidence": 0.9},
    ]

    # 2. Empty model.names omits `classes`.
    cfg_nonempty = detector_config()
    cfg_nonempty["models"]["vehicle_classes"] = ["car"]
    det_nonempty = BaseDetector(cfg_nonempty)
    model_no_names = _FakeModel(
        names={},
        results_factory=lambda _kw: [_FakeResult(_BatchedBoxes([[10, 10, 30, 30]], [2], [0.7]))],
    )
    det_nonempty.model = model_no_names
    assert det_nonempty.detect(frame) == []  # name "2" not in {"car"}
    assert "classes" not in model_no_names.calls[0]

    # 3. Non-matching vehicle_classes with non-empty model.names returns [] without invoking predict.
    model_unmatched = _FakeModel(
        names={0: "person", 1: "dog"},
        results_factory=lambda _kw: (_ for _ in ()).throw(AssertionError("predict should not be called")),
    )
    det_nonempty.model = model_unmatched
    assert det_nonempty.detect(frame) == []
    assert model_unmatched.calls == []

    # 4. Replacing self.model again lazily recomputes _allowed_class_ids.
    model_matched = _FakeModel(
        names=["person", "car"],
        results_factory=lambda _kw: [_FakeResult([_PlainBox([10, 10, 40, 40], 1, 0.75)])],
    )
    det_nonempty.model = model_matched
    assert det_nonempty.detect(frame) == [
        {"bbox": [10, 10, 40, 40], "class_id": 1, "name": "car", "confidence": 0.75}
    ]
    assert model_matched.calls[0]["classes"] == [1]


@pytest.mark.parametrize(
    "names",
    [
        {0: "ambulance", 1: "fire_truck"},
        ["ambulance", "fire_truck"],
    ],
)
def test_emergency_detector_batches_boxes_and_preserves_schema(names):
    from detection.emergency import EmergencyAccidentDetector

    detector = EmergencyAccidentDetector({"models": {"emergency": None}})
    frame = np.zeros((100, 100, 3), dtype=np.uint8)

    # Batched tensor boxes
    boxes = _BatchedBoxes(
        xyxy=[[10.8, 20.2, 50.9, 80.7], [60.0, 10.0, 90.0, 40.0]],
        cls=[0.0, 1.0],
        conf=[0.91234, 0.77777],
    )
    detector.model = _FakeModel(names=names, results_factory=lambda _kw: [_FakeResult(boxes)])
    analysis = detector.analyze_emergency_situation(frame)
    assert analysis["available"] is True
    assert analysis["_status"] == "active"
    assert analysis["accidents"] == []
    assert analysis["emergency_vehicles"] == [
        {"type": "AMBULANCE", "bbox": [10, 20, 50, 80], "center": (30, 50), "confidence": 0.9123},
        {"type": "FIRE_TRUCK", "bbox": [60, 10, 90, 40], "center": (75, 25), "confidence": 0.7778},
    ]
    assert boxes.xyxy.detach_calls == 1

    # Fallback plain per-box list
    detector.model = _FakeModel(
        names=names,
        results_factory=lambda _kw: [_FakeResult([_PlainBox([4, 8, 24, 28], 0, 0.85)])],
    )
    fallback = detector.analyze_emergency_situation(frame)
    assert fallback["emergency_vehicles"] == [
        {"type": "AMBULANCE", "bbox": [4, 8, 24, 28], "center": (14, 18), "confidence": 0.85}
    ]

    # Empty results / empty boxes guards
    detector.model = _FakeModel(names=names, results_factory=lambda _kw: [])
    assert detector.analyze_emergency_situation(frame)["emergency_vehicles"] == []

    detector.model = _FakeModel(names=names, results_factory=lambda _kw: [_FakeResult(None)])
    assert detector.analyze_emergency_situation(frame)["emergency_vehicles"] == []

    detector.model = _FakeModel(names=names, results_factory=lambda _kw: [_FakeResult([])])
    assert detector.analyze_emergency_situation(frame)["emergency_vehicles"] == []


