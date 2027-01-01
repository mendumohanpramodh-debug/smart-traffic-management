"""Weight-free CV geometry and detection invariant property tests.

Exercises mathematical and multi-resolution invariants across:
- ``detection.tracker.iou`` and ``detection.tracker._iou_matrix``
- ``detection.traffic_density.TrafficDensityDetector`` and ``categorize``
- ``detection.violations.ViolationDetector``
"""

from __future__ import annotations

import math
import random
import warnings
from collections import deque

import numpy as np
import pytest
from shapely.geometry import Point, Polygon
from shapely.prepared import PreparedGeometry

from detection.tracker import Track, _iou_matrix, iou
from detection.traffic_density import LEVELS, TrafficDensityDetector, categorize
from detection.violations import ViolationDetector

RESOLUTIONS: list[tuple[int, int]] = [
    (320, 240),
    (640, 360),
    (1280, 720),
    (1920, 1080),
]

NORMALIZED_LANES: dict[str, dict] = {
    "north": {
        "name": "North approach",
        "region": [[0.05, 0.05], [0.45, 0.05], [0.45, 0.45], [0.05, 0.45]],
    },
    "east": {
        "name": "East approach",
        "region": [[0.55, 0.05], [0.95, 0.05], [0.95, 0.45], [0.55, 0.45]],
    },
    "south": {
        "name": "South approach",
        "region": [[0.55, 0.55], [0.95, 0.55], [0.95, 0.95], [0.55, 0.95]],
    },
    "west": {
        "name": "West approach",
        "region": [[0.05, 0.55], [0.45, 0.55], [0.45, 0.95], [0.05, 0.95]],
    },
}

NORMALIZED_FOOTPATHS: dict[str, list[list[float]]] = {
    "west_sidewalk": [[0.0, 0.1], [0.15, 0.1], [0.15, 0.9], [0.0, 0.9]],
    "east_sidewalk": [[0.85, 0.1], [1.0, 0.1], [1.0, 0.9], [0.85, 0.9]],
}


def _make_config(
    *,
    lanes: dict | None = None,
    stopline: dict | None = None,
    footpath_regions: dict | None = None,
) -> dict:
    return {
        "models": {
            "detector": "models/nonexistent-weight-free-test.pt",
            "fallback": "",
            "confidence": 0.35,
            "device": "cpu",
            "vehicle_classes": ["car", "motorcycle", "bus", "truck"],
            "allow_download": False,
        },
        "lanes": NORMALIZED_LANES if lanes is None else lanes,
        "stopline": (
            {"enabled": True, "y": 0.6, "lane": "south", "y_by_lane": {}}
            if stopline is None
            else stopline
        ),
        "violations": {
            "red_light": True,
            "footpath": True,
            "cooldown_seconds": 8,
            "min_confidence": 0.4,
        },
        "footpath_regions": (
            NORMALIZED_FOOTPATHS if footpath_regions is None else footpath_regions
        ),
    }


def _det(bbox: list[int], name: str = "car", confidence: float = 0.9) -> dict:
    return {"bbox": bbox, "class_id": 2, "name": name, "confidence": confidence}


def _make_track(
    track_id: int,
    prev_centroid: tuple[float, float] | None,
    curr_centroid: tuple[float, float],
    *,
    half_w: int = 12,
    half_h: int = 12,
    name: str = "car",
    confidence: float = 0.9,
) -> Track:
    cx, cy = curr_centroid
    bbox = [
        int(round(cx - half_w)),
        int(round(cy - half_h)),
        int(round(cx + half_w)),
        int(round(cy + half_h)),
    ]
    history: deque = deque(maxlen=30)
    if prev_centroid is not None:
        history.append((1, prev_centroid))
    history.append((2, curr_centroid))
    return Track(
        track_id=track_id,
        bbox=bbox,
        name=name,
        confidence=confidence,
        centroid=curr_centroid,
        first_seen=1,
        last_seen=2,
        hits=len(history),
        history=history,
    )


