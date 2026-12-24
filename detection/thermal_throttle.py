"""Thermal and CPU-load adaptive frame-skipping controller for edge devices.

Designed for Raspberry Pi, Jetson, and other thermally constrained deployments
using only the Python standard library.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
import math
import os
from pathlib import Path
import threading
from typing import Any


class ThermalLevel(str, Enum):
    """Severity levels for thermal and CPU-load throttling."""

    NORMAL = "NORMAL"
    WARM = "WARM"
    HOT = "HOT"
    CRITICAL = "CRITICAL"


_LEVEL_ORDER: tuple[ThermalLevel, ...] = (
    ThermalLevel.NORMAL,
    ThermalLevel.WARM,
    ThermalLevel.HOT,
    ThermalLevel.CRITICAL,
)
_LEVEL_RANK: dict[ThermalLevel, int] = {
    level: idx for idx, level in enumerate(_LEVEL_ORDER)
}

# Mapping from ThermalLevel to (frame_stride, resolution_scale).
_LEVEL_PROFILES: dict[ThermalLevel, tuple[int, float]] = {
    ThermalLevel.NORMAL: (1, 1.0),
    ThermalLevel.WARM: (2, 0.85),
    ThermalLevel.HOT: (3, 0.75),
    ThermalLevel.CRITICAL: (5, 0.5),
}


@dataclass(frozen=True)
class ThrottlePolicy:
    """Thresholds and hysteresis controlling thermal/load throttling."""

    warm_temp_c: float = 65.0
    hot_temp_c: float = 75.0
    critical_temp_c: float = 85.0
    hysteresis_c: float = 3.0
    warm_load_ratio: float = 0.8
    hot_load_ratio: float = 1.2
    critical_load_ratio: float = 1.8

    def __post_init__(self) -> None:
        numeric_fields = (
            ("warm_temp_c", self.warm_temp_c),
            ("hot_temp_c", self.hot_temp_c),
            ("critical_temp_c", self.critical_temp_c),
            ("hysteresis_c", self.hysteresis_c),
            ("warm_load_ratio", self.warm_load_ratio),
            ("hot_load_ratio", self.hot_load_ratio),
            ("critical_load_ratio", self.critical_load_ratio),
        )
        for name, value in numeric_fields:
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(f"{name} must be a finite number")
            if not math.isfinite(value):
                raise ValueError(f"{name} must be finite")

        if not (self.warm_temp_c < self.hot_temp_c < self.critical_temp_c):
            raise ValueError(
                "Temperature thresholds must be strictly ascending: "
                "warm_temp_c < hot_temp_c < critical_temp_c"
            )

        if self.hysteresis_c < 0.0:
            raise ValueError("hysteresis_c must be non-negative")

        if not (
            0.0 < self.warm_load_ratio < self.hot_load_ratio < self.critical_load_ratio
        ):
            raise ValueError(
                "Load ratio thresholds must be strictly ascending and positive: "
                "0 < warm_load_ratio < hot_load_ratio < critical_load_ratio"
            )


@dataclass(frozen=True)
class ThrottleDecision:
    """Immutable snapshot of an adaptive throttling decision."""

    level: ThermalLevel
    temp_c: float | None
    load_ratio: float | None
    frame_stride: int
    target_fps: float
    resolution_scale: float
    reason: str

    def to_dict(self) -> dict[str, Any]:
        """Serialize the decision to a JSON-compatible dictionary."""
        return {
            "level": self.level.value,
            "temp_c": self.temp_c,
            "load_ratio": self.load_ratio,
            "frame_stride": self.frame_stride,
            "target_fps": self.target_fps,
            "resolution_scale": self.resolution_scale,
            "reason": self.reason,
        }


def read_system_temperature_c(
    thermal_root: Path | str = Path("/sys/class/thermal"),
) -> float | None:
    """Read the maximum Linux thermal zone temperature in degrees Celsius.

    Scans ``thermal_zone*/temp`` under ``thermal_root`` and converts
    millidegrees Celsius to degrees Celsius. Returns ``None`` if no valid
    sensor readings are available.
    """
    root = Path(thermal_root)
    try:
        if not root.is_dir():
            return None
        zone_files = list(root.glob("thermal_zone*/temp"))
    except OSError:
        return None

    readings: list[float] = []
    for temp_file in zone_files:
        try:
            raw_text = temp_file.read_text(encoding="utf-8").strip()
            if not raw_text:
                continue
            temp_c = float(raw_text) / 1000.0
        except (OSError, ValueError):
            continue
        if math.isfinite(temp_c):
            readings.append(temp_c)

    return max(readings) if readings else None


def read_cpu_load_ratio() -> float | None:
    """Compute the 1-minute CPU load average normalized by logical CPU count.

    Returns ``None`` on platforms where ``os.getloadavg()`` or ``os.cpu_count()``
    is unavailable.
    """
    try:
        load_1m = os.getloadavg()[0]
    except (AttributeError, OSError):
        return None

    cpu_count = os.cpu_count()
    if not cpu_count or cpu_count <= 0:
        return None

    ratio = float(load_1m) / float(cpu_count)
    return ratio if math.isfinite(ratio) else None


def _sanitize_reading(value: float | None) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return None
    return numeric if math.isfinite(numeric) else None


def _safe_invoke(reader: Callable[[], float | None] | None) -> float | None:
    if reader is None:
        return None
    try:
        return _sanitize_reading(reader())
    except Exception:
        return None


class ThermalThrottleController:
    """Thread-safe adaptive frame-skipping and resolution controller."""

    def __init__(
        self,
        policy: ThrottlePolicy | None = None,
        *,
        base_fps: float = 15.0,
        temp_reader: Callable[[], float | None] | None = read_system_temperature_c,
        load_reader: Callable[[], float | None] | None = read_cpu_load_ratio,
    ) -> None:
        if (
            isinstance(base_fps, bool)
            or not isinstance(base_fps, (int, float))
            or not math.isfinite(base_fps)
            or base_fps <= 0.0
        ):
            raise ValueError("base_fps must be a positive finite number")

        self.policy = policy if policy is not None else ThrottlePolicy()
        self.base_fps = float(base_fps)
        self._temp_reader = temp_reader
        self._load_reader = load_reader
        self._lock = threading.Lock()
        self._level = ThermalLevel.NORMAL
        self._last_decision = self._build_decision(
            ThermalLevel.NORMAL,
            None,
            None,
            reason="initial state",
        )

    @property
    def current_level(self) -> ThermalLevel:
        with self._lock:
            return self._level

    @property
    def last_decision(self) -> ThrottleDecision:
        with self._lock:
            return self._last_decision

    def _build_decision(
        self,
        level: ThermalLevel,
        temp_c: float | None,
        load_ratio: float | None,
        reason: str,
    ) -> ThrottleDecision:
        stride, scale = _LEVEL_PROFILES[level]
        target_fps = round(self.base_fps / stride, 2)
        return ThrottleDecision(
            level=level,
            temp_c=temp_c,
            load_ratio=load_ratio,
            frame_stride=stride,
            target_fps=target_fps,
            resolution_scale=scale,
            reason=reason,
        )

    def _raw_temp_level(self, temp_c: float | None) -> ThermalLevel:
        if temp_c is None:
            return ThermalLevel.NORMAL
        if temp_c >= self.policy.critical_temp_c:
            return ThermalLevel.CRITICAL
        if temp_c >= self.policy.hot_temp_c:
            return ThermalLevel.HOT
        if temp_c >= self.policy.warm_temp_c:
            return ThermalLevel.WARM
        return ThermalLevel.NORMAL

    def _temp_threshold(self, level: ThermalLevel) -> float:
        if level is ThermalLevel.CRITICAL:
            return self.policy.critical_temp_c
        if level is ThermalLevel.HOT:
            return self.policy.hot_temp_c
        if level is ThermalLevel.WARM:
            return self.policy.warm_temp_c
        return float("-inf")

    def _temp_level_with_hysteresis(
        self,
        temp_c: float | None,
        previous_level: ThermalLevel,
    ) -> tuple[ThermalLevel, bool]:
        """Compute temperature-driven level with step-down hysteresis.

        Returns ``(level, held_by_hysteresis)``.
        """
        if temp_c is None:
            return ThermalLevel.NORMAL, False

        raw_level = self._raw_temp_level(temp_c)
        if _LEVEL_RANK[raw_level] >= _LEVEL_RANK[previous_level]:
            return raw_level, False

        # Step down from previous_level until temp_c is above the release threshold
        # (threshold - hysteresis_c) or we reach raw_level.
        for candidate_rank in range(
            _LEVEL_RANK[previous_level], _LEVEL_RANK[raw_level], -1
        ):
            candidate = _LEVEL_ORDER[candidate_rank]
            release_temp = self._temp_threshold(candidate) - self.policy.hysteresis_c
            if temp_c > release_temp:
                return candidate, True

        return raw_level, False

    def _load_level(self, load_ratio: float | None) -> ThermalLevel:
        if load_ratio is None:
            return ThermalLevel.NORMAL
        if load_ratio >= self.policy.critical_load_ratio:
            return ThermalLevel.CRITICAL
        if load_ratio >= self.policy.hot_load_ratio:
            return ThermalLevel.HOT
        if load_ratio >= self.policy.warm_load_ratio:
            return ThermalLevel.WARM
        return ThermalLevel.NORMAL

    def _load_threshold(self, level: ThermalLevel) -> float:
        if level is ThermalLevel.CRITICAL:
            return self.policy.critical_load_ratio
        if level is ThermalLevel.HOT:
            return self.policy.hot_load_ratio
        if level is ThermalLevel.WARM:
            return self.policy.warm_load_ratio
        return 0.0

    def _format_reason(
        self,
        level: ThermalLevel,
        temp_c: float | None,
        load_ratio: float | None,
        temp_level: ThermalLevel,
        temp_held: bool,
        load_level: ThermalLevel,
    ) -> str:
        if temp_c is None and load_ratio is None:
            return "sensors unavailable; defaulting to NORMAL"

        if level is ThermalLevel.NORMAL:
            return "within normal thermal and CPU load limits"

        reasons: list[str] = []
        if temp_level is level and temp_c is not None:
            threshold = self._temp_threshold(level)
            if temp_held:
                release = threshold - self.policy.hysteresis_c
                reasons.append(
                    f"hysteresis hold at {level.value} "
                    f"(temperature {temp_c:.1f}C > {release:.1f}C)"
                )
            else:
                reasons.append(f"temperature {temp_c:.1f}C >= {threshold:.1f}C")

        if load_level is level and load_ratio is not None:
            threshold = self._load_threshold(level)
            reasons.append(f"cpu load ratio {load_ratio:.2f} >= {threshold:.2f}")

        return " and ".join(reasons) if reasons else f"throttled to {level.value}"

    def evaluate(
        self,
        temp_c: float | None = None,
        load_ratio: float | None = None,
    ) -> ThrottleDecision:
        """Evaluate current thermal and CPU load conditions and update state."""
        resolved_temp = (
            _safe_invoke(self._temp_reader)
            if temp_c is None
            else _sanitize_reading(temp_c)
        )
        resolved_load = (
            _safe_invoke(self._load_reader)
            if load_ratio is None
            else _sanitize_reading(load_ratio)
        )

        with self._lock:
            if resolved_temp is None and resolved_load is None:
                level = ThermalLevel.NORMAL
                decision = self._build_decision(
                    level,
                    None,
                    None,
                    reason="sensors unavailable; defaulting to NORMAL",
                )
                self._level = level
                self._last_decision = decision
                return decision

            temp_level, temp_held = self._temp_level_with_hysteresis(
                resolved_temp, self._level
            )
            load_level = self._load_level(resolved_load)

            if _LEVEL_RANK[temp_level] >= _LEVEL_RANK[load_level]:
                level = temp_level
            else:
                level = load_level

            reason = self._format_reason(
                level=level,
                temp_c=resolved_temp,
                load_ratio=resolved_load,
                temp_level=temp_level,
                temp_held=temp_held,
                load_level=load_level,
            )
            decision = self._build_decision(
                level,
                resolved_temp,
                resolved_load,
                reason=reason,
            )
            self._level = level
            self._last_decision = decision
            return decision

    def should_process_frame(self, frame_index: int) -> bool:
        """Return True when ``frame_index`` aligns with the current frame stride."""
        with self._lock:
            stride = _LEVEL_PROFILES[self._level][0]
        return frame_index % stride == 0
