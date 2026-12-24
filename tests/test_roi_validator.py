from __future__ import annotations

import copy
import importlib.util
import json
import math
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent

try:
    from detection.roi_validator import (
        ROIValidationResult,
        denormalize_polygon,
        estimate_polygon_overlap,
        has_self_intersection,
        normalize_polygon,
        polygon_area,
        validate_roi_config,
    )
except ModuleNotFoundError:
    # detection/__init__.py eagerly imports shapely-backed detectors; load the
    # stdlib-only roi_validator directly when running without optional ML deps.
    _spec = importlib.util.spec_from_file_location(
        "roi_validator", ROOT / "detection" / "roi_validator.py"
    )
    assert _spec is not None and _spec.loader is not None
    _mod = importlib.util.module_from_spec(_spec)
    sys.modules[_spec.name] = _mod
    _spec.loader.exec_module(_mod)
    ROIValidationResult = _mod.ROIValidationResult
    denormalize_polygon = _mod.denormalize_polygon
    estimate_polygon_overlap = _mod.estimate_polygon_overlap
    has_self_intersection = _mod.has_self_intersection
    normalize_polygon = _mod.normalize_polygon
    polygon_area = _mod.polygon_area
    validate_roi_config = _mod.validate_roi_config


def _repo_config() -> dict:
    return json.loads((ROOT / "config" / "system_config.json").read_text(encoding="utf-8"))


def test_valid_repo_system_config():
    config = _repo_config()
    result = validate_roi_config(config)

    assert isinstance(result, ROIValidationResult)
    assert result.valid is True
    assert result.errors == []
    assert result.warnings == []
    assert set(result.lane_areas.keys()) == {"north", "east", "south", "west"}
    assert result.lane_areas["north"] == pytest.approx((0.508 - 0.234) * (0.694 - 0.417))
    assert result.lane_areas["east"] == pytest.approx((1.0 - 0.742) * (0.861 - 0.417))
    assert result.lane_areas["south"] == pytest.approx((0.742 - 0.391) * (1.0 - 0.694))
    assert result.lane_areas["west"] == pytest.approx((0.234 - 0.0) * (0.75 - 0.417))


def test_valid_pixel_space_config_with_footpaths_and_stopline():
    config = {
        "resolution": [1280, 720],
        "lanes": {
            "north": {"region": [[100, 100], [500, 100], [500, 350], [100, 350]]},
            "south": {"region": [[600, 360], [1100, 360], [1100, 700], [600, 700]]},
        },
        "footpath_regions": {
            "left_walk": [[0, 100], [90, 100], [90, 700], [0, 700]],
        },
        "stopline": {
            "enabled": True,
            "y": 420,
            "lane": "south",
            "y_by_lane": {"north": 300, "south": 420},
        },
    }
    result = validate_roi_config(config)
    assert result.valid is True
    assert result.errors == []
    assert result.warnings == []
    assert result.lane_areas["north"] == pytest.approx(400 * 250)
    assert result.lane_areas["south"] == pytest.approx(500 * 340)


@pytest.mark.parametrize(
    "bad_region",
    [
        [],
        [[0.1, 0.1]],
        [[0.1, 0.1], [0.5, 0.5]],
        [[0.1, 0.1], [0.5, 0.5], [0.1, 0.1]],  # closing duplicate leaves only 2 distinct vertices
    ],
)
def test_degenerate_fewer_than_three_vertices_rejected(bad_region):
    config = _repo_config()
    config["lanes"]["north"]["region"] = bad_region
    result = validate_roi_config(config)

    assert result.valid is False
    assert any("north" in err and "at least 3" in err for err in result.errors)


@pytest.mark.parametrize(
    "bad_region",
    [
        [[-0.05, 0.2], [0.5, 0.2], [0.5, 0.6], [-0.05, 0.6]],
        [[0.2, 0.2], [1.15, 0.2], [1.15, 0.6], [0.2, 0.6]],
        [[0.2, 0.2], [0.5, 0.2], [0.5, 1.5], [0.2, 1.5]],
    ],
)
def test_out_of_bounds_normalized_coordinates_rejected(bad_region):
    config = _repo_config()
    config["lanes"]["north"]["region"] = bad_region
    result = validate_roi_config(config)

    assert result.valid is False
    assert any("north" in err and "out-of-bounds" in err for err in result.errors)


def test_out_of_bounds_pixel_space_coordinates_rejected():
    config = {
        "resolution": [1280, 720],
        "lanes": {
            "east": {"region": [[800, 200], [1400, 200], [1400, 600], [800, 600]]},
        },
    }
    result = validate_roi_config(config)

    assert result.valid is False
    assert any("east" in err and "pixel bounds" in err for err in result.errors)


@pytest.mark.parametrize(
    "bad_point",
    [
        [math.nan, 0.5],
        [0.5, math.inf],
        [-math.inf, 0.5],
        [True, 0.5],
        ["0.5", 0.5],
    ],
)
def test_non_finite_and_non_numeric_coordinates_rejected(bad_point):
    config = _repo_config()
    config["lanes"]["west"]["region"] = [bad_point, [0.2, 0.4], [0.2, 0.7], [0.0, 0.7]]
    result = validate_roi_config(config)

    assert result.valid is False
    assert any("west" in err and "finite numeric" in err for err in result.errors)


