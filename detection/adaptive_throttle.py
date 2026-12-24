"""Adaptive frame-drop and FPS throttling controller for CPU/edge deployments.

Dynamically adjusts the detection interval based on rolling inference latency
relative to the target frame budget, using high/low watermarks and cooldown
hysteresis to avoid rapid oscillation.
"""

from __future__ import annotations

import math
import threading
from collections import deque


def _is_valid_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_valid_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _percentile(sorted_values: list[float], pct: float) -> float:
    """Compute a linear-interpolated percentile on a non-empty sorted list."""
    n = len(sorted_values)
    if n == 1:
        return sorted_values[0]
    pos = (pct / 100.0) * (n - 1)
    lo = math.floor(pos)
    hi = math.ceil(pos)
    if lo == hi:
        return sorted_values[lo]
    frac = pos - lo
    return sorted_values[lo] + frac * (sorted_values[hi] - sorted_values[lo])


class AdaptiveThrottle:
    """Adaptive detection interval controller based on rolling inference latency.

    Steps ``current_interval`` up toward ``max_interval`` when the rolling
    average inference duration exceeds ``high_watermark * frame_budget`` and
    steps it back down toward ``min_interval`` when sustained below
    ``low_watermark * frame_budget``, respecting ``cooldown_frames`` hysteresis
    between consecutive adjustments.
    """

    def __init__(
        self,
        target_fps: float = 15.0,
        min_interval: int = 1,
        max_interval: int = 8,
        window_size: int = 20,
        high_watermark: float = 0.85,
        low_watermark: float = 0.50,
        cooldown_frames: int = 10,
    ) -> None:
        if not _is_valid_number(target_fps) or target_fps <= 0:
            raise ValueError("target_fps must be a finite number greater than 0")
        if not _is_valid_int(min_interval) or min_interval < 1:
            raise ValueError("min_interval must be an integer >= 1")
        if not _is_valid_int(max_interval) or max_interval < min_interval:
            raise ValueError("max_interval must be an integer >= min_interval")
        if not _is_valid_int(window_size) or window_size < 1:
            raise ValueError("window_size must be an integer >= 1")
        if not _is_valid_number(low_watermark) or low_watermark <= 0:
            raise ValueError("low_watermark must be a finite number greater than 0")
        if not _is_valid_number(high_watermark) or high_watermark <= low_watermark:
            raise ValueError("high_watermark must be a finite number greater than low_watermark")
        if not _is_valid_int(cooldown_frames) or cooldown_frames < 0:
            raise ValueError("cooldown_frames must be an integer >= 0")

        self.target_fps: float = float(target_fps)
        self.min_interval: int = min_interval
        self.max_interval: int = max_interval
        self.window_size: int = window_size
        self.high_watermark: float = float(high_watermark)
        self.low_watermark: float = float(low_watermark)
        self.cooldown_frames: int = cooldown_frames

        self._lock = threading.Lock()
        self._interval: int = min_interval
        self._latencies: deque[float] = deque(maxlen=window_size)
        self._skipped_frames: int = 0
        self._throttle_adjustments: int = 0
        self._frames_since_adjustment: int = cooldown_frames

    @property
    def frame_budget(self) -> float:
        """Target per-frame time budget in seconds."""
        return 1.0 / self.target_fps

    @property
    def current_interval(self) -> int:
        """Current detection cadence (detect 1 out of every N frames)."""
        with self._lock:
            return self._interval

    def should_detect(self, frame_index: int) -> bool:
        """Return True if inference should run on ``frame_index``, else skip it."""
        if not _is_valid_int(frame_index) or frame_index < 0:
            raise ValueError("frame_index must be a non-negative integer")

        with self._lock:
            if frame_index % self._interval == 0:
                return True
            self._skipped_frames += 1
            self._frames_since_adjustment += 1
            return False

    def record_inference(self, duration_seconds: float) -> int:
        """Record an inference duration in seconds and adjust the interval if needed."""
        if not _is_valid_number(duration_seconds) or duration_seconds < 0:
            raise ValueError("duration_seconds must be a finite non-negative number")

        duration = float(duration_seconds)
        budget = self.frame_budget
        high_threshold = self.high_watermark * budget
        low_threshold = self.low_watermark * budget

        with self._lock:
            self._latencies.append(duration)
            self._frames_since_adjustment += 1

            if self._frames_since_adjustment >= self.cooldown_frames:
                avg_latency = sum(self._latencies) / len(self._latencies)
                if avg_latency > high_threshold and self._interval < self.max_interval:
                    self._interval += 1
                    self._throttle_adjustments += 1
                    self._frames_since_adjustment = 0
                elif avg_latency < low_threshold and self._interval > self.min_interval:
                    self._interval -= 1
                    self._throttle_adjustments += 1
                    self._frames_since_adjustment = 0

            return self._interval

    def stats(self) -> dict[str, float | int]:
        """Return a snapshot of rolling latency and throttling metrics."""
        with self._lock:
            latencies = list(self._latencies)
            interval = self._interval
            skipped = self._skipped_frames
            adjustments = self._throttle_adjustments

        if latencies:
            avg_ms = (sum(latencies) / len(latencies)) * 1000.0
            p95_ms = _percentile(sorted(latencies), 95.0) * 1000.0
        else:
            avg_ms = 0.0
            p95_ms = 0.0

        return {
            "avg_inference_ms": avg_ms,
            "p95_inference_ms": p95_ms,
            "effective_detect_fps": self.target_fps / interval,
            "skipped_frames": skipped,
            "throttle_adjustments": adjustments,
        }

    def reset(self) -> None:
        """Reset dynamic throttling state back to initial defaults."""
        with self._lock:
            self._interval = self.min_interval
            self._latencies.clear()
            self._skipped_frames = 0
            self._throttle_adjustments = 0
            self._frames_since_adjustment = self.cooldown_frames
