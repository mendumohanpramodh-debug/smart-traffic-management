"""Stdlib-only ROI lane, footpath, and stopline polygon validator and geometry utilities.

Validates both normalized (``0.0..1.0``) and pixel-space ROI configurations
without requiring third-party geometry libraries such as ``shapely``.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Sequence

Point2D = tuple[float, float]

_AREA_EPS = 1e-12
_GEOM_EPS = 1e-12
# Coordinates slightly above 1.0 (e.g. 1.05, 1.5, 2.0) are treated as out-of-bounds
# normalized coordinates rather than 1-2 pixel ROIs.
_NORMALIZED_OVERFLOW_CEILING = 2.0


@dataclass
class ROIValidationResult:
    """Structured result returned by :func:`validate_roi_config`."""

    valid: bool
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    lane_areas: dict[str, float] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "valid": self.valid,
            "errors": list(self.errors),
            "warnings": list(self.warnings),
            "lane_areas": dict(self.lane_areas),
        }


def _is_finite_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _validate_dimensions(width: float, height: float) -> tuple[float, float]:
    if not _is_finite_number(width) or float(width) <= 0.0:
        raise ValueError(f"width must be a finite positive number, got {width!r}")
    if not _is_finite_number(height) or float(height) <= 0.0:
        raise ValueError(f"height must be a finite positive number, got {height!r}")
    return float(width), float(height)


def _parse_points(points: Any, label: str = "polygon") -> list[Point2D]:
    if not isinstance(points, Sequence) or isinstance(points, (str, bytes)):
        raise ValueError(f"{label} must be a sequence of [x, y] points")
    parsed: list[Point2D] = []
    for idx, pt in enumerate(points):
        if not isinstance(pt, Sequence) or isinstance(pt, (str, bytes)) or len(pt) != 2:
            raise ValueError(f"{label} point[{idx}] must be a 2-element [x, y] sequence, got {pt!r}")
        x, y = pt[0], pt[1]
        if not _is_finite_number(x) or not _is_finite_number(y):
            raise ValueError(f"{label} point[{idx}] must contain finite numeric coordinates, got {pt!r}")
        parsed.append((float(x), float(y)))
    return parsed


def normalize_polygon(
    points: Sequence[Sequence[float]],
    width: float,
    height: float,
) -> list[Point2D]:
    """Convert pixel-space polygon coordinates into normalized ``0.0..1.0`` space."""
    w, h = _validate_dimensions(width, height)
    parsed = _parse_points(points, label="points")
    return [(x / w, y / h) for x, y in parsed]


def denormalize_polygon(
    points: Sequence[Sequence[float]],
    width: float,
    height: float,
) -> list[Point2D]:
    """Convert normalized ``0.0..1.0`` polygon coordinates into pixel space."""
    w, h = _validate_dimensions(width, height)
    parsed = _parse_points(points, label="points")
    return [(x * w, y * h) for x, y in parsed]


def _clean_ring(points: Sequence[Point2D]) -> list[Point2D]:
    """Collapse consecutive duplicate vertices and an explicit closing vertex."""
    ring: list[Point2D] = []
    for pt in points:
        if not ring or abs(pt[0] - ring[-1][0]) > _GEOM_EPS or abs(pt[1] - ring[-1][1]) > _GEOM_EPS:
            ring.append(pt)
    if (
        len(ring) > 1
        and abs(ring[0][0] - ring[-1][0]) <= _GEOM_EPS
        and abs(ring[0][1] - ring[-1][1]) <= _GEOM_EPS
    ):
        ring.pop()
    return ring


def polygon_area(points: Sequence[Sequence[float]]) -> float:
    """Compute the unsigned area of a 2D polygon using the shoelace formula."""
    if len(points) < 3:
        return 0.0
    acc = 0.0
    n = len(points)
    for i in range(n):
        x1, y1 = float(points[i][0]), float(points[i][1])
        x2, y2 = float(points[(i + 1) % n][0]), float(points[(i + 1) % n][1])
        acc += x1 * y2 - x2 * y1
    return 0.5 * abs(acc)


def _orient(a: Point2D, b: Point2D, c: Point2D) -> float:
    return (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])


def _on_segment(a: Point2D, p: Point2D, b: Point2D) -> bool:
    return (
        min(a[0], b[0]) - _GEOM_EPS <= p[0] <= max(a[0], b[0]) + _GEOM_EPS
        and min(a[1], b[1]) - _GEOM_EPS <= p[1] <= max(a[1], b[1]) + _GEOM_EPS
    )


def _segments_intersect(a1: Point2D, a2: Point2D, b1: Point2D, b2: Point2D) -> bool:
    o1 = _orient(a1, a2, b1)
    o2 = _orient(a1, a2, b2)
    o3 = _orient(b1, b2, a1)
    o4 = _orient(b1, b2, a2)

    if ((o1 > _GEOM_EPS and o2 < -_GEOM_EPS) or (o1 < -_GEOM_EPS and o2 > _GEOM_EPS)) and (
        (o3 > _GEOM_EPS and o4 < -_GEOM_EPS) or (o3 < -_GEOM_EPS and o4 > _GEOM_EPS)
    ):
        return True

    if abs(o1) <= _GEOM_EPS and _on_segment(a1, b1, a2):
        return True
    if abs(o2) <= _GEOM_EPS and _on_segment(a1, b2, a2):
        return True
    if abs(o3) <= _GEOM_EPS and _on_segment(b1, a1, b2):
        return True
    if abs(o4) <= _GEOM_EPS and _on_segment(b1, a2, b2):
        return True
    return False


def has_self_intersection(points: Sequence[Point2D]) -> bool:
    """Return True if any non-adjacent edges intersect or adjacent edges fold back."""
    ring = _clean_ring(points)
    n = len(ring)
    if n < 3:
        return False

    # Check adjacent edge 180-degree fold-backs (degenerate spikes).
    for i in range(n):
        p0 = ring[i]
        p1 = ring[(i + 1) % n]
        p2 = ring[(i + 2) % n]
        ux, uy = p1[0] - p0[0], p1[1] - p0[1]
        vx, vy = p2[0] - p1[0], p2[1] - p1[1]
        cross = ux * vy - uy * vx
        dot = ux * vx + uy * vy
        if abs(cross) <= _GEOM_EPS and dot < -_GEOM_EPS:
            return True

    if n < 4:
        return False

    for i in range(n):
        a1 = ring[i]
        a2 = ring[(i + 1) % n]
        for j in range(i + 2, n):
            if i == 0 and j == n - 1:
                continue
            b1 = ring[j]
            b2 = ring[(j + 1) % n]
            if _segments_intersect(a1, a2, b1, b2):
                return True
    return False


def point_in_polygon(point: Point2D, polygon: Sequence[Point2D]) -> bool:
    """Ray-casting point-in-polygon test (even-odd rule)."""
    n = len(polygon)
    if n < 3:
        return False
    px, py = point
    inside = False
    j = n - 1
    for i in range(n):
        xi, yi = polygon[i]
        xj, yj = polygon[j]
        if (yi > py) != (yj > py):
            x_intersect = (xj - xi) * (py - yi) / (yj - yi) + xi
            if px < x_intersect:
                inside = not inside
        j = i
    return inside


def _bbox(polygon: Sequence[Point2D]) -> tuple[float, float, float, float]:
    xs = [p[0] for p in polygon]
    ys = [p[1] for p in polygon]
    return min(xs), min(ys), max(xs), max(ys)


def estimate_polygon_overlap(
    poly_a: Sequence[Point2D],
    poly_b: Sequence[Point2D],
    *,
    grid_size: int = 20,
) -> float:
    """Estimate overlap ratio relative to ``min(area_a, area_b)`` via bbox + grid sampling.

    Returns ``0.0`` when bounding boxes are disjoint or only touch along an edge.
    """
    if grid_size < 1:
        raise ValueError(f"grid_size must be >= 1, got {grid_size!r}")
    area_a = polygon_area(poly_a)
    area_b = polygon_area(poly_b)
    min_area = min(area_a, area_b)
    if min_area <= _AREA_EPS:
        return 0.0

    ax0, ay0, ax1, ay1 = _bbox(poly_a)
    bx0, by0, bx1, by1 = _bbox(poly_b)

    ix0 = max(ax0, bx0)
    iy0 = max(ay0, by0)
    ix1 = min(ax1, bx1)
    iy1 = min(ay1, by1)
    if ix1 - ix0 <= _GEOM_EPS or iy1 - iy0 <= _GEOM_EPS:
        return 0.0

    dx = (ix1 - ix0) / grid_size
    dy = (iy1 - iy0) / grid_size
    hits = 0
    for gx in range(grid_size):
        x = ix0 + (gx + 0.5) * dx
        for gy in range(grid_size):
            y = iy0 + (gy + 0.5) * dy
            pt = (x, y)
            if point_in_polygon(pt, poly_a) and point_in_polygon(pt, poly_b):
                hits += 1

    if hits == 0:
        return 0.0

    inter_bbox_area = (ix1 - ix0) * (iy1 - iy0)
    estimated_inter = (hits / (grid_size * grid_size)) * inter_bbox_area
    return min(1.0, estimated_inter / min_area)


def _check_polygon_bounds(
    points: Sequence[Point2D],
    resolution: tuple[float, float] | None,
    label: str,
) -> tuple[bool, list[str]]:
    """Validate polygon coordinate bounds and return ``(is_normalized, errors)``."""
    errors: list[str] = []
    min_val = min(min(x, y) for x, y in points)
    max_val = max(max(x, y) for x, y in points)

    if 0.0 <= min_val and max_val <= 1.0:
        return True, errors

    if min_val < 0.0:
        if resolution is None or max(abs(min_val), abs(max_val)) <= _NORMALIZED_OVERFLOW_CEILING:
            errors.append(f"{label} has out-of-bounds normalized coordinates (expected 0.0..1.0)")
            return True, errors
        errors.append(f"{label} has negative pixel-space coordinates (expected >= 0)")
        return False, errors

    # max_val > 1.0 and min_val >= 0.0
    if resolution is None:
        errors.append(
            f"{label} has out-of-bounds normalized coordinates > 1.0 "
            "(provide resolution [width, height] for pixel-space coordinates)"
        )
        return True, errors

    if max_val <= _NORMALIZED_OVERFLOW_CEILING:
        errors.append(f"{label} has out-of-bounds normalized coordinates (expected 0.0..1.0)")
        return True, errors

    width, height = resolution
    for idx, (x, y) in enumerate(points):
        if x < 0.0 or x > width or y < 0.0 or y > height:
            errors.append(
                f"{label} point[{idx}] ({x}, {y}) is out of pixel bounds "
                f"(0..{width:g}, 0..{height:g})"
            )
            break
    return False, errors


def _validate_polygon(
    raw_region: Any,
    resolution: tuple[float, float] | None,
    label: str,
) -> tuple[list[Point2D] | None, bool, float | None, list[str]]:
    """Validate a single ROI polygon.

    Returns ``(clean_points_or_None, is_normalized, area_or_None, errors)``.
    """
    errors: list[str] = []
    try:
        parsed = _parse_points(raw_region, label=label)
    except ValueError as exc:
        return None, True, None, [str(exc)]

    ring = _clean_ring(parsed)
    if len(ring) < 3:
        errors.append(f"{label} must have at least 3 distinct vertices, got {len(ring)}")
        return None, True, 0.0, errors

    is_normalized, bound_errors = _check_polygon_bounds(ring, resolution, label)
    errors.extend(bound_errors)

    area = polygon_area(ring)
    if area <= _AREA_EPS:
        errors.append(f"{label} has zero area (degenerate or collinear vertices)")

    if has_self_intersection(ring):
        errors.append(f"{label} has self-intersecting edges (bow-tie or crossing polygon)")

    return ring, is_normalized, area, errors


def _validate_stopline_y(
    value: Any,
    resolution: tuple[float, float] | None,
    label: str,
) -> str | None:
    if not _is_finite_number(value):
        return f"{label} must be a finite number, got {value!r}"
    y = float(value)
    if y < 0.0:
        return f"{label} must be >= 0.0, got {y}"
    if y <= 1.0:
        return None
    if resolution is None:
        return f"{label} is out of normalized bounds (0.0..1.0), got {y}"
    if y <= _NORMALIZED_OVERFLOW_CEILING:
        return f"{label} is out of normalized bounds (0.0..1.0), got {y}"
    _, height = resolution
    if y > height:
        return f"{label} ({y}) exceeds frame height ({height:g})"
    return None


def validate_roi_config(
    config: dict[str, Any],
    *,
    overlap_threshold: float = 0.10,
    grid_size: int = 20,
) -> ROIValidationResult:
    """Validate lane, footpath, and stopline ROI geometry in ``config``.

    Parameters
    ----------
    config:
        Configuration mapping containing ``lanes`` and optionally ``resolution``,
        ``footpath_regions``, and ``stopline``.
    overlap_threshold:
        Fraction of the smaller lane polygon area above which an overlap warning
        is emitted (default ``0.10`` = 10%).
    grid_size:
        Grid resolution per axis used for bounding-box overlap sampling.
    """
    errors: list[str] = []
    warnings: list[str] = []
    lane_areas: dict[str, float] = {}

    if not isinstance(config, dict):
        return ROIValidationResult(valid=False, errors=["config must be a mapping"], warnings=[], lane_areas={})

    resolution: tuple[float, float] | None = None
    if "resolution" in config and config["resolution"] is not None:
        raw_res = config["resolution"]
        if (
            not isinstance(raw_res, Sequence)
            or isinstance(raw_res, (str, bytes))
            or len(raw_res) != 2
            or not _is_finite_number(raw_res[0])
            or not _is_finite_number(raw_res[1])
            or float(raw_res[0]) <= 0.0
            or float(raw_res[1]) <= 0.0
        ):
            errors.append(f"resolution must be [width, height] with positive finite values, got {raw_res!r}")
        else:
            resolution = (float(raw_res[0]), float(raw_res[1]))

    # 1. Validate lanes
    lanes = config.get("lanes")
    valid_lanes: list[tuple[str, list[Point2D], bool]] = []
    lane_names: set[str] = set()
    if not isinstance(lanes, dict) or not lanes:
        errors.append("lanes must be a non-empty mapping")
    else:
        lane_names = set(lanes.keys())
        for lane_name, lane_info in lanes.items():
            label = f"lane {lane_name!r}"
            if not isinstance(lane_info, dict):
                errors.append(f"{label} must be a mapping containing a 'region' polygon")
                continue
            raw_region = lane_info.get("region")
            ring, is_normalized, area, poly_errors = _validate_polygon(raw_region, resolution, label)
            if area is not None:
                lane_areas[lane_name] = area
            errors.extend(poly_errors)
            if ring is not None and not poly_errors:
                valid_lanes.append((lane_name, ring, is_normalized))

    # 2. Pairwise overlap checks between distinct valid lane polygons
    for i in range(len(valid_lanes)):
        name_a, poly_a, norm_a = valid_lanes[i]
        for j in range(i + 1, len(valid_lanes)):
            name_b, poly_b, norm_b = valid_lanes[j]
            cmp_a, cmp_b = poly_a, poly_b
            if norm_a != norm_b and resolution is not None:
                width, height = resolution
                if not norm_a:
                    cmp_a = normalize_polygon(poly_a, width, height)
                if not norm_b:
                    cmp_b = normalize_polygon(poly_b, width, height)
            elif norm_a != norm_b:
                continue

            overlap = estimate_polygon_overlap(cmp_a, cmp_b, grid_size=grid_size)
            if overlap > overlap_threshold:
                warnings.append(
                    f"lanes {name_a!r} and {name_b!r} overlap excessively "
                    f"({overlap:.1%} of smaller lane area)"
                )

    # 3. Validate footpath_regions
    footpaths = config.get("footpath_regions")
    if footpaths is not None:
        if not isinstance(footpaths, dict):
            errors.append("footpath_regions must be a mapping")
        else:
            for region_name, raw_region in footpaths.items():
                label = f"footpath_region {region_name!r}"
                if isinstance(raw_region, dict):
                    raw_region = raw_region.get("region")
                _, _, _, poly_errors = _validate_polygon(raw_region, resolution, label)
                errors.extend(poly_errors)

    # 4. Validate stopline
    stopline = config.get("stopline")
    if stopline is not None:
        if not isinstance(stopline, dict):
            errors.append("stopline must be a mapping")
        else:
            if "y" in stopline and stopline["y"] is not None:
                err = _validate_stopline_y(stopline["y"], resolution, "stopline.y")
                if err:
                    errors.append(err)
            if "lane" in stopline and stopline["lane"] is not None:
                stopline_lane = stopline["lane"]
                if not isinstance(stopline_lane, str) or not stopline_lane.strip():
                    errors.append(f"stopline.lane must be a non-empty string, got {stopline_lane!r}")
                elif lane_names and stopline_lane not in lane_names:
                    warnings.append(f"stopline.lane {stopline_lane!r} is not defined in lanes")
            if "y_by_lane" in stopline and stopline["y_by_lane"] is not None:
                y_by_lane = stopline["y_by_lane"]
                if not isinstance(y_by_lane, dict):
                    errors.append("stopline.y_by_lane must be a mapping")
                else:
                    for lane_key, y_val in y_by_lane.items():
                        err = _validate_stopline_y(y_val, resolution, f"stopline.y_by_lane[{lane_key!r}]")
                        if err:
                            errors.append(err)
                        if lane_names and lane_key not in lane_names:
                            warnings.append(
                                f"stopline.y_by_lane references unknown lane {lane_key!r}"
                            )

    return ROIValidationResult(
        valid=not errors,
        errors=errors,
        warnings=warnings,
        lane_areas=lane_areas,
    )
