"""Zero-dependency frozen dataclass schemas for core domain payloads.

Provides strict runtime validation, deterministic serialization via
``to_dict()`` / ``from_dict()``, and immutable value semantics using only the
Python standard library.
"""

from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Any, Mapping

VALID_SIGNAL_STATES: frozenset[str] = frozenset(
    {"RED", "YELLOW", "GREEN", "FLASHING_RED"}
)
VALID_SIGNAL_MODES: frozenset[str] = frozenset(
    {"AUTO", "MANUAL", "EMERGENCY", "FAILSAFE"}
)
VALID_HEALTH_STATUSES: frozenset[str] = frozenset({"ok", "degraded", "unhealthy"})
MIN_OVERRIDE_DURATION_S: int = 5
MAX_OVERRIDE_DURATION_S: int = 300

__all__ = [
    "MAX_OVERRIDE_DURATION_S",
    "MIN_OVERRIDE_DURATION_S",
    "VALID_HEALTH_STATUSES",
    "VALID_SIGNAL_MODES",
    "VALID_SIGNAL_STATES",
    "LaneMetricPayload",
    "OverrideRequest",
    "SchemaValidationError",
    "SignalStatePayload",
    "SystemHealthPayload",
    "ViolationPayload",
]


class SchemaValidationError(ValueError):
    """Raised when a domain payload fails type or constraint validation."""

    def __init__(self, field: str, message: str) -> None:
        self.field = field
        self.message = message
        super().__init__(f"{field}: {message}")


def _require_mapping(data: Any, model_name: str) -> Mapping[str, Any]:
    if not isinstance(data, Mapping):
        raise SchemaValidationError(
            model_name, f"expected a mapping, got {type(data).__name__}"
        )
    return data


def _require_keys(data: Mapping[str, Any], required: tuple[str, ...]) -> None:
    for key in required:
        if key not in data:
            raise SchemaValidationError(key, "missing required field")


def _validate_str(value: Any, field: str, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str):
        raise SchemaValidationError(
            field, f"expected str, got {type(value).__name__}"
        )
    if not allow_empty and not value.strip():
        raise SchemaValidationError(field, "must be a non-empty string")
    return value


def _validate_optional_str(
    value: Any, field: str, *, allow_empty: bool = False
) -> str | None:
    if value is None:
        return None
    return _validate_str(value, field, allow_empty=allow_empty)


def _validate_bool(value: Any, field: str) -> bool:
    if not isinstance(value, bool):
        raise SchemaValidationError(
            field, f"expected bool, got {type(value).__name__}"
        )
    return value


def _validate_int(
    value: Any,
    field: str,
    *,
    min_value: int | None = None,
    max_value: int | None = None,
) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise SchemaValidationError(
            field, f"expected int, got {type(value).__name__}"
        )
    if min_value is not None and value < min_value:
        raise SchemaValidationError(field, f"must be >= {min_value}")
    if max_value is not None and value > max_value:
        raise SchemaValidationError(field, f"must be <= {max_value}")
    return value


def _validate_float(
    value: Any,
    field: str,
    *,
    min_value: float | None = None,
    max_value: float | None = None,
) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise SchemaValidationError(
            field, f"expected finite number, got {type(value).__name__}"
        )
    try:
        numeric = float(value)
    except OverflowError as exc:
        raise SchemaValidationError(field, "must be a finite number") from exc
    if not math.isfinite(numeric):
        raise SchemaValidationError(field, "must be a finite number")
    if min_value is not None and numeric < min_value:
        raise SchemaValidationError(field, f"must be >= {min_value}")
    if max_value is not None and numeric > max_value:
        raise SchemaValidationError(field, f"must be <= {max_value}")
    return numeric


def _validate_optional_float(
    value: Any,
    field: str,
    *,
    min_value: float | None = None,
    max_value: float | None = None,
) -> float | None:
    if value is None:
        return None
    return _validate_float(value, field, min_value=min_value, max_value=max_value)


def _validate_choice(value: Any, field: str, allowed: frozenset[str]) -> str:
    if not isinstance(value, str):
        raise SchemaValidationError(
            field, f"expected str, got {type(value).__name__}"
        )
    if value not in allowed:
        choices = ", ".join(sorted(allowed))
        raise SchemaValidationError(field, f"must be one of: {choices}")
    return value


@dataclass(frozen=True)
class LaneMetricPayload:
    """Per-lane traffic telemetry snapshot."""

    lane: str
    vehicle_count: int
    queue_length: int = 0
    avg_speed_kmh: float | None = None
    occupancy_pct: float = 0.0
    timestamp: str = ""

    def __post_init__(self) -> None:
        _validate_str(self.lane, "lane")
        _validate_int(self.vehicle_count, "vehicle_count", min_value=0)
        _validate_int(self.queue_length, "queue_length", min_value=0)
        avg_speed = _validate_optional_float(
            self.avg_speed_kmh, "avg_speed_kmh", min_value=0.0
        )
        occupancy = _validate_float(
            self.occupancy_pct, "occupancy_pct", min_value=0.0, max_value=100.0
        )
        _validate_str(self.timestamp, "timestamp", allow_empty=True)
        object.__setattr__(self, "avg_speed_kmh", avg_speed)
        object.__setattr__(self, "occupancy_pct", occupancy)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> LaneMetricPayload:
        mapping = _require_mapping(data, cls.__name__)
        _require_keys(mapping, ("lane", "vehicle_count"))
        return cls(
            lane=mapping["lane"],
            vehicle_count=mapping["vehicle_count"],
            queue_length=mapping.get("queue_length", 0),
            avg_speed_kmh=mapping.get("avg_speed_kmh", None),
            occupancy_pct=mapping.get("occupancy_pct", 0.0),
            timestamp=mapping.get("timestamp", ""),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "lane": self.lane,
            "vehicle_count": self.vehicle_count,
            "queue_length": self.queue_length,
            "avg_speed_kmh": self.avg_speed_kmh,
            "occupancy_pct": self.occupancy_pct,
            "timestamp": self.timestamp,
        }


