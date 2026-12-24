"""Standalone, stdlib-only multi-camera fleet health aggregator.

Tracks frame telemetry and error streaks across cameras grouped by
intersection, computes per-camera health reports, and aggregates a
JSON-serializable fleet summary.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
import math
import threading
import time
from typing import Any


def _is_valid_number(value: Any) -> bool:
    """Return True if *value* is a finite int/float (excluding bool)."""
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _validate_non_empty_str(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must be a non-empty string")
    return value


@dataclass(frozen=True)
class CameraHealthThresholds:
    """Thresholds governing camera health state transitions."""

    stale_seconds: float = 10.0
    offline_seconds: float = 30.0
    min_fps: float = 5.0
    max_consecutive_errors: int = 5

    def __post_init__(self) -> None:
        if not _is_valid_number(self.stale_seconds) or self.stale_seconds <= 0.0:
            raise ValueError("stale_seconds must be a finite number greater than 0")
        if not _is_valid_number(self.offline_seconds) or self.offline_seconds <= self.stale_seconds:
            raise ValueError("offline_seconds must be a finite number greater than stale_seconds")
        if not _is_valid_number(self.min_fps) or self.min_fps < 0.0:
            raise ValueError("min_fps must be a finite number greater than or equal to 0")
        if (
            isinstance(self.max_consecutive_errors, bool)
            or not isinstance(self.max_consecutive_errors, int)
            or self.max_consecutive_errors < 1
        ):
            raise ValueError("max_consecutive_errors must be an integer >= 1")


class CameraStatus(str, Enum):
    """Health status of a single camera."""

    ONLINE = "online"
    DEGRADED = "degraded"
    OFFLINE = "offline"
    UNKNOWN = "unknown"


@dataclass
class _CameraState:
    camera_id: str
    intersection_id: str
    last_frame_at: float | None = None
    last_error_at: float | None = None
    last_error: str | None = None
    fps: float | None = None
    last_frame_black: bool = False
    last_frame_frozen: bool = False
    frame_count: int = 0
    error_count: int = 0
    consecutive_errors: int = 0
    black_frame_count: int = 0
    frozen_frame_count: int = 0


def _compute_group_status(counts: dict[str, int], total: int) -> str:
    """Compute fleet/intersection status: 'healthy', 'degraded', or 'critical'."""
    if total == 0:
        return "critical"
    online = counts[CameraStatus.ONLINE.value]
    degraded = counts[CameraStatus.DEGRADED.value]
    offline = counts[CameraStatus.OFFLINE.value]
    if online == total:
        return "healthy"
    if (online == 0 and degraded == 0) or (offline * 2 >= total):
        return "critical"
    return "degraded"


def _compute_availability_pct(counts: dict[str, int], total: int) -> float:
    """Compute percentage of cameras that are currently operational (ONLINE or DEGRADED)."""
    if total == 0:
        return 0.0
    operational = counts[CameraStatus.ONLINE.value] + counts[CameraStatus.DEGRADED.value]
    return round((operational / total) * 100.0, 2)


class MultiCameraHealthAggregator:
    """Thread-safe health tracker for a multi-camera, multi-intersection fleet."""

    def __init__(self, thresholds: CameraHealthThresholds | None = None) -> None:
        if thresholds is not None and not isinstance(thresholds, CameraHealthThresholds):
            raise TypeError("thresholds must be a CameraHealthThresholds instance or None")
        self._thresholds = thresholds if thresholds is not None else CameraHealthThresholds()
        self._lock = threading.RLock()
        self._cameras: dict[str, _CameraState] = {}

    @property
    def thresholds(self) -> CameraHealthThresholds:
        return self._thresholds

    @staticmethod
    def _resolve_now(now: float | None) -> float:
        if now is None:
            return time.monotonic()
        if not _is_valid_number(now):
            raise ValueError("now must be a finite number")
        return float(now)

    def register_camera(self, camera_id: str, *, intersection_id: str = "default") -> None:
        """Register a camera under an intersection (idempotent; updates intersection_id if present)."""
        cam_id = _validate_non_empty_str(camera_id, "camera_id")
        inter_id = _validate_non_empty_str(intersection_id, "intersection_id")
        with self._lock:
            existing = self._cameras.get(cam_id)
            if existing is not None:
                existing.intersection_id = inter_id
            else:
                self._cameras[cam_id] = _CameraState(camera_id=cam_id, intersection_id=inter_id)

    def record_frame(
        self,
        camera_id: str,
        *,
        fps: float,
        black_frame: bool = False,
        frozen: bool = False,
        now: float | None = None,
    ) -> None:
        """Record a received frame observation for *camera_id*.

        A valid frame (``black_frame=False`` and ``frozen=False``) resets any
        active ``consecutive_errors`` streak.
        """
        cam_id = _validate_non_empty_str(camera_id, "camera_id")
        if not _is_valid_number(fps) or fps < 0.0:
            raise ValueError("fps must be a finite number greater than or equal to 0")
        ts = self._resolve_now(now)
        is_black = bool(black_frame)
        is_frozen = bool(frozen)

        with self._lock:
            state = self._cameras.get(cam_id)
            if state is None:
                state = _CameraState(camera_id=cam_id, intersection_id="default")
                self._cameras[cam_id] = state

            state.frame_count += 1
            if is_black:
                state.black_frame_count += 1
            if is_frozen:
                state.frozen_frame_count += 1

            if state.last_frame_at is None or ts >= state.last_frame_at:
                state.last_frame_at = ts
                state.fps = float(fps)
                state.last_frame_black = is_black
                state.last_frame_frozen = is_frozen

            if not is_black and not is_frozen:
                state.consecutive_errors = 0

    def record_error(
        self,
        camera_id: str,
        error_message: str,
        *,
        now: float | None = None,
    ) -> None:
        """Record a camera capture/decoding error for *camera_id*."""
        cam_id = _validate_non_empty_str(camera_id, "camera_id")
        ts = self._resolve_now(now)
        message = str(error_message)

        with self._lock:
            state = self._cameras.get(cam_id)
            if state is None:
                state = _CameraState(camera_id=cam_id, intersection_id="default")
                self._cameras[cam_id] = state

            state.error_count += 1
            state.consecutive_errors += 1
            state.last_error = message
            state.last_error_at = ts

    def _build_camera_report(self, state: _CameraState, ts: float) -> dict[str, Any]:
        thresholds = self._thresholds
        reasons: list[str] = []

        if state.last_frame_at is None:
            age_seconds: float | None = None
            reasons.append("no_frames_received")
            if state.consecutive_errors >= thresholds.max_consecutive_errors:
                reasons.append("max_consecutive_errors")
                status = CameraStatus.OFFLINE
            elif state.consecutive_errors > 0:
                reasons.append("error_streak")
                status = CameraStatus.DEGRADED
            else:
                status = CameraStatus.UNKNOWN
        else:
            age_seconds = max(0.0, round(ts - state.last_frame_at, 6))
            offline_triggered = False
            degraded_triggered = False

            if age_seconds >= thresholds.offline_seconds:
                reasons.append("frame_timeout")
                offline_triggered = True
            elif age_seconds >= thresholds.stale_seconds:
                reasons.append("stale_frame")
                degraded_triggered = True

            if state.consecutive_errors >= thresholds.max_consecutive_errors:
                reasons.append("max_consecutive_errors")
                offline_triggered = True
            elif state.consecutive_errors > 0:
                reasons.append("error_streak")
                degraded_triggered = True

            if state.fps is not None and state.fps < thresholds.min_fps:
                reasons.append("low_fps")
                degraded_triggered = True

            if state.last_frame_black:
                reasons.append("black_frame")
                degraded_triggered = True

            if state.last_frame_frozen:
                reasons.append("frozen_frame")
                degraded_triggered = True

            if offline_triggered:
                status = CameraStatus.OFFLINE
            elif degraded_triggered:
                status = CameraStatus.DEGRADED
            else:
                status = CameraStatus.ONLINE

        return {
            "camera_id": state.camera_id,
            "intersection_id": state.intersection_id,
            "status": status.value,
            "age_seconds": age_seconds,
            "fps": state.fps,
            "consecutive_errors": state.consecutive_errors,
            "black_frame_count": state.black_frame_count,
            "frozen_frame_count": state.frozen_frame_count,
            "frame_count": state.frame_count,
            "error_count": state.error_count,
            "last_error": state.last_error,
            "reasons": reasons,
        }

    def camera_report(self, camera_id: str, *, now: float | None = None) -> dict[str, Any]:
        """Return a JSON-serializable health report for a single registered camera."""
        cam_id = _validate_non_empty_str(camera_id, "camera_id")
        ts = self._resolve_now(now)
        with self._lock:
            state = self._cameras.get(cam_id)
            if state is None:
                raise KeyError(f"Camera {cam_id!r} is not registered")
            return self._build_camera_report(state, ts)

    def fleet_summary(self, *, now: float | None = None) -> dict[str, Any]:
        """Return a JSON-serializable health summary for the entire camera fleet."""
        ts = self._resolve_now(now)
        with self._lock:
            reports = [
                self._build_camera_report(self._cameras[cam_id], ts)
                for cam_id in sorted(self._cameras)
            ]

        fleet_counts = {status.value: 0 for status in CameraStatus}
        grouped: dict[str, list[dict[str, Any]]] = {}

        for report in reports:
            fleet_counts[report["status"]] += 1
            grouped.setdefault(report["intersection_id"], []).append(report)

        intersections: dict[str, dict[str, Any]] = {}
        for intersection_id in sorted(grouped):
            group_reports = grouped[intersection_id]
            group_counts = {status.value: 0 for status in CameraStatus}
            for report in group_reports:
                group_counts[report["status"]] += 1
            group_total = len(group_reports)
            intersections[intersection_id] = {
                "status": _compute_group_status(group_counts, group_total),
                "total_cameras": group_total,
                "counts_by_status": group_counts,
                "availability_pct": _compute_availability_pct(group_counts, group_total),
                "camera_ids": [report["camera_id"] for report in group_reports],
            }

        total = len(reports)
        return {
            "status": _compute_group_status(fleet_counts, total),
            "timestamp": ts,
            "total_cameras": total,
            "counts_by_status": fleet_counts,
            "availability_pct": _compute_availability_pct(fleet_counts, total),
            "intersections": intersections,
            "cameras": reports,
        }


__all__ = [
    "CameraHealthThresholds",
    "CameraStatus",
    "MultiCameraHealthAggregator",
]
