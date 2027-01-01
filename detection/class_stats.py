"""Vehicle class breakdown and Passenger Car Unit (PCU) traffic load calculator.

Converts raw object-detector outputs into standardized traffic engineering
metrics: per-class counts, per-lane breakdowns, heavy-vehicle share
(bus + truck percentage), and Passenger Car Unit (PCU) equivalents, with a
bounded rolling-window aggregator for dashboard telemetry.
"""

from __future__ import annotations

import math
import threading
from collections import deque
from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import Any

DEFAULT_PCU_WEIGHTS: dict[str, float] = {
    "bicycle": 0.5,
    "motorcycle": 0.5,
    "car": 1.0,
    "bus": 2.5,
    "truck": 3.0,
}

DEFAULT_UNKNOWN_PCU_WEIGHT: float = 1.0
HEAVY_VEHICLE_CLASSES: frozenset[str] = frozenset({"bus", "truck"})


def _normalize_class_name(value: Any) -> str:
    if value is None:
        return "unknown"
    text = str(value).strip().lower()
    return text if text else "unknown"


def _extract_class_name(detection: Any) -> str:
    """Extract a normalized vehicle class name from a detection payload."""
    if isinstance(detection, str):
        return _normalize_class_name(detection)
    if isinstance(detection, Mapping):
        for key in ("name", "class_name", "class"):
            if key in detection and detection[key] is not None:
                return _normalize_class_name(detection[key])
        return "unknown"
    for attr in ("name", "class_name"):
        val = getattr(detection, attr, None)
        if val is not None:
            return _normalize_class_name(val)
    return "unknown"


def _extract_inline_lane(detection: Any) -> str | None:
    lane = None
    if isinstance(detection, Mapping):
        lane = detection.get("lane")
    else:
        lane = getattr(detection, "lane", None)
    if lane is None:
        return None
    text = str(lane).strip()
    return text if text else None


def _validate_weight(name: str, value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"PCU weight for {name!r} must be a finite non-negative number")
    weight = float(value)
    if not math.isfinite(weight) or weight < 0.0:
        raise ValueError(f"PCU weight for {name!r} must be a finite non-negative number")
    return weight


def _round_pcu(value: float) -> float:
    return round(float(value), 4)


def _round_pct(heavy: int, total: int) -> float:
    if total <= 0:
        return 0.0
    return round((heavy / total) * 100.0, 2)