@dataclass(frozen=True)
class ViolationPayload:
    """Detected traffic violation record."""

    violation_id: str
    lane: str
    violation_type: str
    timestamp: str
    confidence: float = 1.0
    snapshot_path: str | None = None
    vehicle_class: str = "vehicle"

    def __post_init__(self) -> None:
        _validate_str(self.violation_id, "violation_id")
        _validate_str(self.lane, "lane")
        _validate_str(self.violation_type, "violation_type")
        _validate_str(self.timestamp, "timestamp")
        confidence = _validate_float(
            self.confidence, "confidence", min_value=0.0, max_value=1.0
        )
        _validate_optional_str(self.snapshot_path, "snapshot_path")
        _validate_str(self.vehicle_class, "vehicle_class")
        object.__setattr__(self, "confidence", confidence)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ViolationPayload:
        mapping = _require_mapping(data, cls.__name__)
        _require_keys(mapping, ("violation_id", "lane", "violation_type", "timestamp"))
        return cls(
            violation_id=mapping["violation_id"],
            lane=mapping["lane"],
            violation_type=mapping["violation_type"],
            timestamp=mapping["timestamp"],
            confidence=mapping.get("confidence", 1.0),
            snapshot_path=mapping.get("snapshot_path", None),
            vehicle_class=mapping.get("vehicle_class", "vehicle"),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "violation_id": self.violation_id,
            "lane": self.lane,
            "violation_type": self.violation_type,
            "timestamp": self.timestamp,
            "confidence": self.confidence,
            "snapshot_path": self.snapshot_path,
            "vehicle_class": self.vehicle_class,
        }


@dataclass(frozen=True)
class SignalStatePayload:
    """Current traffic signal phase and mode for a single approach."""

    lane: str
    state: str
    remaining_s: float
    mode: str = "AUTO"
    emergency_active: bool = False

    def __post_init__(self) -> None:
        _validate_str(self.lane, "lane")
        _validate_choice(self.state, "state", VALID_SIGNAL_STATES)
        remaining = _validate_float(self.remaining_s, "remaining_s", min_value=0.0)
        _validate_choice(self.mode, "mode", VALID_SIGNAL_MODES)
        _validate_bool(self.emergency_active, "emergency_active")
        object.__setattr__(self, "remaining_s", remaining)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SignalStatePayload:
        mapping = _require_mapping(data, cls.__name__)
        _require_keys(mapping, ("lane", "state", "remaining_s"))
        return cls(
            lane=mapping["lane"],
            state=mapping["state"],
            remaining_s=mapping["remaining_s"],
            mode=mapping.get("mode", "AUTO"),
            emergency_active=mapping.get("emergency_active", False),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "lane": self.lane,
            "state": self.state,
            "remaining_s": self.remaining_s,
            "mode": self.mode,
            "emergency_active": self.emergency_active,
        }


@dataclass(frozen=True)
class OverrideRequest:
    """Operator request to force priority green on a lane."""

    lane: str
    duration_s: int
    operator: str
    reason: str

    def __post_init__(self) -> None:
        _validate_str(self.lane, "lane")
        _validate_int(
            self.duration_s,
            "duration_s",
            min_value=MIN_OVERRIDE_DURATION_S,
            max_value=MAX_OVERRIDE_DURATION_S,
        )
        _validate_str(self.operator, "operator")
        _validate_str(self.reason, "reason")

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> OverrideRequest:
        mapping = _require_mapping(data, cls.__name__)
        _require_keys(mapping, ("lane", "duration_s", "operator", "reason"))
        return cls(
            lane=mapping["lane"],
            duration_s=mapping["duration_s"],
            operator=mapping["operator"],
            reason=mapping["reason"],
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "lane": self.lane,
            "duration_s": self.duration_s,
            "operator": self.operator,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class SystemHealthPayload:
    """Service liveness and readiness health summary."""

    status: str
    uptime_s: float
    db_ok: bool
    active_cameras: int = 0
    version: str = "unknown"

    def __post_init__(self) -> None:
        _validate_choice(self.status, "status", VALID_HEALTH_STATUSES)
        uptime = _validate_float(self.uptime_s, "uptime_s", min_value=0.0)
        _validate_bool(self.db_ok, "db_ok")
        _validate_int(self.active_cameras, "active_cameras", min_value=0)
        _validate_str(self.version, "version")
        object.__setattr__(self, "uptime_s", uptime)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SystemHealthPayload:
        mapping = _require_mapping(data, cls.__name__)
        _require_keys(mapping, ("status", "uptime_s", "db_ok"))
        return cls(
            status=mapping["status"],
            uptime_s=mapping["uptime_s"],
            db_ok=mapping["db_ok"],
            active_cameras=mapping.get("active_cameras", 0),
            version=mapping.get("version", "unknown"),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "uptime_s": self.uptime_s,
            "db_ok": self.db_ok,
            "active_cameras": self.active_cameras,
            "version": self.version,
        }
