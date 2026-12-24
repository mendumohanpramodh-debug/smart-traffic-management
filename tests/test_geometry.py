from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import cv2
import numpy as np
import pytest
from shapely.geometry import Point
from shapely.prepared import PreparedGeometry

from detection.geometry import PreparedPolygonCache, is_normalized, scale_region


def test_is_normalized_checks_coordinate_bounds():
    assert is_normalized([[0, 0], [0.5, 0], [0.5, 1.0], [0, 1]]) is True
    assert is_normalized([]) is True
    assert is_normalized([[0, 0], [100, 0], [100, 100], [0, 100]]) is False
    assert is_normalized([[0.0, 0.0], [1.01, 0.5], [0.5, 1.0]]) is False
    assert is_normalized([[-0.1, 0.2], [0.5, 0.5], [0.2, 0.8]]) is False


def test_scale_region_handles_normalized_pixel_and_empty_regions():
    norm = [[0, 0], [0.5, 0], [0.5, 0.25], [0, 0.25]]
    assert scale_region(norm, 200, 400) == [
        (0.0, 0.0),
        (100.0, 0.0),
        (100.0, 100.0),
        (0.0, 100.0),
    ]

    pixels = [[10, 20], [110, 20], [110, 120], [10, 120]]
    assert scale_region(pixels, 200, 400) == [
        (10.0, 20.0),
        (110.0, 20.0),
        (110.0, 120.0),
        (10.0, 120.0),
    ]

    # Explicit normalized flag overrides auto-detection.
    assert scale_region([[0, 0], [1, 0], [1, 1]], 100, 100, normalized=False) == [
        (0.0, 0.0),
        (1.0, 0.0),
        (1.0, 1.0),
    ]

    assert scale_region([], 200, 400) == []
    assert scale_region(None, 200, 400) == []


def test_prepared_polygon_cache_caches_resizes_and_degenerate_regions():
    cache = PreparedPolygonCache()
    norm_region = [[0, 0], [0.5, 0], [0.5, 0.5], [0, 0.5]]
    pixel_region = [[10, 10], [60, 10], [60, 60], [10, 60]]

    # Normalized region cached and reused for same dimensions.
    poly_100 = cache.get("north", norm_region, 100, 100)
    assert isinstance(poly_100, PreparedGeometry)
    assert poly_100.contains(Point(25, 25))
    assert not poly_100.contains(Point(75, 75))
    assert cache.get("north", norm_region, 100, 100) is poly_100
    assert cache.entries[("north", 100, 100)] is poly_100

    # Frame resize creates a separate cached entry with scaled coordinates.
    poly_200 = cache.get("north", norm_region, 200, 200)
    assert isinstance(poly_200, PreparedGeometry)
    assert poly_200 is not poly_100
    assert poly_200.contains(Point(75, 75))
    assert cache.entries[("north", 200, 200)] is poly_200

    # Pixel region is not rescaled by frame dimensions.
    pixel_poly = cache.get("custom", pixel_region, 200, 200)
    assert isinstance(pixel_poly, PreparedGeometry)
    assert pixel_poly.contains(Point(30, 30))
    assert not pixel_poly.contains(Point(80, 80))

    # Empty and <3-point regions cache None.
    assert cache.get("empty", [], 100, 100) is None
    assert cache.entries[("empty", 100, 100)] is None
    assert cache.get("line", [[0, 0], [1, 1]], 100, 100) is None
    assert cache.entries[("line", 100, 100)] is None


def test_preview_lanes_uses_shared_scaling_for_normalized_and_pixel_regions(tmp_path):
    img_path = tmp_path / "frame.jpg"
    cv2.imwrite(str(img_path), np.zeros((100, 200, 3), dtype=np.uint8))

    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(
        json.dumps(
            {
                "lanes": {
                    "north": {"region": [[0, 0], [0.5, 0], [0.5, 0.5], [0, 0.5]]},
                    "pixel_lane": {"region": [[10, 20], [50, 20], [50, 60], [10, 60]]},
                },
                "stopline": {"enabled": False},
            }
        ),
        encoding="utf-8",
    )
    out_path = tmp_path / "preview.jpg"

    repo_root = Path(__file__).resolve().parent.parent
    proc = subprocess.run(
        [
            sys.executable,
            str(repo_root / "scripts" / "preview_lanes.py"),
            "--config",
            str(cfg_path),
            "--image",
            str(img_path),
            "--out",
            str(out_path),
        ],
        capture_output=True,
        text=True,
        check=True,
    )

    assert out_path.exists()
    json_blob = proc.stdout[: proc.stdout.rfind("}") + 1]
    payload = json.loads(json_blob)
    assert payload["frame"] == [200, 100]
    assert payload["lanes"]["north"] == [[0, 0], [100, 0], [100, 50], [0, 50]]
    assert payload["lanes"]["pixel_lane"] == [[10, 20], [50, 20], [50, 60], [10, 60]]
