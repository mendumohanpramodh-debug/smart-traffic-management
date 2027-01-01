"""Standalone declarative traffic alert rules engine.

Provides a stdlib-only, thread-safe alert evaluation engine with:
- Declarative threshold rules supporting standard comparison operators
- Sustained-duration hysteresis (``for_seconds``) to suppress transient spikes
- Cooldown deduplication (``cooldown_seconds``) while a breach persists
- Automatic resolution events when a previously firing rule returns to normal
"""

from __future__ import annotations

import math
import operator as _op
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

__all__ = [
    "AlertEvent",
    "AlertRule",
    "AlertRulesEngine",
    "AlertSeverity",
    "SUPPORTED_OPERATORS",
    "default_traffic_rules",
]


class AlertSeverity(str, Enum):
    """Severity levels for traffic alerts."""

    INFO = "info"
    WARNING = "warning"
    HIGH = "high"
    CRITICAL = "critical"


_OPERATORS: dict[str, Callable[[float, float], bool]] = {
    ">": _op.gt,
    ">=": _op.ge,
    "<": _op.lt,
    "<=": _op.le,
    "==": _op.eq,
    "!=": _op.ne,
}

SUPPORTED_OPERATORS: tuple[str, ...] = tuple(_OPERATORS.keys())
_VALID_STATUSES: frozenset[str] = frozenset({"firing", "resolved"})


def _is_valid_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


@dataclass(frozen=True)
class AlertRule:
    """Declarative threshold rule for a single numeric traffic metric."""

    rule_id: str
    name: str
    metric_key: str
    operator: str
    threshold: float
    severity: AlertSeverity = field(default=AlertSeverity.WARNING, kw_only=True)
    for_seconds: float = field(default=0.0, kw_only=True)
    cooldown_seconds: float = field(default=300.0, kw_only=True)
    enabled: bool = field(default=True, kw_only=True)
    description: str = field(default="", kw_only=True)

    def __post_init__(self) -> None:
        if not isinstance(self.rule_id, str) or not self.rule_id.strip():
            raise ValueError("rule_id must be a non-empty string")
        if not isinstance(self.name, str) or not self.name.strip():
            raise ValueError("name must be a non-empty string")
        if not isinstance(self.metric_key, str) or not self.metric_key.strip():
            raise ValueError("metric_key must be a non-empty string")
        if self.operator not in _OPERATORS:
            raise ValueError(
                f"Unsupported operator {self.operator!r}; expected one of {SUPPORTED_OPERATORS}"
            )
        if not _is_valid_number(self.threshold) or not math.isfinite(float(self.threshold)):
            raise ValueError("threshold must be a finite number")
        if not _is_valid_number(self.for_seconds) or not math.isfinite(float(self.for_seconds)):
            raise ValueError("for_seconds must be a finite non-negative number")
        if float(self.for_seconds) < 0.0:
            raise ValueError("for_seconds must be >= 0.0")
        if not _is_valid_number(self.cooldown_seconds) or not math.isfinite(
            float(self.cooldown_seconds)
        ):
            raise ValueError("cooldown_seconds must be a finite non-negative number")
        if float(self.cooldown_seconds) < 0.0:
            raise ValueError("cooldown_seconds must be >= 0.0")

        severity = (
            self.severity
            if isinstance(self.severity, AlertSeverity)
            else AlertSeverity(self.severity)
        )
        object.__setattr__(self, "severity", severity)
        object.__setattr__(self, "threshold", float(self.threshold))
        object.__setattr__(self, "for_seconds", float(self.for_seconds))
        object.__setattr__(self, "cooldown_seconds", float(self.cooldown_seconds))

    def matches(self, value: float) -> bool:
        """Return True if ``value`` breaches this rule's threshold condition."""
        if not _is_valid_number(value):
            return False
        numeric = float(value)
        if math.isnan(numeric):
            return False
        return _OPERATORS[self.operator](numeric, self.threshold)

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable representation of this rule."""
        return {
            "rule_id": self.rule_id,
            "name": self.name,
            "metric_key": self.metric_key,
            "operator": self.operator,
            "threshold": self.threshold,
            "severity": self.severity.value,
            "for_seconds": self.for_seconds,
            "cooldown_seconds": self.cooldown_seconds,
            "enabled": self.enabled,
            "description": self.description,
        }


@dataclass(frozen=True)
class AlertEvent:
    """Immutable alert transition event emitted by :class:`AlertRulesEngine`."""

    rule_id: str
    status: str
    severity: AlertSeverity
    metric_key: str
    value: float
    threshold: float
    triggered_at: float
    message: str
    context: dict[str, Any] | None = None

    def __post_init__(self) -> None:
        if self.status not in _VALID_STATUSES:
            raise ValueError(f"status must be 'firing' or 'resolved', got {self.status!r}")
        severity = (
            self.severity
            if isinstance(self.severity, AlertSeverity)
            else AlertSeverity(self.severity)
        )
        object.__setattr__(self, "severity", severity)
        if self.context is not None:
            object.__setattr__(self, "context", dict(self.context))

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary for webhooks, logs, or APIs."""
        return {
            "rule_id": self.rule_id,
            "status": self.status,
            "severity": self.severity.value,
            "metric_key": self.metric_key,
            "value": self.value,
            "threshold": self.threshold,
            "triggered_at": self.triggered_at,
            "message": self.message,
            "context": dict(self.context) if self.context is not None else None,
        }