class ClassBreakdownAggregator:
    """Computes per-frame and rolling vehicle class and PCU traffic load stats."""

    def __init__(
        self,
        pcu_weights: Mapping[str, float] | None = None,
        *,
        window_size: int = 30,
        unknown_weight: float = DEFAULT_UNKNOWN_PCU_WEIGHT,
        heavy_classes: Iterable[str] | None = None,
    ) -> None:
        if isinstance(window_size, bool) or not isinstance(window_size, int) or window_size < 1:
            raise ValueError("window_size must be a positive integer")

        self._window_size = window_size
        self._unknown_weight = _validate_weight("unknown", unknown_weight)

        merged_weights = dict(DEFAULT_PCU_WEIGHTS)
        if pcu_weights is not None:
            if not isinstance(pcu_weights, Mapping):
                raise TypeError("pcu_weights must be a mapping of vehicle class names to floats")
            for raw_name, raw_weight in pcu_weights.items():
                cls_name = _normalize_class_name(raw_name)
                merged_weights[cls_name] = _validate_weight(cls_name, raw_weight)
        self._pcu_weights: dict[str, float] = merged_weights

        if heavy_classes is None:
            self._heavy_classes = HEAVY_VEHICLE_CLASSES
        else:
            self._heavy_classes = frozenset(_normalize_class_name(c) for c in heavy_classes)

        self._lock = threading.Lock()
        self._history: deque[dict[str, Any]] = deque(maxlen=self._window_size)

    @classmethod
    def from_config(cls, config: Mapping[str, Any] | None) -> ClassBreakdownAggregator:
        """Build an aggregator from a system config mapping."""
        if not config:
            return cls()
        section = config.get("class_stats") if isinstance(config.get("class_stats"), Mapping) else config
        weights = section.get("pcu_weights")
        window_size = section.get("window_size", 30)
        unknown_weight = section.get("unknown_weight", DEFAULT_UNKNOWN_PCU_WEIGHT)
        heavy_classes = section.get("heavy_classes")
        return cls(
            pcu_weights=weights,
            window_size=window_size,
            unknown_weight=unknown_weight,
            heavy_classes=heavy_classes,
        )

    @property
    def pcu_weights(self) -> dict[str, float]:
        """Return a copy of the active PCU weight table."""
        return dict(self._pcu_weights)

    @property
    def unknown_weight(self) -> float:
        return self._unknown_weight

    @property
    def window_size(self) -> int:
        return self._window_size

    def weight_for(self, vehicle_class: str) -> float:
        """Return the PCU weight for ``vehicle_class``, or the unknown fallback."""
        cls_name = _normalize_class_name(vehicle_class)
        return self._pcu_weights.get(cls_name, self._unknown_weight)

    # ------------------------------------------------------------------
    def _build_group_stats(self, class_names: Sequence[str]) -> dict[str, Any]:
        counts: dict[str, int] = {}
        total_pcu = 0.0
        heavy_count = 0

        for cls_name in class_names:
            counts[cls_name] = counts.get(cls_name, 0) + 1
            total_pcu += self._pcu_weights.get(cls_name, self._unknown_weight)
            if cls_name in self._heavy_classes:
                heavy_count += 1

        total_vehicles = len(class_names)
        return {
            "total_vehicles": int(total_vehicles),
            "class_counts": {k: int(counts[k]) for k in sorted(counts)},
            "pcu": _round_pcu(total_pcu),
            "heavy_vehicle_count": int(heavy_count),
            "heavy_vehicle_share_pct": _round_pct(heavy_count, total_vehicles),
        }

    def _resolve_lane_groups(
        self,
        detections: list[Any],
        class_names: list[str],
        lane_assignments: Any,
    ) -> dict[str, list[str]]:
        lane_groups: dict[str, list[str]] = {}

        if lane_assignments is None:
            for det, cls_name in zip(detections, class_names):
                lane = _extract_inline_lane(det)
                if lane is not None:
                    lane_groups.setdefault(lane, []).append(cls_name)
            return lane_groups

        if callable(lane_assignments):
            for det, cls_name in zip(detections, class_names):
                lane = lane_assignments(det)
                if lane is not None:
                    lane_key = str(lane).strip()
                    if lane_key:
                        lane_groups.setdefault(lane_key, []).append(cls_name)
            return lane_groups

        if isinstance(lane_assignments, Mapping):
            if not lane_assignments:
                return lane_groups
            keys = list(lane_assignments.keys())
            if all(isinstance(k, int) and not isinstance(k, bool) for k in keys):
                for idx, cls_name in enumerate(class_names):
                    lane = lane_assignments.get(idx)
                    if lane is not None:
                        lane_key = str(lane).strip()
                        if lane_key:
                            lane_groups.setdefault(lane_key, []).append(cls_name)
                return lane_groups

            for raw_lane, items in lane_assignments.items():
                lane_key = str(raw_lane).strip()
                if not lane_key:
                    continue
                lane_list = lane_groups.setdefault(lane_key, [])
                if items is None:
                    continue
                if isinstance(items, (str, bytes)) or not isinstance(items, Iterable):
                    raise TypeError(f"lane_assignments[{raw_lane!r}] must be an iterable of indices or detections")
                item_list = list(items)
                if not item_list:
                    continue
                if all(isinstance(item, int) and not isinstance(item, bool) for item in item_list):
                    for idx in item_list:
                        if idx < 0 or idx >= len(class_names):
                            raise IndexError(f"detection index {idx} out of range for lane {lane_key!r}")
                        lane_list.append(class_names[idx])
                else:
                    for item in item_list:
                        lane_list.append(_extract_class_name(item))
            return lane_groups

        if isinstance(lane_assignments, Sequence) and not isinstance(lane_assignments, (str, bytes)):
            if len(lane_assignments) != len(detections):
                raise ValueError(
                    f"lane_assignments length ({len(lane_assignments)}) must match detections length ({len(detections)})"
                )
            for lane, cls_name in zip(lane_assignments, class_names):
                if lane is not None:
                    lane_key = str(lane).strip()
                    if lane_key:
                        lane_groups.setdefault(lane_key, []).append(cls_name)
            return lane_groups

        raise TypeError("lane_assignments must be None, a sequence, a mapping, or a callable")

    def summarize_frame(
        self,
        detections: Iterable[Any] | None,
        lane_assignments: (
            Sequence[str | None]
            | Mapping[int, str | None]
            | Mapping[str, Iterable[Any]]
            | Callable[[Any], str | None]
            | None
        ) = None,
    ) -> dict[str, Any]:
        """Summarize vehicle classes, heavy-vehicle share, and PCU load for one frame."""
        det_list = list(detections) if detections is not None else []
        class_names = [_extract_class_name(det) for det in det_list]

        overall = self._build_group_stats(class_names)
        lane_groups = self._resolve_lane_groups(det_list, class_names, lane_assignments)

        per_lane: dict[str, dict[str, Any]] = {}
        lane_pcu: dict[str, float] = {}
        for lane in sorted(lane_groups):
            stats = self._build_group_stats(lane_groups[lane])
            per_lane[lane] = stats
            lane_pcu[lane] = stats["pcu"]

        return {
            "total_vehicles": overall["total_vehicles"],
            "class_counts": overall["class_counts"],
            "total_pcu": overall["pcu"],
            "heavy_vehicle_count": overall["heavy_vehicle_count"],
            "heavy_vehicle_share_pct": overall["heavy_vehicle_share_pct"],
            "per_lane": per_lane,
            "lane_pcu": lane_pcu,
        }

    # ------------------------------------------------------------------
    def record_frame(
        self,
        detections: Iterable[Any] | None,
        lane_assignments: (
            Sequence[str | None]
            | Mapping[int, str | None]
            | Mapping[str, Iterable[Any]]
            | Callable[[Any], str | None]
            | None
        ) = None,
    ) -> dict[str, Any]:
        """Summarize a frame, append it to the rolling window, and return the summary."""
        summary = self.summarize_frame(detections, lane_assignments=lane_assignments)
        with self._lock:
            self._history.append(summary)
        return summary

    def reset(self) -> None:
        """Clear all recorded frames from the rolling window."""
        with self._lock:
            self._history.clear()

    def rolling_summary(self) -> dict[str, Any]:
        """Aggregate telemetry metrics across all frames currently in the rolling window."""
        with self._lock:
            frames = list(self._history)

        frame_count = len(frames)
        if frame_count == 0:
            return {
                "window_size": int(self._window_size),
                "frames_recorded": 0,
                "total_vehicles": 0,
                "avg_vehicles_per_frame": 0.0,
                "class_counts": {},
                "avg_class_counts": {},
                "total_pcu": 0.0,
                "avg_pcu": 0.0,
                "peak_pcu": 0.0,
                "heavy_vehicle_count": 0,
                "heavy_vehicle_share_pct": 0.0,
                "per_lane": {},
                "lane_avg_pcu": {},
            }

        total_vehicles = 0
        total_pcu = 0.0
        peak_pcu = 0.0
        heavy_count = 0
        class_counts: dict[str, int] = {}

        lane_vehicles: dict[str, int] = {}
        lane_pcu_sum: dict[str, float] = {}
        lane_peak_pcu: dict[str, float] = {}
        lane_heavy: dict[str, int] = {}
        lane_classes: dict[str, dict[str, int]] = {}

        for frame in frames:
            total_vehicles += frame["total_vehicles"]
            frame_pcu = float(frame["total_pcu"])
            total_pcu += frame_pcu
            if frame_pcu > peak_pcu:
                peak_pcu = frame_pcu
            heavy_count += frame["heavy_vehicle_count"]

            for cls_name, count in frame["class_counts"].items():
                class_counts[cls_name] = class_counts.get(cls_name, 0) + count

            for lane, info in frame["per_lane"].items():
                lane_vehicles[lane] = lane_vehicles.get(lane, 0) + info["total_vehicles"]
                l_pcu = float(info["pcu"])
                lane_pcu_sum[lane] = lane_pcu_sum.get(lane, 0.0) + l_pcu
                if l_pcu > lane_peak_pcu.get(lane, 0.0):
                    lane_peak_pcu[lane] = l_pcu
                lane_heavy[lane] = lane_heavy.get(lane, 0) + info["heavy_vehicle_count"]
                cls_map = lane_classes.setdefault(lane, {})
                for cls_name, count in info["class_counts"].items():
                    cls_map[cls_name] = cls_map.get(cls_name, 0) + count

        sorted_classes = {k: int(class_counts[k]) for k in sorted(class_counts)}
        avg_classes = {k: round(v / frame_count, 4) for k, v in sorted_classes.items()}

        per_lane: dict[str, dict[str, Any]] = {}
        lane_avg_pcu: dict[str, float] = {}
        for lane in sorted(lane_vehicles):
            l_total = lane_vehicles[lane]
            l_pcu_total = lane_pcu_sum[lane]
            l_avg_pcu = _round_pcu(l_pcu_total / frame_count)
            l_heavy = lane_heavy[lane]
            l_cls = lane_classes.get(lane, {})
            per_lane[lane] = {
                "total_vehicles": int(l_total),
                "avg_vehicles_per_frame": round(l_total / frame_count, 4),
                "class_counts": {k: int(l_cls[k]) for k in sorted(l_cls)},
                "total_pcu": _round_pcu(l_pcu_total),
                "avg_pcu": l_avg_pcu,
                "peak_pcu": _round_pcu(lane_peak_pcu.get(lane, 0.0)),
                "heavy_vehicle_count": int(l_heavy),
                "heavy_vehicle_share_pct": _round_pct(l_heavy, l_total),
            }
            lane_avg_pcu[lane] = l_avg_pcu

        return {
            "window_size": int(self._window_size),
            "frames_recorded": int(frame_count),
            "total_vehicles": int(total_vehicles),
            "avg_vehicles_per_frame": round(total_vehicles / frame_count, 4),
            "class_counts": sorted_classes,
            "avg_class_counts": avg_classes,
            "total_pcu": _round_pcu(total_pcu),
            "avg_pcu": _round_pcu(total_pcu / frame_count),
            "peak_pcu": _round_pcu(peak_pcu),
            "heavy_vehicle_count": int(heavy_count),
            "heavy_vehicle_share_pct": _round_pct(heavy_count, total_vehicles),
            "per_lane": per_lane,
            "lane_avg_pcu": lane_avg_pcu,
        }
