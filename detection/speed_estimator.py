"""Per-track vehicle speed and lane dwell-time estimator.

Estimates smoothed vehicle speeds (km/h) from per-track pixel center
displacements, accumulates lane dwell time (seconds), flags stationary
vehicles for queue/spillback detection, and aggregates per-lane summaries.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Callable, Iterable


@dataclass
class SpeedCalibration:
    """Calibration and smoothing parameters for speed and dwell estimation."""

    pixels_per_meter: float = 12.0
    min_dt: float = 0.05
    max_speed_kmh: float = 160.0
    stationary_threshold_kmh: float = 3.0
    smoothing_alpha: float = 0.4

    def __post_init__(self) -> None:
        if not (math.isfinite(self.pixels_per_meter) and self.pixels_per_meter > 0.0):
            raise ValueError("pixels_per_meter must be a finite positive number")
        if not (math.isfinite(self.min_dt) and self.min_dt > 0.0):
            raise ValueError("min_dt must be a finite positive number")
        if not (math.isfinite(self.max_speed_kmh) and self.max_speed_kmh > 0.0):
            raise ValueError("max_speed_kmh must be a finite positive number")
        if not (math.isfinite(self.stationary_threshold_kmh) and self.stationary_threshold_kmh >= 0.0):
            raise ValueError("stationary_threshold_kmh must be a finite non-negative number")
        if not (math.isfinite(self.smoothing_alpha) and 0.0 < self.smoothing_alpha <= 1.0):
            raise ValueError("smoothing_alpha must be in (0, 1]")


@dataclass
class TrackMotionState:
    """Per-track motion, speed, and lane dwell-time state."""

    track_id: int
    last_center: tuple[float, float]
    first_seen: float
    last_seen: float
    lane: str | None = None
    speed_kmh: float = 0.0
    raw_speed_kmh: float = 0.0
    dwell_seconds: float = 0.0
    stationary: bool = False
    samples: int = 1
    speed_samples: int = 0
    _speed_anchor_center: tuple[float, float] = field(repr=False, default=(0.0, 0.0))
    _speed_anchor_time: float = field(repr=False, default=0.0)


class SpeedAndDwellEstimator:
    """Tracks per-vehicle speed (km/h), lane dwell time, and stationary flags."""

    def __init__(self, calibration: SpeedCalibration | None = None) -> None:
        self.calibration = calibration if calibration is not None else SpeedCalibration()
        self._tracks: dict[int, TrackMotionState] = {}

    @property
    def tracks(self) -> dict[int, TrackMotionState]:
        """Shallow copy of active per-track motion states."""
        return dict(self._tracks)

    def get_track(self, track_id: int) -> TrackMotionState | None:
        """Return the current motion state for ``track_id``, or ``None``."""
        return self._tracks.get(track_id)

    def update(
        self,
        track_id: int,
        center: tuple[float, float],
        now: float,
        lane: str | None = None,
    ) -> TrackMotionState:
        """Update motion state for a single track observation.

        Args:
            track_id: Unique identifier of the tracked vehicle.
            center: ``(x, y)`` center coordinate in pixels.
            now: Monotonic/epoch timestamp in seconds.
            lane: Optional lane identifier for dwell-time and lane summaries.

        Returns:
            The updated ``TrackMotionState`` for ``track_id``.
        """
        cx, cy = float(center[0]), float(center[1])
        ts = float(now)

        state = self._tracks.get(track_id)
        if state is None:
            state = TrackMotionState(
                track_id=track_id,
                last_center=(cx, cy),
                first_seen=ts,
                last_seen=ts,
                lane=lane,
                _speed_anchor_center=(cx, cy),
                _speed_anchor_time=ts,
            )
            self._tracks[track_id] = state
            return state

        dt = ts - state.last_seen
        if dt <= 0.0:
            return state

        if lane is not None and lane == state.lane:
            state.dwell_seconds += dt
        else:
            state.lane = lane
            state.dwell_seconds = 0.0

        state.last_center = (cx, cy)
        state.last_seen = ts
        state.samples += 1

        dt_speed = ts - state._speed_anchor_time
        if dt_speed >= self.calibration.min_dt:
            ax, ay = state._speed_anchor_center
            dist_px = math.hypot(cx - ax, cy - ay)
            dist_m = dist_px / self.calibration.pixels_per_meter
            raw_kmh = (dist_m / dt_speed) * 3.6
            clamped_kmh = min(raw_kmh, self.calibration.max_speed_kmh)

            if state.speed_samples == 0:
                state.speed_kmh = clamped_kmh
            else:
                alpha = self.calibration.smoothing_alpha
                state.speed_kmh = alpha * clamped_kmh + (1.0 - alpha) * state.speed_kmh

            state.raw_speed_kmh = clamped_kmh
            state.speed_samples += 1
            state.stationary = state.speed_kmh <= self.calibration.stationary_threshold_kmh
            state._speed_anchor_center = (cx, cy)
            state._speed_anchor_time = ts

        return state

    def update_tracks(
        self,
        tracks: Iterable[object],
        now: float,
        lane_for_point: Callable[[tuple[float, float]], str | None] | None = None,
    ) -> dict[int, TrackMotionState]:
        """Batch-update motion states from tracker ``Track`` objects.

        Each track object is expected to provide ``track_id`` and ``centroid``
        attributes (as produced by ``detection.tracker.SimpleTracker``).
        """
        updated: dict[int, TrackMotionState] = {}
        for track in tracks:
            center = track.centroid
            lane = lane_for_point(center) if lane_for_point is not None else None
            state = self.update(track.track_id, center, now=now, lane=lane)
            updated[state.track_id] = state
        return updated

    def stationary_tracks(self, lane: str | None = None) -> list[TrackMotionState]:
        """Return tracks currently flagged as stationary (optionally in ``lane``)."""
        return [
            state
            for state in self._tracks.values()
            if state.stationary and (lane is None or state.lane == lane)
        ]

    def lane_summary(
        self,
        lanes: Iterable[str] | None = None,
    ) -> dict[str, dict[str, float | int]]:
        """Compute per-lane speed, dwell, and stationary-vehicle summaries.

        Args:
            lanes: Optional iterable of lane names to include in the output.
                When provided, lanes with no active tracks are included with
                zeroed metrics. When ``None``, only lanes with at least one
                active track are returned.

        Returns:
            Mapping of lane name to a summary dict with keys:
            ``avg_speed_kmh``, ``max_speed_kmh``, ``stationary_count``,
            ``avg_dwell_seconds``, and ``track_count``.
        """
        grouped: dict[str, list[TrackMotionState]] = {}
        if lanes is not None:
            for lane_name in lanes:
                grouped[lane_name] = []

        for state in self._tracks.values():
            if state.lane is None:
                continue
            if lanes is not None and state.lane not in grouped:
                continue
            grouped.setdefault(state.lane, []).append(state)

        summary: dict[str, dict[str, float | int]] = {}
        for lane_name, lane_tracks in grouped.items():
            if not lane_tracks:
                summary[lane_name] = {
                    "track_count": 0,
                    "avg_speed_kmh": 0.0,
                    "max_speed_kmh": 0.0,
                    "stationary_count": 0,
                    "avg_dwell_seconds": 0.0,
                }
                continue

            speeds = [t.speed_kmh for t in lane_tracks if t.speed_samples > 0]
            avg_speed = sum(speeds) / len(speeds) if speeds else 0.0
            max_speed = max(speeds) if speeds else 0.0
            stationary_count = sum(1 for t in lane_tracks if t.stationary)
            avg_dwell = sum(t.dwell_seconds for t in lane_tracks) / len(lane_tracks)

            summary[lane_name] = {
                "track_count": len(lane_tracks),
                "avg_speed_kmh": avg_speed,
                "max_speed_kmh": max_speed,
                "stationary_count": stationary_count,
                "avg_dwell_seconds": avg_dwell,
            }

        return summary

    def prune_stale(self, now: float, max_age: float = 30.0) -> list[int]:
        """Remove tracks not seen within ``max_age`` seconds of ``now``.

        Returns:
            List of pruned ``track_id`` values.
        """
        if not (math.isfinite(max_age) and max_age >= 0.0):
            raise ValueError("max_age must be a finite non-negative number")

        ts = float(now)
        stale_ids = [
            track_id
            for track_id, state in self._tracks.items()
            if (ts - state.last_seen) > max_age
        ]
        for track_id in stale_ids:
            del self._tracks[track_id]
        return stale_ids

    def reset(self) -> None:
        """Clear all tracked motion states."""
        self._tracks.clear()
