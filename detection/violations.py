"""Traffic violation detection (red light and footpath encroachment)."""

from __future__ import annotations

import logging
import time
from datetime import datetime, timezone
from pathlib import Path

from shapely.geometry import Point, Polygon
from shapely.prepared import prep

logger = logging.getLogger("traffic.violations")


class ViolationDetector:
    def __init__(self, config: dict, snapshot_dir: str | Path = "data/violations"):
        self.config = config
        self.snapshot_dir = Path(snapshot_dir)
        stopline = config.get("stopline", {})
        self.stopline_enabled = bool(stopline.get("enabled", True))
        self.stopline_y = float(stopline.get("y", 0.72))
        self.stopline_lane = stopline.get("lane", "south")
        # Optional per-approach calibration: {"north": 0.61, "east": 0.55, ...}
        self.stopline_by_lane = {
            str(lane): float(value) for lane, value in (stopline.get("y_by_lane") or {}).items()
        }
        violations = config.get("violations", {})
        self.red_light_enabled = bool(violations.get("red_light", True))
        self.footpath_enabled = bool(violations.get("footpath", True))
        self.cooldown = float(violations.get("cooldown_seconds", 8))
        self.min_confidence = float(violations.get("min_confidence", 0.4))
        self._last_seen: dict[str, float] = {}
        self._poly_cache: dict[tuple[str, int, int], object | None] = {}

    def _to_pixels(self, value: float, height: int) -> float:
        return value * height if 0 <= value <= 1 else value

    def _line_y(self, height: int, lane: str | None = None) -> float:
        value = self.stopline_by_lane.get(lane, self.stopline_y) if lane else self.stopline_y
        return self._to_pixels(value, height)

    def _cooldown_ok(self, key: str, now: float) -> bool:
        last = self._last_seen.get(key, 0.0)
        if now - last < self.cooldown:
            return False
        self._last_seen[key] = now
        return True

    def _snapshot_path(self, track_id: int, violation_type: str = "") -> Path:
        ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        suffix = f"_{violation_type.lower()}" if violation_type else ""
        return self.snapshot_dir / f"violation_{ts}_{track_id}{suffix}.jpg"

    @staticmethod
    def write_snapshot(path: str | Path, frame) -> bool:
        try:
            import cv2

            target = Path(path)
            target.parent.mkdir(parents=True, exist_ok=True)
            return bool(cv2.imwrite(str(target), frame))
        except Exception as exc:  # pragma: no cover - disk/permission issues
            logger.warning("could not save violation snapshot: %s", exc)
            return False

    def _save_snapshot(self, frame, track_id: int, violation_type: str = "") -> str | None:
        path = self._snapshot_path(track_id, violation_type)
        if self.write_snapshot(path, frame):
            return str(path)
        return None

    # ------------------------------------------------------------------
    def analyze(
        self,
        frame,
        tracks: list,
        signal_states: dict[str, str] | None = None,
        *,
        lane_for_point=None,
        now: float | None = None,
        defer_snapshots: bool = False,
        capture_snapshots: bool = True,
    ) -> dict:
        now = time.monotonic() if now is None else now
        height, width = frame.shape[:2]
        signal_states = signal_states or {}
        red_light: list[dict] = []
        footpath: list[dict] = []
        pending_snapshots: list[tuple[str, object]] = []
        frame_copy = None

        def _prepare_snapshot(track_id: int, violation_type: str) -> str | None:
            nonlocal frame_copy
            if not defer_snapshots:
                return self._save_snapshot(frame, track_id, violation_type)
            path = str(self._snapshot_path(track_id, violation_type))
            if capture_snapshots:
                if frame_copy is None:
                    frame_copy = frame.copy()
                pending_snapshots.append((path, frame_copy))
            return path

        footpath_polys: list[tuple[str, object]] = []
        if self.footpath_enabled:
            regions = self.config.get("footpath_regions", {}) or {}
            for region_name, region in regions.items():
                poly = self._prepared_polygon(region_name, region, width, height)
                if poly is not None:
                    footpath_polys.append((region_name, poly))

        for track in tracks:
            if track.confidence < self.min_confidence:
                continue
            prev = track.previous_centroid()
            current = track.centroid
            mapped_lane = lane_for_point(current) if lane_for_point else None
            lane = mapped_lane or self.stopline_lane
            line_y = self._line_y(height, lane)

            if self.red_light_enabled and prev is not None and (mapped_lane or lane_for_point is None):
                crossed = prev[1] < line_y <= current[1]
                if crossed and signal_states.get(lane) == "RED":
                    key = f"red:{track.track_id}"
                    if key not in track.flagged and self._cooldown_ok(key, now):
                        track.flagged.add(key)
                        red_light.append(
                            {
                                "track_id": track.track_id,
                                "lane_id": lane,
                                "type": "RED_LIGHT",
                                "vehicle_class": track.name,
                                "confidence": round(track.confidence, 4),
                                "bbox": track.bbox,
                                "snapshot": _prepare_snapshot(track.track_id, "red_light"),
                            }
                        )

            if footpath_polys:
                point = Point(*current)
                for region_name, poly in footpath_polys:
                    if poly.contains(point):
                        key = f"foot:{track.track_id}:{region_name}"
                        if key not in track.flagged and self._cooldown_ok(key, now):
                            track.flagged.add(key)
                            footpath.append(
                                {
                                    "track_id": track.track_id,
                                    "lane_id": region_name,
                                    "type": "FOOTPATH",
                                    "vehicle_class": track.name,
                                    "confidence": round(track.confidence, 4),
                                    "bbox": track.bbox,
                                    "snapshot": _prepare_snapshot(track.track_id, "footpath"),
                                }
                            )

        result = {
            "timestamp": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "total_violations": len(red_light) + len(footpath),
            "red_light_violations": red_light,
            "footpath_violations": footpath,
            "helmet_violations": [],
            "counts": {"red_light": len(red_light), "footpath": len(footpath), "helmet": 0},
        }
        if defer_snapshots:
            result["pending_snapshots"] = pending_snapshots
        return result

    def _prepared_polygon(self, region_name: str, region, width: int, height: int):
        key = (region_name, width, height)
        if key in self._poly_cache:
            return self._poly_cache[key]
        poly = self._polygon(region, width, height)
        prepared = prep(poly) if poly is not None else None
        self._poly_cache[key] = prepared
        return prepared

    def _polygon(self, region, width: int, height: int):
        if not region or len(region) < 3:
            return None

        normalized = all(0 <= float(v) <= 1 for point in region for v in point)
        points = (
            [(float(x) * width, float(y) * height) for x, y in region]
            if normalized
            else [(float(x), float(y)) for x, y in region]
        )
        return Polygon(points)

    # ------------------------------------------------------------------
    def draw_violations(self, frame, violations: dict):
        import cv2

        if self.stopline_enabled:
            lines = self.stopline_by_lane or {self.stopline_lane: self.stopline_y}
            for lane, _ in lines.items():
                y = int(self._line_y(frame.shape[0], lane))
                cv2.line(frame, (0, y), (frame.shape[1], y), (0, 200, 255), 2)
                cv2.putText(
                    frame,
                    f"STOP LINE ({lane.upper()})",
                    (10, max(16, y - 8)),
                    cv2.FONT_HERSHEY_SIMPLEX,
                    0.5,
                    (0, 200, 255),
                    1,
                    cv2.LINE_AA,
                )

        for key, color, label in (
            ("red_light_violations", (0, 140, 255), "RED LIGHT"),
            ("footpath_violations", (0, 0, 255), "FOOTPATH"),
        ):
            for item in violations.get(key, []):
                x1, y1, x2, y2 = item.get("bbox", [0, 0, 0, 0])
                cv2.rectangle(frame, (x1, y1), (x2, y2), color, 3)
                cv2.putText(
                    frame,
                    f"{label} #{item.get('track_id', '?')}",
                    (x1, max(18, y1 - 8)),
                    cv2.FONT_HERSHEY_SIMPLEX,
                    0.55,
                    color,
                    2,
                    cv2.LINE_AA,
                )
        return frame