def default_traffic_rules() -> list[AlertRule]:
    """Return practical built-in alert rules for single-intersection monitoring."""
    return [
        AlertRule(
            "high_lane_congestion",
            "High Lane Congestion",
            "max_lane_density",
            ">=",
            0.85,
            severity=AlertSeverity.HIGH,
            for_seconds=15.0,
            cooldown_seconds=300.0,
            description=(
                "Triggers when peak lane density stays at or above 85% for at least 15 seconds."
            ),
        ),
        AlertRule(
            "violation_burst_rate",
            "Violation Burst Rate",
            "violations_per_minute",
            ">=",
            5.0,
            severity=AlertSeverity.HIGH,
            for_seconds=10.0,
            cooldown_seconds=180.0,
            description=(
                "Triggers when detected traffic violations sustain 5 or more per minute."
            ),
        ),
        AlertRule(
            "prolonged_emergency_preemption",
            "Prolonged Emergency Preemption",
            "emergency_preemption_seconds",
            ">",
            60.0,
            severity=AlertSeverity.CRITICAL,
            for_seconds=5.0,
            cooldown_seconds=120.0,
            description=(
                "Triggers when emergency signal preemption remains active longer than 60 seconds."
            ),
        ),
        AlertRule(
            "camera_fps_drop",
            "Camera FPS Drop",
            "camera_fps",
            "<",
            5.0,
            severity=AlertSeverity.WARNING,
            for_seconds=10.0,
            cooldown_seconds=300.0,
            description=(
                "Triggers when camera processing frame rate falls below 5 FPS for 10 seconds."
            ),
        ),
    ]


@dataclass
class _RuleState:
    breach_started_at: float | None = None
    is_firing: bool = False
    fired_at: float | None = None
    last_emitted_at: float | None = None
    last_value: float | None = None
    last_context: dict[str, Any] | None = None
    fire_count: int = 0
    resolve_count: int = 0


