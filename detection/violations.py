"""Traffic violation detection (red light and footpath encroachment)."""

from __future__ import annotations

import logging
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from shapely.geometry import Point, Polygon
from shapely.prepared import prep

from core.config import active_stoplines, parse_stopline_config, stopline_y_to_pixels

logger = logging.getLogger("traffic.violations")


class ViolationDetector:
    def __init__(self, config: dict, snapshot_dir: str | Path = "data/violations"):
        self.config = config
        self.snapshot_dir = Path(snapshot_dir)
        (
            self.stopline_enabled,
            self.stopline_y,
            self.stopline_lane,
            self.stopline_by_lane,
        ) = parse_stopline_config(config, default_y=0.72)
        violations = config.get("violations", {})
        self.red_light_enabled = bool(violations.get("red_light", True))
        self.footpath_enabled = bool(violations.get("footpath", True))
        self.cooldown = float(violations.get("cooldown_seconds", 8))
        self.min_confidence = float(violations.get("min_confidence", 0.4))
        self._last_seen: dict[str, float] = {}
        self._poly_cache: dict[tuple[str, int, int], Any] = {}

    def _to_pixels(self, value: float, height: int) -> float:
        return stopline_y_to_pixels(value, height)

    def _line_y(self, height: int, lane: str | None = None) -> float:
        value = (
            self.stopline_by_lane.get(lane, self.stopline_y)
            if lane
            else self.stopline_y
        )
        return self._to_pixels(value, height)

    def _prune_expired(self, now: float) -> None:
        while self._last_seen:
            oldest_key, oldest_ts = next(iter(self._last_seen.items()))
            if now - oldest_ts < self.cooldown:
                break
            del self._last_seen[oldest_key]

    def _cooldown_ok(self, key: str, now: float) -> bool:
        self._prune_expired(now)
        last = self._last_seen.get(key)
        if last is not None and now - last < self.cooldown:
            return False
        if key in self._last_seen:
            del self._last_seen[key]
        self._last_seen[key] = now
        return True

    def _save_snapshot(self, frame, track_id: int) -> str | None:
        try:
            import cv2

            self.snapshot_dir.mkdir(parents=True, exist_ok=True)
            name = f"violation_{datetime.now(UTC).strftime('%Y%m%d_%H%M%S')}_{track_id}.jpg"
            path = self.snapshot_dir / name
            cv2.imwrite(str(path), frame)
            return str(path)
        except Exception as exc:  # pragma: no cover - disk/permission issues
            logger.warning("could not save violation snapshot: %s", exc)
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
    ) -> dict:
        now = time.monotonic() if now is None else now
        if self._last_seen:
            self._prune_expired(now)
        height, width = frame.shape[:2]
        signal_states = signal_states or {}
        red_light: list[dict] = []
        footpath: list[dict] = []

        footpath_polys: list[tuple[str, Any]] = []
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

            if (
                self.red_light_enabled
                and prev is not None
                and (mapped_lane or lane_for_point is None)
            ):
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
                                "snapshot": self._save_snapshot(frame, track.track_id),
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
                                    "snapshot": self._save_snapshot(
                                        frame, track.track_id
                                    ),
                                }
                            )

        return {
            "timestamp": datetime.now(UTC).isoformat(timespec="seconds"),
            "total_violations": len(red_light) + len(footpath),
            "red_light_violations": red_light,
            "footpath_violations": footpath,
            "helmet_violations": [],
            "counts": {
                "red_light": len(red_light),
                "footpath": len(footpath),
                "helmet": 0,
            },
        }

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
            lines = active_stoplines(
                self.stopline_by_lane, self.stopline_lane, self.stopline_y
            )
            for lane in lines:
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
