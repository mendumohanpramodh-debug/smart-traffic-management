"""Lane-level traffic density analysis."""

from __future__ import annotations

import logging
import threading
from datetime import datetime, timezone
from typing import TYPE_CHECKING

from shapely.geometry import Point, Polygon
from shapely.prepared import prep

from .base_detector import BaseDetector

if TYPE_CHECKING:
    import numpy as np

logger = logging.getLogger("traffic.density")

LEVELS = ("CLEAR", "LIGHT", "MODERATE", "HEAVY", "CONGESTED")
DENSITY_COLORS = {
    "CLEAR": (80, 200, 120),
    "LIGHT": (80, 200, 220),
    "MODERATE": (0, 200, 255),
    "HEAVY": (0, 140, 255),
    "CONGESTED": (60, 60, 230),
}


def categorize(count: int) -> str:
    if count <= 3:
        return "CLEAR"
    if count <= 8:
        return "LIGHT"
    if count <= 15:
        return "MODERATE"
    if count <= 25:
        return "HEAVY"
    return "CONGESTED"


def _is_normalized(region: list) -> bool:
    return all(0.0 <= float(v) <= 1.0 for point in region for v in point)


class TrafficDensityDetector(BaseDetector):
    def __init__(self, config: dict):
        super().__init__(config)
        self.lanes: dict[str, dict] = {}
        self.normalized: dict[str, bool] = {}
        self.lane_polys: dict[str, Polygon | None] = {}
        self._poly_cache: dict[tuple[str, int, int], object | None] = {}
        self._pts_cache: dict[tuple[str, int, int], np.ndarray | None] = {}
        self._poly_lock = threading.Lock()
        self.reload_zones(config)

    def reload_zones(self, config: dict) -> None:
        """Refresh active lane polygons and clear geometry caches."""
        raw_lanes = config.get("lanes", {})
        if isinstance(raw_lanes, list):
            raw_lanes = {name: {"region": []} for name in raw_lanes}
        active_lanes = {
            lane: dict(info)
            for lane, info in (raw_lanes or {}).items()
            if isinstance(info, dict) and info.get("enabled", True)
        }
        normalized = {lane: _is_normalized(info.get("region", [])) for lane, info in active_lanes.items()}
        lane_polys = {}
        for lane, info in active_lanes.items():
            region = info.get("region", [])
            lane_polys[lane] = Polygon(region) if len(region) >= 3 else None

        with self._poly_lock:
            self.lanes = active_lanes
            self.normalized = normalized
            self.lane_polys = lane_polys
            self._poly_cache.clear()
            self._pts_cache.clear()

    # ------------------------------------------------------------------
    def _pixel_region(self, lane: str, width: int, height: int) -> list[tuple[float, float]]:
        with self._poly_lock:
            info = self.lanes.get(lane)
            is_norm = self.normalized.get(lane, False)
        if not info:
            return []
        region = info.get("region", [])
        if is_norm:
            return [(float(x) * width, float(y) * height) for x, y in region]
        return [(float(x), float(y)) for x, y in region]

    def _lane_polygon(self, lane: str, width: int, height: int):
        key = (lane, width, height)
        with self._poly_lock:
            if key in self._poly_cache:
                return self._poly_cache[key]
        region = self._pixel_region(lane, width, height)
        if len(region) < 3:
            polygon = None
        else:
            polygon = prep(Polygon(region))
        with self._poly_lock:
            if lane in self.lanes:
                self._poly_cache[key] = polygon
        return polygon

    def _lane_pts(self, lane: str, width: int, height: int) -> np.ndarray | None:
        key = (lane, width, height)
        with self._poly_lock:
            if key in self._pts_cache:
                return self._pts_cache[key]
        region = self._pixel_region(lane, width, height)
        if len(region) < 3:
            pts = None
        else:
            import numpy as np

            pts = np.array(region, dtype=np.int32)
        with self._poly_lock:
            if lane in self.lanes:
                self._pts_cache[key] = pts
        return pts

    def _ground_point(self, bbox: list[int]) -> tuple[float, float]:
        """Use the bottom-centre of the box (where the tyres meet the road)."""
        x1, _, x2, y2 = bbox
        return ((x1 + x2) / 2.0, float(y2))

    def lane_for_point(self, point: tuple[float, float], width: int, height: int) -> str | None:
        """Return the first lane polygon containing ``point``."""
        p = Point(point)
        with self._poly_lock:
            lane_names = list(self.lanes)
        for lane in lane_names:
            poly = self._lane_polygon(lane, width, height)
            if poly is not None and poly.contains(p):
                return lane
        return None

    # ------------------------------------------------------------------
    def process_frame(self, frame, detections: list[dict] | None = None) -> dict:
        height, width = frame.shape[:2]
        if detections is None:
            detections = self.detect(frame)

        with self._poly_lock:
            lane_names = list(self.lanes)
        polys = {lane: self._lane_polygon(lane, width, height) for lane in lane_names}
        lane_counts = {lane: 0 for lane in lane_names}
        lane_vehicles: dict[str, list[dict]] = {lane: [] for lane in lane_names}

        for det in detections:
            px, py = self._ground_point(det["bbox"])
            point = Point(px, py)
            assigned = None
            for lane, poly in polys.items():
                if poly is not None and poly.contains(point):
                    assigned = lane
                    break
            if assigned is None:
                continue
            lane_counts[assigned] += 1
            lane_vehicles[assigned].append(
                {
                    "bbox": det["bbox"],
                    "class_name": det["name"],
                    "confidence": det["confidence"],
                }
            )

        density_levels = {
            lane: {"vehicle_count": count, "level": categorize(count)}
            for lane, count in lane_counts.items()
        }
        recommendations = {
            lane: {
                "green": info["vehicle_count"] >= 6,
                "suggested_green": max(8, min(45, 8 + info["vehicle_count"] * 2)),
            }
            for lane, info in density_levels.items()
        }
        return {
            "timestamp": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "total_vehicles": sum(lane_counts.values()),
            "lane_counts": lane_counts,
            "lane_vehicles": lane_vehicles,
            "density_levels": density_levels,
            "signal_recommendations": recommendations,
            "detector": self.model_info(),
        }

    # ------------------------------------------------------------------
    def draw_detections(self, frame, analysis: dict, detections: list[dict] | None = None):
        import cv2

        height, width = frame.shape[:2]
        density_levels = analysis.get("density_levels", {})
        lane_counts = analysis.get("lane_counts", {})

        with self._poly_lock:
            lane_names = list(self.lanes)
        drawable: list[tuple[str, np.ndarray, str, int, tuple[int, int, int]]] = []
        for lane in lane_names:
            pts = self._lane_pts(lane, width, height)
            if pts is None:
                continue
            level = density_levels.get(lane, {}).get("level", "CLEAR")
            count = lane_counts.get(lane, 0)
            color = DENSITY_COLORS.get(level, (200, 200, 200))
            drawable.append((lane, pts, level, count, color))

        if drawable:
            overlay = frame.copy()
            for _, pts, _, _, color in drawable:
                cv2.fillPoly(overlay, [pts], color)
            cv2.addWeighted(overlay, 0.12, frame, 0.88, 0, frame)

            for lane, pts, level, count, color in drawable:
                cv2.polylines(frame, [pts], True, color, 2)
                label = f"{lane.upper()} {count} {level}"
                x, y = int(pts[0][0]), max(18, int(pts[0][1]) - 8)
                cv2.putText(frame, label, (x, y), cv2.FONT_HERSHEY_SIMPLEX, 0.55, (0, 0, 0), 3, cv2.LINE_AA)
                cv2.putText(frame, label, (x, y), cv2.FONT_HERSHEY_SIMPLEX, 0.55, color, 1, cv2.LINE_AA)

        if detections:
            for det in detections:
                x1, y1, x2, y2 = det["bbox"]
                cv2.rectangle(frame, (x1, y1), (x2, y2), (0, 220, 0), 2)
                tag = f'{det["name"]} {det["confidence"]:.2f}'
                cv2.putText(frame, tag, (x1, max(14, y1 - 5)), cv2.FONT_HERSHEY_SIMPLEX, 0.45, (0, 0, 0), 2, cv2.LINE_AA)
                cv2.putText(frame, tag, (x1, max(14, y1 - 5)), cv2.FONT_HERSHEY_SIMPLEX, 0.45, (0, 255, 0), 1, cv2.LINE_AA)
        return frame