class AlertRulesEngine:
    """Thread-safe declarative rules engine with hysteresis, cooldown, and auto-resolution."""

    def __init__(self, rules: Iterable[AlertRule] | None = None) -> None:
        initial_rules = default_traffic_rules() if rules is None else list(rules)
        self._lock = threading.RLock()
        self._rules: dict[str, AlertRule] = {}
        self._states: dict[str, _RuleState] = {}
        self._evaluations: int = 0
        self._total_fired: int = 0
        self._total_resolved: int = 0

        for rule in initial_rules:
            if not isinstance(rule, AlertRule):
                raise TypeError(f"Expected AlertRule, got {type(rule).__name__}")
            if rule.rule_id in self._rules:
                raise ValueError(f"Duplicate rule_id: {rule.rule_id!r}")
            self._rules[rule.rule_id] = rule
            self._states[rule.rule_id] = _RuleState()

    @property
    def rules(self) -> tuple[AlertRule, ...]:
        """Return an immutable snapshot of registered rules."""
        with self._lock:
            return tuple(self._rules.values())

    def evaluate(
        self,
        metrics: Mapping[str, float],
        *,
        now: float | None = None,
        context: dict[str, Any] | None = None,
    ) -> list[AlertEvent]:
        """Evaluate all enabled rules against ``metrics`` at timestamp ``now``.

        Args:
            metrics: Mapping of metric keys to numeric observations.
            now: Evaluation timestamp in seconds (monotonic or epoch). Defaults to
                ``time.time()`` if omitted.
            context: Optional metadata dictionary attached to emitted events.

        Returns:
            List of ``AlertEvent`` instances (``"firing"`` or ``"resolved"``) emitted
            during this evaluation cycle.
        """
        ts = time.time() if now is None else float(now)
        if not math.isfinite(ts):
            raise ValueError("now must be a finite number")

        ctx_copy = dict(context) if context is not None else None
        emitted: list[AlertEvent] = []

        with self._lock:
            self._evaluations += 1
            for rule in self._rules.values():
                if not rule.enabled:
                    continue
                if rule.metric_key not in metrics:
                    continue

                raw_value = metrics[rule.metric_key]
                if not _is_valid_number(raw_value):
                    continue
                value = float(raw_value)
                if math.isnan(value):
                    continue

                state = self._states[rule.rule_id]
                if rule.matches(value):
                    state.last_value = value
                    state.last_context = dict(ctx_copy) if ctx_copy is not None else None
                    if state.breach_started_at is None:
                        state.breach_started_at = ts

                    if not state.is_firing:
                        if (ts - state.breach_started_at) >= rule.for_seconds:
                            state.is_firing = True
                            state.fired_at = ts
                            state.last_emitted_at = ts
                            state.fire_count += 1
                            self._total_fired += 1
                            emitted.append(
                                self._make_event(rule, "firing", value, ts, ctx_copy)
                            )
                    else:
                        if (
                            state.last_emitted_at is None
                            or (ts - state.last_emitted_at) >= rule.cooldown_seconds
                        ):
                            state.last_emitted_at = ts
                            state.fire_count += 1
                            self._total_fired += 1
                            emitted.append(
                                self._make_event(rule, "firing", value, ts, ctx_copy)
                            )
                else:
                    state.breach_started_at = None
                    if state.is_firing:
                        state.is_firing = False
                        state.fired_at = None
                        state.last_emitted_at = None
                        state.last_value = value
                        state.last_context = dict(ctx_copy) if ctx_copy is not None else None
                        state.resolve_count += 1
                        self._total_resolved += 1
                        emitted.append(
                            self._make_event(rule, "resolved", value, ts, ctx_copy)
                        )

        return emitted

    def active_alerts(self) -> list[dict[str, Any]]:
        """Return a JSON-serializable list of currently firing alerts."""
        with self._lock:
            active: list[dict[str, Any]] = []
            for rule in self._rules.values():
                state = self._states[rule.rule_id]
                if state.is_firing:
                    active.append(
                        {
                            "rule_id": rule.rule_id,
                            "name": rule.name,
                            "severity": rule.severity.value,
                            "metric_key": rule.metric_key,
                            "operator": rule.operator,
                            "threshold": rule.threshold,
                            "value": state.last_value,
                            "fired_at": state.fired_at,
                            "last_emitted_at": state.last_emitted_at,
                            "context": (
                                dict(state.last_context)
                                if state.last_context is not None
                                else None
                            ),
                        }
                    )
            return active

    def summary(self) -> dict[str, Any]:
        """Return a JSON-serializable operational summary of the rules engine."""
        with self._lock:
            by_severity: dict[str, int] = {sev.value: 0 for sev in AlertSeverity}
            active_rule_ids: list[str] = []
            enabled_rules = 0

            for rule in self._rules.values():
                if rule.enabled:
                    enabled_rules += 1
                state = self._states[rule.rule_id]
                if state.is_firing:
                    by_severity[rule.severity.value] += 1
                    active_rule_ids.append(rule.rule_id)

            return {
                "total_rules": len(self._rules),
                "enabled_rules": enabled_rules,
                "active_count": len(active_rule_ids),
                "by_severity": by_severity,
                "evaluations": self._evaluations,
                "total_fired": self._total_fired,
                "total_resolved": self._total_resolved,
                "active_rule_ids": active_rule_ids,
            }

    @staticmethod
    def _make_event(
        rule: AlertRule,
        status: str,
        value: float,
        triggered_at: float,
        context: dict[str, Any] | None,
    ) -> AlertEvent:
        if status == "firing":
            message = (
                f"[{rule.severity.value.upper()}] {rule.name}: "
                f"{rule.metric_key}={value:g} breached {rule.operator} {rule.threshold:g}"
            )
        else:
            message = (
                f"[RESOLVED] {rule.name}: "
                f"{rule.metric_key}={value:g} returned to normal "
                f"(threshold {rule.operator} {rule.threshold:g})"
            )
        return AlertEvent(
            rule_id=rule.rule_id,
            status=status,
            severity=rule.severity,
            metric_key=rule.metric_key,
            value=value,
            threshold=rule.threshold,
            triggered_at=triggered_at,
            message=message,
            context=dict(context) if context is not None else None,
        )