def _generate_seeded_box_pairs(
    count: int = 64,
    seed: int = 20260401,
) -> list[tuple[list[int], list[int]]]:
    """Generate deterministic positive-area box pairs spanning overlap regimes."""
    rng = random.Random(seed)
    pairs: list[tuple[list[int], list[int]]] = []
    for idx in range(count):
        ax1 = rng.randint(-200, 800)
        ay1 = rng.randint(-200, 800)
        aw = rng.randint(5, 250)
        ah = rng.randint(5, 250)
        a = [ax1, ay1, ax1 + aw, ay1 + ah]

        regime = idx % 4
        if regime == 0:
            # Overlapping box shifted by a fraction of a's dimensions
            dx = rng.randint(-aw + 1, aw - 1)
            dy = rng.randint(-ah + 1, ah - 1)
            bw = rng.randint(5, 250)
            bh = rng.randint(5, 250)
            b = [ax1 + dx, ay1 + dy, ax1 + dx + bw, ay1 + dy + bh]
        elif regime == 1:
            # Box b strictly inside or containing box a
            pad_x = rng.randint(1, 50)
            pad_y = rng.randint(1, 50)
            b = [ax1 - pad_x, ay1 - pad_y, ax1 + aw + pad_x, ay1 + ah + pad_y]
        elif regime == 2:
            # Disjoint box separated horizontally or vertically
            gap = rng.randint(0, 150)
            bw = rng.randint(5, 200)
            bh = rng.randint(5, 200)
            if idx % 8 == 2:
                b = [ax1 + aw + gap, ay1, ax1 + aw + gap + bw, ay1 + bh]
            else:
                b = [ax1, ay1 + ah + gap, ax1 + bw, ay1 + ah + gap + bh]
        else:
            # Arbitrary independent box
            bx1 = rng.randint(-200, 800)
            by1 = rng.randint(-200, 800)
            bw = rng.randint(5, 250)
            bh = rng.randint(5, 250)
            b = [bx1, by1, bx1 + bw, by1 + bh]
        pairs.append((a, b))
    return pairs


SEEDED_PAIRS = _generate_seeded_box_pairs(count=64, seed=20260401)


# =============================================================================
# 1. detection.tracker.iou & _iou_matrix mathematical properties
# =============================================================================