@pytest.mark.parametrize(
    "collinear_region",
    [
        [[0.1, 0.5], [0.4, 0.5], [0.8, 0.5]],
        [[0.5, 0.1], [0.5, 0.4], [0.5, 0.9]],
        [[0.1, 0.1], [0.3, 0.3], [0.6, 0.6], [0.9, 0.9]],
    ],
)
def test_zero_area_collinear_polygon_rejected(collinear_region):
    config = _repo_config()
    config["lanes"]["south"]["region"] = collinear_region
    result = validate_roi_config(config)

    assert result.valid is False
    assert result.lane_areas["south"] == pytest.approx(0.0)
    assert any("south" in err and "zero area" in err for err in result.errors)


def test_self_intersecting_bowtie_polygon_rejected():
    bowtie = [[0.1, 0.1], [0.4, 0.4], [0.4, 0.1], [0.1, 0.4]]
    assert has_self_intersection(bowtie) is True

    config = _repo_config()
    config["lanes"]["north"]["region"] = bowtie
    result = validate_roi_config(config)

    assert result.valid is False
    assert any("north" in err and "self-intersecting" in err for err in result.errors)

    # Also rejected in footpath_regions
    fp_config = _repo_config()
    fp_config["footpath_regions"] = {"sidewalk": bowtie}
    fp_result = validate_roi_config(fp_config)

    assert fp_result.valid is False
    assert any("sidewalk" in err and "self-intersecting" in err for err in fp_result.errors)


def test_overlapping_lanes_emit_warning():
    config = copy.deepcopy(_repo_config())
    # Shift east lane to heavily overlap with north lane ([0.234..0.508, 0.417..0.694])
    config["lanes"]["east"]["region"] = [
        [0.30, 0.45],
        [0.60, 0.45],
        [0.60, 0.70],
        [0.30, 0.70],
    ]
    result = validate_roi_config(config)

    assert result.valid is True
    assert result.errors == []
    assert any("north" in w and "east" in w and "overlap" in w for w in result.warnings)


def test_stopline_validation_errors_and_warnings():
    config = _repo_config()
    config["stopline"] = {
        "enabled": True,
        "y": 1.4,
        "lane": "nonexistent",
        "y_by_lane": {"north": -0.2, "mystery": 0.5},
    }
    result = validate_roi_config(config)

    assert result.valid is False
    assert any("stopline.y" in err for err in result.errors)
    assert any("stopline.y_by_lane['north']" in err for err in result.errors)
    assert any("nonexistent" in w for w in result.warnings)
    assert any("mystery" in w for w in result.warnings)


def test_normalize_and_denormalize_round_trip():
    width, height = 1280, 720
    norm_poly = [(0.234, 0.417), (0.508, 0.417), (0.508, 0.694), (0.234, 0.694)]

    pixel_poly = denormalize_polygon(norm_poly, width, height)
    expected_pixels = [
        (0.234 * 1280, 0.417 * 720),
        (0.508 * 1280, 0.417 * 720),
        (0.508 * 1280, 0.694 * 720),
        (0.234 * 1280, 0.694 * 720),
    ]
    assert len(pixel_poly) == len(expected_pixels)
    for actual, expected in zip(pixel_poly, expected_pixels):
        assert actual == pytest.approx(expected)

    round_tripped = normalize_polygon(pixel_poly, width, height)
    assert len(round_tripped) == len(norm_poly)
    for actual, expected in zip(round_tripped, norm_poly):
        assert actual == pytest.approx(expected)

    # Pixel -> norm -> pixel round-trip
    raw_pixels = [[100, 150], [640, 150], [640, 540], [100, 540]]
    as_norm = normalize_polygon(raw_pixels, width, height)
    back_to_pixels = denormalize_polygon(as_norm, width, height)
    for actual, expected in zip(back_to_pixels, raw_pixels):
        assert actual == pytest.approx(tuple(expected))

    # Area scales by width * height
    assert polygon_area(pixel_poly) == pytest.approx(polygon_area(norm_poly) * width * height)


def test_normalize_denormalize_reject_invalid_inputs():
    with pytest.raises(ValueError, match="width"):
        normalize_polygon([[0, 0], [10, 0], [10, 10]], 0, 720)
    with pytest.raises(ValueError, match="height"):
        denormalize_polygon([[0.0, 0.0], [1.0, 0.0], [1.0, 1.0]], 1280, -10)
    with pytest.raises(ValueError, match="finite numeric"):
        normalize_polygon([[math.nan, 0], [10, 0], [10, 10]], 1280, 720)


def test_estimate_polygon_overlap_disjoint_and_identical():
    a = [(0.0, 0.0), (0.5, 0.0), (0.5, 0.5), (0.0, 0.5)]
    b_touching = [(0.5, 0.0), (1.0, 0.0), (1.0, 0.5), (0.5, 0.5)]
    b_half = [(0.25, 0.0), (0.75, 0.0), (0.75, 0.5), (0.25, 0.5)]

    assert estimate_polygon_overlap(a, b_touching) == 0.0
    assert estimate_polygon_overlap(a, a) == pytest.approx(1.0)
    assert estimate_polygon_overlap(a, b_half) == pytest.approx(0.5)
