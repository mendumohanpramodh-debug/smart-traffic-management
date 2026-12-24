"""Thread-safe manual signal override manager with TTL auto-expiry and audit trail.

This module is standalone and uses only the Python standard library. It manages
at most one active manual signal override across a configured set of lanes,
enforcing TTL bounds, operator/reason policies, automatic expiration, and a
bounded JSON-serializable audit trail.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Iterable
from dataclasses import dataclass, replace
import math
import threading
import time
from typing import Any


def _validate_finite_float(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number")
    result = float(value)
    if not math.isfinite(result):
        raise ValueError(f"{name} must be a finite number")
    return result


def _validate_non_empty_text(value: Any, name: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a non-empty string")
    cleaned = value.strip()
    if not cleaned:
        raise ValueError(f"{name} must be a non-empty string")
    return cleaned


@dataclass(frozen=True)
class OverridePolicy:
    """Policy governing manual signal override validation and audit retention."""

    min_ttl_s: float = 5.0
    max_ttl_s: float = 300.0
    default_ttl_s: float = 30.0
    require_reason: bool = True
    max_audit_entries: int = 500

    def __post_init__(self) -> None:
        min_ttl = _validate_finite_float(self.min_ttl_s, "min_ttl_s")
        max_ttl = _validate_finite_float(self.max_ttl_s, "max_ttl_s")
        default_ttl = _validate_finite_float(self.default_ttl_s, "default_ttl_s")

        if min_ttl <= 0.0:
            raise ValueError("min_ttl_s must be greater than 0")
        if max_ttl < min_ttl:
            raise ValueError("max_ttl_s must be greater than or equal to min_ttl_s")
        if not (min_ttl <= default_ttl <= max_ttl):
            raise ValueError("default_ttl_s must be within [min_ttl_s, max_ttl_s]")
        if not isinstance(self.require_reason, bool):
            raise ValueError("require_reason must be a boolean")
        if isinstance(self.max_audit_entries, bool) or not isinstance(self.max_audit_entries, int):
            raise ValueError("max_audit_entries must be a positive integer")
        if self.max_audit_entries < 1:
            raise ValueError("max_audit_entries must be at least 1")

        object.__setattr__(self, "min_ttl_s", min_ttl)
        object.__setattr__(self, "max_ttl_s", max_ttl)
        object.__setattr__(self, "default_ttl_s", default_ttl)

    def to_dict(self) -> dict[str, Any]:
        return {
            "min_ttl_s": self.min_ttl_s,
            "max_ttl_s": self.max_ttl_s,
            "default_ttl_s": self.default_ttl_s,
            "require_reason": self.require_reason,
            "max_audit_entries": self.max_audit_entries,
        }


@dataclass(frozen=True)
class OverrideRecord:
    """Immutable record representing an active or completed manual override."""

    override_id: str
    lane: str
    operator: str
    reason: str
    created_at: float
    expires_at: float
    cleared_at: float | None = None
    cleared_by: str | None = None
    clear_reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "override_id": self.override_id,
            "lane": self.lane,
            "operator": self.operator,
            "reason": self.reason,
            "created_at": self.created_at,
            "expires_at": self.expires_at,
            "cleared_at": self.cleared_at,
            "cleared_by": self.cleared_by,
            "clear_reason": self.clear_reason,
        }


class ManualOverrideManager:
    """Thread-safe manager for manual traffic signal overrides with TTL and audit trail."""

    def __init__(self, lanes: Iterable[str], policy: OverridePolicy | None = None) -> None:
        if isinstance(lanes, (str, bytes)) or not isinstance(lanes, Iterable):
            raise ValueError("lanes must be a non-empty iterable of lane names")

        normalized_lanes: list[str] = []
        seen: set[str] = set()
        for lane in lanes:
            lane_name = _validate_non_empty_text(lane, "lane")
            if lane_name not in seen:
                seen.add(lane_name)
                normalized_lanes.append(lane_name)

        if not normalized_lanes:
            raise ValueError("lanes must contain at least one lane")

        if policy is None:
            resolved_policy = OverridePolicy()
        elif isinstance(policy, OverridePolicy):
            resolved_policy = policy
        else:
            raise TypeError("policy must be an OverridePolicy instance or None")

        self._lanes: tuple[str, ...] = tuple(normalized_lanes)
        self._lanes_set: frozenset[str] = frozenset(normalized_lanes)
        self._policy: OverridePolicy = resolved_policy
        self._lock = threading.RLock()
        self._active: OverrideRecord | None = None
        self._history: deque[OverrideRecord] = deque(maxlen=resolved_policy.max_audit_entries)
        self._seq = 0

    @property
    def lanes(self) -> tuple[str, ...]:
        return self._lanes

    @property
    def policy(self) -> OverridePolicy:
        return self._policy

    def _resolve_now(self, now: float | None) -> float:
        if now is None:
            return time.time()
        return _validate_finite_float(now, "now")

    def _validate_reason(self, reason: Any) -> str:
        if self._policy.require_reason:
            return _validate_non_empty_text(reason, "reason")
        if reason is None:
            return ""
        if not isinstance(reason, str):
            raise ValueError("reason must be a string")
        return reason.strip()

    def _next_override_id(self) -> str:
        self._seq += 1
        return f"ovr-{self._seq:06d}"

    def _expire_if_needed_locked(self, ts: float) -> OverrideRecord | None:
        """Expire the active override if its TTL has elapsed at or before ``ts``."""
        if self._active is not None and self._active.expires_at <= ts:
            expired = replace(
                self._active,
                cleared_at=self._active.expires_at,
                cleared_by="system",
                clear_reason="ttl_expired",
            )
            self._history.append(expired)
            self._active = None
            return expired
        return None

    def apply_override(
        self,
        lane: str,
        operator: str,
        reason: str | None,
        ttl_s: float | None = None,
        *,
        now: float | None = None,
    ) -> OverrideRecord:
        """Apply a manual override for ``lane``, superseding any prior active override."""
        if not isinstance(lane, str) or lane not in self._lanes_set:
            raise ValueError(f"unknown lane {lane!r}")

        operator_clean = _validate_non_empty_text(operator, "operator")
        reason_clean = self._validate_reason(reason)

        if ttl_s is None:
            ttl = self._policy.default_ttl_s
        else:
            ttl = _validate_finite_float(ttl_s, "ttl_s")
            if ttl < self._policy.min_ttl_s or ttl > self._policy.max_ttl_s:
                raise ValueError(
                    f"ttl_s must be within [{self._policy.min_ttl_s}, {self._policy.max_ttl_s}]"
                )

        ts = self._resolve_now(now)

        with self._lock:
            self._expire_if_needed_locked(ts)

            if self._active is not None:
                superseded = replace(
                    self._active,
                    cleared_at=ts,
                    cleared_by=operator_clean,
                    clear_reason="superseded",
                )
                self._history.append(superseded)
                self._active = None

            record = OverrideRecord(
                override_id=self._next_override_id(),
                lane=lane,
                operator=operator_clean,
                reason=reason_clean,
                created_at=ts,
                expires_at=ts + ttl,
            )
            self._active = record
            return record

    def active_override(self, now: float | None = None) -> OverrideRecord | None:
        """Return the active override or ``None``, expiring and auditing if TTL elapsed."""
        ts = self._resolve_now(now)
        with self._lock:
            self._expire_if_needed_locked(ts)
            return self._active

    def remaining_seconds(self, now: float | None = None) -> float:
        """Return remaining seconds on the active override, or ``0.0`` if none is active."""
        ts = self._resolve_now(now)
        with self._lock:
            self._expire_if_needed_locked(ts)
            if self._active is None:
                return 0.0
            return max(0.0, self._active.expires_at - ts)

    def clear_override(
        self,
        operator: str,
        reason: str = "manual_clear",
        *,
        now: float | None = None,
    ) -> OverrideRecord | None:
        """Clear the active override and record audit metadata; returns cleared record or ``None``."""
        operator_clean = _validate_non_empty_text(operator, "operator")
        reason_clean = self._validate_reason(reason)
        ts = self._resolve_now(now)

        with self._lock:
            self._expire_if_needed_locked(ts)
            if self._active is None:
                return None

            cleared = replace(
                self._active,
                cleared_at=ts,
                cleared_by=operator_clean,
                clear_reason=reason_clean,
            )
            self._history.append(cleared)
            self._active = None
            return cleared

    def history(self, limit: int | None = 50) -> list[dict[str, Any]]:
        """Return up to ``limit`` most recent audit trail entries as JSON-serializable dicts."""
        if limit is not None:
            if isinstance(limit, bool) or not isinstance(limit, int) or limit < 0:
                raise ValueError("limit must be a non-negative integer or None")

        with self._lock:
            if limit == 0:
                return []
            items = list(self._history)
            if limit is not None:
                items = items[-limit:]
            return [record.to_dict() for record in items]

    def status(self, now: float | None = None) -> dict[str, Any]:
        """Return JSON-serializable manager state snapshot at ``now``."""
        ts = self._resolve_now(now)
        with self._lock:
            self._expire_if_needed_locked(ts)
            active = self._active
            remaining = 0.0 if active is None else max(0.0, active.expires_at - ts)
            return {
                "active": active is not None,
                "override": active.to_dict() if active is not None else None,
                "remaining_seconds": remaining,
                "lanes": list(self._lanes),
                "policy": self._policy.to_dict(),
                "audit_count": len(self._history),
            }


__all__ = [
    "ManualOverrideManager",
    "OverridePolicy",
    "OverrideRecord",
]