class TestTrackerIoUProperties:
    """Mathematical invariants for scalar ``iou`` and vectorized ``_iou_matrix``."""

    def test_seeded_pair_count_exceeds_minimum(self):
        assert len(SEEDED_PAIRS) >= 50

    def test_symmetry_scalar_and_matrix(self):
        boxes_a = [a for a, _ in SEEDED_PAIRS]
        boxes_b = [b for _, b in SEEDED_PAIRS]

        for a, b in SEEDED_PAIRS:
            assert iou(a, b) == pytest.approx(iou(b, a), abs=1e-12)

        mat_ab = _iou_matrix(boxes_a, boxes_b)
        mat_ba = _iou_matrix(boxes_b, boxes_a)
        assert mat_ab.shape == (len(boxes_a), len(boxes_b))
        assert np.allclose(mat_ab, mat_ba.T, atol=1e-12)

    def test_range_bounds_and_finiteness(self):
        boxes_a = [a for a, _ in SEEDED_PAIRS]
        boxes_b = [b for _, b in SEEDED_PAIRS]

        for a, b in SEEDED_PAIRS:
            val = iou(a, b)
            assert math.isfinite(val)
            assert 0.0 <= val <= 1.0

        mat = _iou_matrix(boxes_a, boxes_b)
        assert np.all(np.isfinite(mat))
        assert np.all(mat >= 0.0)
        assert np.all(mat <= 1.0)

    def test_identity_for_positive_area_and_zero_for_degenerate(self):
        boxes_a = [a for a, _ in SEEDED_PAIRS]
        for a in boxes_a:
            assert iou(a, a) == pytest.approx(1.0, abs=1e-12)

        mat_aa = _iou_matrix(boxes_a, boxes_a)
        assert np.allclose(np.diag(mat_aa), 1.0, atol=1e-12)

        degenerate = [
            [10, 10, 10, 50],  # zero width
            [10, 10, 50, 10],  # zero height
            [10, 10, 10, 10],  # zero area point
            [50, 50, 10, 10],  # inverted coordinates
            [-5, -5, -10, -10],  # negative inverted
        ]
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            for box in degenerate:
                assert iou(box, box) == 0.0
                assert iou(box, [0, 0, 100, 100]) == 0.0
            deg_mat = _iou_matrix(degenerate, degenerate + boxes_a[:5])
        assert not caught
        assert np.all(deg_mat == 0.0)

    @pytest.mark.parametrize(
        "dx, dy",
        [
            (0, 0),
            (37, -19),
            (-500, 1250),
            (10_000, 10_000),
        ],
    )
    def test_translation_invariance(self, dx: int, dy: int):
        boxes_a = [a for a, _ in SEEDED_PAIRS]
        boxes_b = [b for _, b in SEEDED_PAIRS]
        shifted_a = [[x1 + dx, y1 + dy, x2 + dx, y2 + dy] for x1, y1, x2, y2 in boxes_a]
        shifted_b = [[x1 + dx, y1 + dy, x2 + dx, y2 + dy] for x1, y1, x2, y2 in boxes_b]

        for (a, b), sa, sb in zip(SEEDED_PAIRS, shifted_a, shifted_b):
            assert iou(sa, sb) == pytest.approx(iou(a, b), abs=1e-12)

        orig_mat = _iou_matrix(boxes_a, boxes_b)
        shifted_mat = _iou_matrix(shifted_a, shifted_b)
        assert np.allclose(shifted_mat, orig_mat, atol=1e-12)

    @pytest.mark.parametrize("scale", [0.25, 0.5, 1.5, 2, 5, 10])
    def test_uniform_scale_invariance(self, scale: float):
        boxes_a = [a for a, _ in SEEDED_PAIRS]
        boxes_b = [b for _, b in SEEDED_PAIRS]
        scaled_a = [[v * scale for v in box] for box in boxes_a]
        scaled_b = [[v * scale for v in box] for box in boxes_b]

        for (a, b), sa, sb in zip(SEEDED_PAIRS, scaled_a, scaled_b):
            assert iou(sa, sb) == pytest.approx(iou(a, b), abs=1e-12)

        orig_mat = _iou_matrix(boxes_a, boxes_b)
        scaled_mat = _iou_matrix(scaled_a, scaled_b)
        assert np.allclose(scaled_mat, orig_mat, atol=1e-12)

    def test_disjoint_and_edge_touching_zero_overlap(self):
        rng = random.Random(9001)
        disjoint_a: list[list[int]] = []
        disjoint_b: list[list[int]] = []
        for idx in range(56):
            ax1 = rng.randint(0, 500)
            ay1 = rng.randint(0, 500)
            aw = rng.randint(10, 120)
            ah = rng.randint(10, 120)
            bw = rng.randint(10, 120)
            bh = rng.randint(10, 120)
            # Include exact edge-touching (gap == 0) and strictly separated (gap > 0)
            gap = 0 if idx % 4 == 0 else rng.randint(1, 200)
            a = [ax1, ay1, ax1 + aw, ay1 + ah]
            mode = idx % 4
            if mode == 0:  # right of a
                b = [ax1 + aw + gap, ay1, ax1 + aw + gap + bw, ay1 + bh]
            elif mode == 1:  # left of a
                b = [ax1 - gap - bw, ay1, ax1 - gap, ay1 + bh]
            elif mode == 2:  # below a
                b = [ax1, ay1 + ah + gap, ax1 + bw, ay1 + ah + gap + bh]
            else:  # above a
                b = [ax1, ay1 - gap - bh, ax1 + bw, ay1 - gap]

            assert iou(a, b) == 0.0
            assert iou(b, a) == 0.0
            disjoint_a.append(a)
            disjoint_b.append(b)

        mat = _iou_matrix(disjoint_a, disjoint_b)
        assert np.all(np.diag(mat) == 0.0)

    def test_vectorized_matrix_matches_scalar_iou_and_empty_shapes(self):
        boxes_a = [a for a, _ in SEEDED_PAIRS]
        boxes_b = [b for _, b in SEEDED_PAIRS]

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            mat = _iou_matrix(boxes_a, boxes_b)
        assert not caught
        assert mat.dtype == np.float64
        assert mat.shape == (len(boxes_a), len(boxes_b))

        for i, a in enumerate(boxes_a):
            for j, b in enumerate(boxes_b):
                assert mat[i, j] == pytest.approx(iou(a, b), abs=1e-12)

        assert _iou_matrix([], boxes_b).shape == (0, len(boxes_b))
        assert _iou_matrix(boxes_a, []).shape == (len(boxes_a), 0)
        assert _iou_matrix([], []).shape == (0, 0)

    def test_containment_iou_equals_area_ratio(self):
        rng = random.Random(4242)
        for _ in range(50):
            ox1 = rng.randint(0, 500)
            oy1 = rng.randint(0, 500)
            ow = rng.randint(40, 300)
            oh = rng.randint(40, 300)
            outer = [ox1, oy1, ox1 + ow, oy1 + oh]

            ix1 = ox1 + rng.randint(0, ow // 3)
            iy1 = oy1 + rng.randint(0, oh // 3)
            iw = rng.randint(1, ow - (ix1 - ox1))
            ih = rng.randint(1, oh - (iy1 - oy1))
            inner = [ix1, iy1, ix1 + iw, iy1 + ih]

            expected_ratio = (iw * ih) / float(ow * oh)
            assert iou(inner, outer) == pytest.approx(expected_ratio, abs=1e-12)
            assert iou(outer, inner) == pytest.approx(expected_ratio, abs=1e-12)


# =============================================================================
# 2. detection.traffic_density.TrafficDensityDetector geometry & density invariants
# =============================================================================


class TestTrafficDensityGeometryProperties:
    """Multi-resolution geometry, density monotonicity, and boundary box invariants."""

    @pytest.mark.parametrize("width, height", RESOLUTIONS)
    def test_normalized_lane_polygon_scaling_consistency(self, width: int, height: int):
        detector = TrafficDensityDetector(_make_config())

        for lane, info in NORMALIZED_LANES.items():
            norm_region = info["region"]
            pixel_region = detector._pixel_region(lane, width, height)
            assert len(pixel_region) == len(norm_region)
            for (nx, ny), (px, py) in zip(norm_region, pixel_region):
                assert px == pytest.approx(nx * width, abs=1e-9)
                assert py == pytest.approx(ny * height, abs=1e-9)

            norm_area = Polygon(norm_region).area
            pixel_area = Polygon(pixel_region).area
            assert pixel_area == pytest.approx(norm_area * width * height, rel=1e-9)

            poly = detector._lane_polygon(lane, width, height)
            assert isinstance(poly, PreparedGeometry)

            pts = detector._lane_pts(lane, width, height)
            assert pts is not None
            assert pts.dtype == np.int32
            assert pts.shape == (len(norm_region), 2)
            for idx, (nx, ny) in enumerate(norm_region):
                assert pts[idx, 0] == int(nx * width)
                assert pts[idx, 1] == int(ny * height)

    def test_point_and_frame_assignment_invariant_across_resolutions(self):
        detector = TrafficDensityDetector(_make_config())

        # Normalized ground points: 4 strictly interior (one per lane) + 2 exterior
        normalized_queries = [
            ((0.25, 0.25), "north"),
            ((0.75, 0.25), "east"),
            ((0.75, 0.75), "south"),
            ((0.25, 0.75), "west"),
            ((0.50, 0.50), None),  # center gap between lanes
            ((0.01, 0.01), None),  # outer margin
        ]

        baseline_counts: dict[str, int] | None = None
        baseline_levels: dict[str, dict] | None = None
        baseline_recs: dict[str, dict] | None = None

        for width, height in RESOLUTIONS:
            for (nx, ny), expected_lane in normalized_queries:
                assert detector.lane_for_point((nx * width, ny * height), width, height) == expected_lane

            # Build proportionally scaled detections whose ground points match normalized_queries
            # plus extra vehicles in south so lanes have distinct counts.
            scaled_dets = []
            for (nx, ny), _ in normalized_queries:
                gx = int(round(nx * width))
                gy = int(round(ny * height))
                half_w = max(4, int(round(0.03 * width)))
                box_h = max(6, int(round(0.06 * height)))
                scaled_dets.append(_det([gx - half_w, gy - box_h, gx + half_w, gy]))
            for offset in (-0.08, 0.0, 0.08):
                gx = int(round((0.75 + offset) * width))
                gy = int(round(0.75 * height))
                scaled_dets.append(_det([gx - 6, gy - 12, gx + 6, gy]))

            frame = np.zeros((height, width, 3), dtype=np.uint8)
            analysis = detector.process_frame(frame, scaled_dets)

            assert analysis["lane_counts"] == {"north": 1, "east": 1, "south": 4, "west": 1}
            assert analysis["total_vehicles"] == sum(analysis["lane_counts"].values()) == 7

            if baseline_counts is None:
                baseline_counts = analysis["lane_counts"]
                baseline_levels = analysis["density_levels"]
                baseline_recs = analysis["signal_recommendations"]
            else:
                assert analysis["lane_counts"] == baseline_counts
                assert analysis["density_levels"] == baseline_levels
                assert analysis["signal_recommendations"] == baseline_recs

        # Verify caches remain isolated per resolution
        for width, height in RESOLUTIONS:
            for lane in NORMALIZED_LANES:
                assert (lane, width, height) in detector._poly_cache

    def test_pixel_space_lane_polygon_does_not_scale_with_resolution(self):
        pixel_lanes = {
            "fixed": {
                "name": "Fixed pixel lane",
                "region": [[20, 20], [180, 20], [180, 180], [20, 180]],
            }
        }
        detector = TrafficDensityDetector(_make_config(lanes=pixel_lanes))
        assert detector.normalized["fixed"] is False

        for width, height in RESOLUTIONS:
            assert detector._pixel_region("fixed", width, height) == [
                (20.0, 20.0),
                (180.0, 20.0),
                (180.0, 180.0),
                (20.0, 180.0),
            ]
            assert detector.lane_for_point((100.0, 100.0), width, height) == "fixed"
            assert detector.lane_for_point((220.0, 100.0), width, height) is None

    def test_density_level_ordering_and_score_monotonicity(self):
        assert LEVELS == ("CLEAR", "LIGHT", "MODERATE", "HEAVY", "CONGESTED")

        # Direct categorize() monotonicity across 0..40
        prev_rank = -1
        seen_levels: list[str] = []
        for count in range(41):
            level = categorize(count)
            assert level in LEVELS
            rank = LEVELS.index(level)
            score = rank / float(len(LEVELS) - 1)
            assert 0.0 <= score <= 1.0
            assert rank >= prev_rank
            prev_rank = rank
            if not seen_levels or seen_levels[-1] != level:
                seen_levels.append(level)
        assert seen_levels == list(LEVELS)

        # End-to-end process_frame() monotonicity across resolutions
        detector = TrafficDensityDetector(_make_config())
        for width, height in RESOLUTIONS:
            frame = np.zeros((height, width, 3), dtype=np.uint8)
            gx = int(round(0.25 * width))
            gy = int(round(0.25 * height))
            prev_level_score = -1.0
            prev_green_score = -1.0

            for count in (0, 1, 3, 4, 6, 8, 9, 15, 16, 20, 25, 26, 35):
                dets = [_det([gx - 5, gy - 10, gx + 5, gy]) for _ in range(count)]
                analysis = detector.process_frame(frame, dets)

                north_info = analysis["density_levels"]["north"]
                assert north_info["vehicle_count"] == count
                assert north_info["level"] == categorize(count)
                assert analysis["total_vehicles"] == count

                level_score = LEVELS.index(north_info["level"]) / float(len(LEVELS) - 1)
                assert 0.0 <= level_score <= 1.0
                assert level_score >= prev_level_score
                prev_level_score = level_score

                rec = analysis["signal_recommendations"]["north"]
                suggested = rec["suggested_green"]
                assert 8 <= suggested <= 45
                green_score = (suggested - 8) / float(45 - 8)
                assert 0.0 <= green_score <= 1.0
                assert green_score >= prev_green_score
                prev_green_score = green_score

    @pytest.mark.parametrize("width, height", RESOLUTIONS)
    def test_out_of_frame_negative_and_clamped_bounding_boxes(self, width: int, height: int):
        detector = TrafficDensityDetector(_make_config())
        frame = np.zeros((height, width, 3), dtype=np.uint8)

        # Ground point of [-40, -30, -10, -5] is (-25, -5) -> out of frame
        neg_outside = _det([-40, -30, -10, -5])
        # Ground point beyond bottom-right frame boundary -> out of frame
        beyond_frame = _det([width + 10, height + 10, width + 80, height + 80])
        # Straddling right/bottom edge with ground point outside frame
        straddle_out = _det([width - 5, height - 5, width + 50, height + 20])
        # Clamped to exact full-frame boundary: ground point (width/2, height) -> outside all lanes
        full_clamped = _det([0, 0, width, height])
        # Partially negative top/left, but ground point strictly inside north lane (0.25w, 0.25h)
        gx_n = int(round(0.25 * width))
        gy_n = int(round(0.25 * height))
        partial_negative_in_north = _det([-20, -15, 2 * gx_n + 20, gy_n])
        # Clamped at x2=width-1, y2=height-1: ground point inside south lane if x1 is in [0.55w, 0.95w]
        clamped_near_edge_outside = _det([0, 0, width - 1, height - 1])
        # Degenerate zero-area box whose ground point is inside east lane (0.75w, 0.25h)
        gx_e = int(round(0.75 * width))
        gy_e = int(round(0.25 * height))
        degenerate_in_east = _det([gx_e, gy_e, gx_e, gy_e])
        # Inverted box whose ground point is outside all lanes
        inverted_outside = _det([width + 20, height + 20, width + 5, height + 5])

        detections = [
            neg_outside,
            beyond_frame,
            straddle_out,
            full_clamped,
            partial_negative_in_north,
            clamped_near_edge_outside,
            degenerate_in_east,
            inverted_outside,
        ]

        analysis = detector.process_frame(frame, detections)
        assert analysis["lane_counts"]["north"] == 1
        assert analysis["lane_counts"]["east"] == 1
        assert analysis["lane_counts"]["south"] == 0
        assert analysis["lane_counts"]["west"] == 0
        assert analysis["total_vehicles"] == 2

        # draw_detections must also handle negative/out-of-frame/clamped boxes without crashing
        annotated = detector.draw_detections(frame.copy(), analysis, detections)
        assert annotated.shape == (height, width, 3)
        assert annotated.dtype == np.uint8


# =============================================================================
# 3. detection.violations.ViolationDetector polygon & stopline scaling invariants
# =============================================================================


class TestViolationDetectorScalingProperties:
    """Stopline and footpath polygon scaling invariants across frame resolutions."""

    def test_normalized_stopline_scales_linearly_across_resolutions(self, tmp_path):
        stopline_cfg = {
            "enabled": True,
            "y": 0.62,
            "lane": "south",
            "y_by_lane": {"north": 0.35, "east": 0.50, "west": 0.78},
        }
        detector = ViolationDetector(_make_config(stopline=stopline_cfg), snapshot_dir=tmp_path)

        base_h = RESOLUTIONS[0][1]
        base_default = detector._line_y(base_h)

        for _, height in RESOLUTIONS:
            assert detector._line_y(height) == pytest.approx(0.62 * height, abs=1e-9)
            assert detector._line_y(height, "south") == pytest.approx(0.62 * height, abs=1e-9)
            assert detector._line_y(height, "north") == pytest.approx(0.35 * height, abs=1e-9)
            assert detector._line_y(height, "east") == pytest.approx(0.50 * height, abs=1e-9)
            assert detector._line_y(height, "west") == pytest.approx(0.78 * height, abs=1e-9)
            # Exact proportionality ratio relative to base resolution
            assert detector._line_y(height) / base_default == pytest.approx(height / base_h, rel=1e-9)

        # Boundary normalized values 0.0 and 1.0
        for _, height in RESOLUTIONS:
            assert detector._to_pixels(0.0, height) == pytest.approx(0.0)
            assert detector._to_pixels(1.0, height) == pytest.approx(float(height))

    def test_pixel_space_stopline_remains_constant_across_resolutions(self, tmp_path):
        stopline_cfg = {
            "enabled": True,
            "y": 180.0,
            "lane": "south",
            "y_by_lane": {"north": 120.0},
        }
        detector = ViolationDetector(_make_config(stopline=stopline_cfg), snapshot_dir=tmp_path)

        for _, height in RESOLUTIONS:
            assert detector._line_y(height) == pytest.approx(180.0)
            assert detector._line_y(height, "south") == pytest.approx(180.0)
            assert detector._line_y(height, "north") == pytest.approx(120.0)

    @pytest.mark.parametrize("width, height", RESOLUTIONS)
    def test_red_light_crossing_resolution_invariance(self, tmp_path, width: int, height: int):
        stopline_cfg = {
            "enabled": True,
            "y": 0.60,
            "lane": "south",
            "y_by_lane": {"north": 0.40},
        }
        detector = ViolationDetector(_make_config(stopline=stopline_cfg), snapshot_dir=tmp_path)
        frame = np.zeros((height, width, 3), dtype=np.uint8)

        # Track 1: crosses south stopline (0.55 -> 0.65) while RED -> violation
        crossing_red = _make_track(1, (0.75 * width, 0.55 * height), (0.75 * width, 0.65 * height))
        # Track 2: stays above south stopline (0.45 -> 0.55) while RED -> no violation
        above_line = _make_track(2, (0.75 * width, 0.45 * height), (0.75 * width, 0.55 * height))
        # Track 3: moves upward across south stopline (0.65 -> 0.55) while RED -> no violation
        reverse_dir = _make_track(3, (0.75 * width, 0.65 * height), (0.75 * width, 0.55 * height))
        # Track 4: crosses north stopline (0.35 -> 0.45) while GREEN -> no violation
        crossing_green = _make_track(4, (0.25 * width, 0.35 * height), (0.25 * width, 0.45 * height))

        def lane_for_point(pt: tuple[float, float]) -> str:
            return "north" if pt[0] < 0.5 * width else "south"

        result = detector.analyze(
            frame,
            [crossing_red, above_line, reverse_dir, crossing_green],
            {"south": "RED", "north": "GREEN"},
            lane_for_point=lane_for_point,
            now=100.0,
        )
        assert result["counts"]["red_light"] == 1
        assert result["red_light_violations"][0]["track_id"] == 1
        assert result["red_light_violations"][0]["lane_id"] == "south"

    @pytest.mark.parametrize("width, height", RESOLUTIONS)
    def test_footpath_polygon_scaling_and_containment_invariance(
        self, tmp_path, width: int, height: int
    ):
        detector = ViolationDetector(_make_config(), snapshot_dir=tmp_path)

        for name, norm_region in NORMALIZED_FOOTPATHS.items():
            raw_poly = detector._polygon(norm_region, width, height)
            assert isinstance(raw_poly, Polygon)
            norm_area = Polygon(norm_region).area
            assert raw_poly.area == pytest.approx(norm_area * width * height, rel=1e-9)

            prepared = detector._prepared_polygon(name, norm_region, width, height)
            assert isinstance(prepared, PreparedGeometry)
            assert (name, width, height) in detector._poly_cache

        # Normalized centroids: inside west_sidewalk, inside east_sidewalk, and center road (outside)
        frame = np.zeros((height, width, 3), dtype=np.uint8)
        t_west = _make_track(10, None, (0.075 * width, 0.50 * height))
        t_east = _make_track(11, None, (0.925 * width, 0.50 * height))
        t_road = _make_track(12, None, (0.50 * width, 0.50 * height))

        result = detector.analyze(
            frame,
            [t_west, t_east, t_road],
            {"south": "GREEN"},
            now=100.0,
        )
        assert result["counts"]["footpath"] == 2
        flagged_pairs = {
            (item["track_id"], item["lane_id"]) for item in result["footpath_violations"]
        }
        assert flagged_pairs == {(10, "west_sidewalk"), (11, "east_sidewalk")}

    def test_pixel_space_and_degenerate_footpath_regions_across_resolutions(self, tmp_path):
        regions = {
            "fixed_pixel": [[10, 10], [80, 10], [80, 80], [10, 80]],
            "empty": [],
            "two_points": [[0.1, 0.1], [0.5, 0.5]],
        }
        detector = ViolationDetector(_make_config(footpath_regions=regions), snapshot_dir=tmp_path)

        for width, height in RESOLUTIONS:
            fixed_poly = detector._polygon(regions["fixed_pixel"], width, height)
            assert isinstance(fixed_poly, Polygon)
            assert fixed_poly.area == pytest.approx(70.0 * 70.0)
            assert fixed_poly.contains(Point(45.0, 45.0))
            assert not fixed_poly.contains(Point(150.0, 150.0))

            assert detector._polygon(regions["empty"], width, height) is None
            assert detector._polygon(regions["two_points"], width, height) is None
            assert detector._prepared_polygon("empty", regions["empty"], width, height) is None
            assert detector._prepared_polygon("two_points", regions["two_points"], width, height) is None
