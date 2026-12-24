"""Standalone fail-safe conflict monitor and flashing-red / all-red fallback.

This module implements a NEMA/MUTCD-style traffic signal conflict monitor and
watchdog that runs independently of the adaptive signal scheduler:

    NORMAL ──(conflict / watchdog timeout / fault threshold)──► ALL_RED_HOLD
                                                                      │
                                                    (all_red_transition_s elapsed)
                                                                      ▼
                                                                FLASHING_RED
                                                                      │
                                                       (explicit operator reset)
                                                                      ▼
                                                                    NORMAL

Once tripped, the fail-safe state is *latched* and ignores automatic recovery
attempts (valid signal states, resumed heartbeats, or cleared fault counters)
until an operator explicitly invokes :meth:`SignalConflictMonitor.reset` with
a non-empty operator identifier and reason.
"""

from __future__ import annotations

import logging
import math
import threading
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from itertools import combinations
from typing import Any

logger = logging.getLogger("traffic.signal.failsafe")

_ACTIVE_INDICATIONS = frozenset({"GREEN", "YELLOW"})


class FailsafeState(str, Enum):
    """Operating states of the fail-safe conflict monitor."""

    NORMAL = "NORMAL"
    ALL_RED_HOLD = "ALL_RED_HOLD"
    FLASHING_RED = "FLASHING_RED"


@dataclass(frozen=True)
class FailsafeConfig:
    """Configuration parameters for :class:`SignalConflictMonitor`."""

    heartbeat_timeout_s: float = 10.0
    all_red_transition_s: float = 2.0
    flash_period_s: float = 1.0
    max_consecutive_faults: int = 3

    def __post_init__(self) -> None:
        if not math.isfinite(self.heartbeat_timeout_s) or self.heartbeat_timeout_s <= 0:
            raise ValueError("heartbeat_timeout_s must be a finite number > 0")
        if not math.isfinite(self.all_red_transition_s) or self.all_red_transition_s < 0:
            raise ValueError("all_red_transition_s must be a finite number >= 0")
        if not math.isfinite(self.flash_period_s) or self.flash_period_s <= 0:
            raise ValueError("flash_period_s must be a finite number > 0")
        if isinstance(self.max_consecutive_faults, bool) or not isinstance(self.max_consecutive_faults, int) or self.max_consecutive_faults < 1:
            raise ValueError("max_consecutive_faults must be an integer >= 1")


class SignalConflictMonitor:
    """Independent conflict monitor, heartbeat watchdog, and fail-safe latch."""

    def __init__(
        self,
        lanes: Iterable[str],
        config: FailsafeConfig | None = None,
        *,
        conflict_pairs: Iterable[tuple[str, str]] | None = None,
        lock: threading.RLock | None = None,
        max_history: int = 100,
    ) -> None:
        normalized_lanes: list[str] = []
        seen: set[str] = set()
        for lane in lanes:
            if not isinstance(lane, str) or not lane.strip():
                raise ValueError(f"lane name must be a non-empty string, got {lane!r}")
            name = lane.strip()
            if name not in seen:
                seen.add(name)
                normalized_lanes.append(name)
        if not normalized_lanes:
            raise ValueError("lanes must contain at least one lane")

        if isinstance(max_history, bool) or not isinstance(max_history, int) or max_history < 1:
            raise ValueError("max_history must be an integer >= 1")

        self.lanes: tuple[str, ...] = tuple(normalized_lanes)
        self._lane_set: frozenset[str] = frozenset(self.lanes)
        self.config: FailsafeConfig = config if config is not None else FailsafeConfig()
        self._lock: threading.RLock = lock if lock is not None else threading.RLock()
        self._max_history: int = max_history

        if conflict_pairs is None:
            self._conflict_pairs: tuple[tuple[str, str], ...] = tuple(combinations(self.lanes, 2))
        else:
            pairs: list[tuple[str, str]] = []
            seen_pairs: set[frozenset[str]] = set()
            for lane_a, lane_b in conflict_pairs:
                if lane_a not in self._lane_set or lane_b not in self._lane_set:
                    raise ValueError(f"conflict pair ({lane_a!r}, {lane_b!r}) references unknown lane")
                if lane_a == lane_b:
                    continue
                key = frozenset((lane_a, lane_b))
                if key not in seen_pairs:
                    seen_pairs.add(key)
                    pairs.append((lane_a, lane_b))
            self._conflict_pairs = tuple(pairs)

        self._state: FailsafeState = FailsafeState.NORMAL
        self._latched: bool = False
        self._tripped_at: float | None = None
        self._trip_trigger: str | None = None
        self._trip_reason: str | None = None
        self._last_heartbeat_at: float | None = None
        self._consecutive_faults: int = 0
        self._fault_history: list[dict[str, Any]] = []
        self._audit_log: list[dict[str, Any]] = []

    # ------------------------------------------------------------------
    @staticmethod
    def _resolve_now(now: float | None) -> float:
        value = time.monotonic() if now is None else float(now)
        if not math.isfinite(value):
            raise ValueError("now must be a finite number")
        return value

    @staticmethod
    def _extract_indication(raw: Any) -> str:
        if isinstance(raw, Mapping):
            raw = raw.get("state", "")
        if not isinstance(raw, str):
            raise ValueError(f"signal indication must be a string, got {raw!r}")
        return raw.strip().upper()

    def _append_fault_locked(self, entry: dict[str, Any]) -> None:
        self._fault_history.append(entry)
        if len(self._fault_history) > self._max_history:
            del self._fault_history[: len(self._fault_history) - self._max_history]

    def _append_audit_locked(self, entry: dict[str, Any]) -> None:
        self._audit_log.append(entry)
        if len(self._audit_log) > self._max_history:
            del self._audit_log[: len(self._audit_log) - self._max_history]

    def _advance_state_locked(self, now: float) -> FailsafeState:
        if self._state == FailsafeState.ALL_RED_HOLD and self._tripped_at is not None:
            if (now - self._tripped_at) >= self.config.all_red_transition_s:
                self._state = FailsafeState.FLASHING_RED
        return self._state

    def _trip_locked(
        self,
        trigger: str,
        reason: str,
        now: float,
        *,
        details: dict[str, Any] | None = None,
        record_history: bool = True,
    ) -> FailsafeState:
        if record_history:
            entry: dict[str, Any] = {
                "trigger": trigger,
                "reason": reason,
                "timestamp": now,
                "latched": True,
            }
            if details:
                entry["details"] = details
            self._append_fault_locked(entry)

        if not self._latched:
            self._latched = True
            self._tripped_at = now
            self._trip_trigger = trigger
            self._trip_reason = reason
            if self.config.all_red_transition_s <= 0:
                self._state = FailsafeState.FLASHING_RED
            else:
                self._state = FailsafeState.ALL_RED_HOLD
            logger.error("failsafe latched (%s): %s", trigger, reason)
            return self._state

        return self._advance_state_locked(now)

    # ------------------------------------------------------------------
    @property
    def state(self) -> FailsafeState:
        with self._lock:
            return self._state

    @property
    def is_latched(self) -> bool:
        with self._lock:
            return self._latched

    # ------------------------------------------------------------------
    def check_signal_states(
        self,
        states_by_lane: Mapping[str, Any],
        now: float | None = None,
    ) -> FailsafeState:
        """Inspect current per-lane signal indications for illegal conflicts.

        Detects simultaneous ``GREEN`` (or ``GREEN`` + ``YELLOW`` / ``YELLOW`` +
        ``YELLOW``) indications on any conflicting lane pair and immediately
        latches fail-safe (``ALL_RED_HOLD`` -> ``FLASHING_RED``).
        """
        ts = self._resolve_now(now)
        normalized: dict[str, str] = {}
        for lane, raw_state in states_by_lane.items():
            if lane not in self._lane_set:
                raise ValueError(f"unknown lane {lane!r}")
            normalized[lane] = self._extract_indication(raw_state)

        with self._lock:
            conflicts: list[dict[str, str]] = []
            for lane_a, lane_b in self._conflict_pairs:
                state_a = normalized.get(lane_a, "RED")
                state_b = normalized.get(lane_b, "RED")
                if state_a in _ACTIVE_INDICATIONS and state_b in _ACTIVE_INDICATIONS:
                    conflicts.append(
                        {
                            "lane_a": lane_a,
                            "state_a": state_a,
                            "lane_b": lane_b,
                            "state_b": state_b,
                        }
                    )

            if conflicts:
                summary = ", ".join(
                    f"{c['lane_a']}={c['state_a']} vs {c['lane_b']}={c['state_b']}"
                    for c in conflicts
                )
                return self._trip_locked(
                    "conflict",
                    f"conflicting active signal indications detected: {summary}",
                    ts,
                    details={"conflicts": conflicts},
                )

            return self._advance_state_locked(ts)

    def heartbeat(self, now: float | None = None) -> FailsafeState:
        """Record a healthy control-loop heartbeat timestamp.

        A heartbeat refreshes the watchdog timer but never clears an already
        latched fail-safe state.
        """
        ts = self._resolve_now(now)
        with self._lock:
            self._last_heartbeat_at = ts
            return self._advance_state_locked(ts)

    def check_watchdog(self, now: float | None = None) -> FailsafeState:
        """Verify that the control-loop heartbeat has not exceeded timeout."""
        ts = self._resolve_now(now)
        with self._lock:
            if self._last_heartbeat_at is None:
                self._last_heartbeat_at = ts
                return self._advance_state_locked(ts)

            elapsed = ts - self._last_heartbeat_at
            if elapsed > self.config.heartbeat_timeout_s:
                return self._trip_locked(
                    "watchdog_timeout",
                    f"control loop heartbeat timeout ({elapsed:.3f}s > {self.config.heartbeat_timeout_s:.3f}s)",
                    ts,
                    details={
                        "elapsed_s": round(elapsed, 6),
                        "timeout_s": self.config.heartbeat_timeout_s,
                    },
                )

            return self._advance_state_locked(ts)

    def record_fault(self, reason: str, now: float | None = None) -> FailsafeState:
        """Record a pipeline/sensor fault and trip fail-safe at threshold."""
        ts = self._resolve_now(now)
        reason_text = reason.strip() if isinstance(reason, str) and reason.strip() else "unspecified fault"

        with self._lock:
            self._consecutive_faults += 1
            tripped = self._consecutive_faults >= self.config.max_consecutive_faults
            self._append_fault_locked(
                {
                    "trigger": "consecutive_faults" if tripped else "fault",
                    "reason": reason_text,
                    "timestamp": ts,
                    "consecutive_faults": self._consecutive_faults,
                    "latched": tripped or self._latched,
                }
            )
            if tripped:
                return self._trip_locked(
                    "consecutive_faults",
                    f"consecutive fault threshold reached ({self._consecutive_faults}/{self.config.max_consecutive_faults}): {reason_text}",
                    ts,
                    record_history=False,
                )
            return self._advance_state_locked(ts)

    def clear_consecutive_faults(self) -> None:
        """Reset consecutive fault streak after a healthy cycle (does not clear latch)."""
        with self._lock:
            if not self._latched:
                self._consecutive_faults = 0

    def lamp_outputs(self, now: float | None = None) -> dict[str, str]:
        """Return per-lane fail-safe lamp indications for timestamp ``now``.

        Returns:
            - ``{lane: "NORMAL"}`` while in :attr:`FailsafeState.NORMAL`.
            - ``{lane: "ALL_RED"}`` during :attr:`FailsafeState.ALL_RED_HOLD`.
            - ``{lane: "FLASH_RED_ON"}`` / ``{lane: "FLASH_RED_OFF"}`` alternating
              at 50% duty cycle with period ``flash_period_s`` during
              :attr:`FailsafeState.FLASHING_RED`.
        """
        ts = self._resolve_now(now)
        with self._lock:
            state = self._advance_state_locked(ts)
            if state == FailsafeState.NORMAL:
                indication = "NORMAL"
            elif state == FailsafeState.ALL_RED_HOLD:
                indication = "ALL_RED"
            else:
                tripped_at = ts if self._tripped_at is None else self._tripped_at
                flash_start = tripped_at + self.config.all_red_transition_s
                elapsed_in_flash = max(0.0, ts - flash_start)
                half_period = self.config.flash_period_s / 2.0
                half_cycle_index = int(math.floor((elapsed_in_flash + 1e-9) / half_period))
                indication = "FLASH_RED_ON" if (half_cycle_index % 2 == 0) else "FLASH_RED_OFF"
            return {lane: indication for lane in self.lanes}

    def reset(
        self,
        operator: str,
        reason: str,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Explicitly clear a latched fail-safe state and record an audit entry.

        Both ``operator`` and ``reason`` must be non-empty strings.
        """
        if not isinstance(operator, str) or not operator.strip():
            raise ValueError("operator must be a non-empty string")
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("reason must be a non-empty string")

        ts = self._resolve_now(now)
        operator_clean = operator.strip()
        reason_clean = reason.strip()

        with self._lock:
            prev_state = self._advance_state_locked(ts)
            was_latched = self._latched
            entry: dict[str, Any] = {
                "action": "failsafe_reset",
                "operator": operator_clean,
                "reason": reason_clean,
                "previous_state": prev_state.value,
                "was_latched": was_latched,
                "previous_trip_trigger": self._trip_trigger,
                "previous_trip_reason": self._trip_reason,
                "timestamp": ts,
                "recorded_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            }
            self._append_audit_locked(entry)

            self._state = FailsafeState.NORMAL
            self._latched = False
            self._tripped_at = None
            self._trip_trigger = None
            self._trip_reason = None
            self._consecutive_faults = 0
            self._last_heartbeat_at = ts

            logger.info(
                "failsafe reset by operator=%s (previous_state=%s, reason=%s)",
                operator_clean,
                prev_state.value,
                reason_clean,
            )
            return dict(entry)

    def status(self, now: float | None = None) -> dict[str, Any]:
        """Return a JSON-serializable health, state, and fault history summary."""
        ts = self._resolve_now(now)
        with self._lock:
            state = self._advance_state_locked(ts)
            outputs = self.lamp_outputs(ts)
            if state == FailsafeState.ALL_RED_HOLD and self._tripped_at is not None:
                all_red_remaining = max(0.0, (self._tripped_at + self.config.all_red_transition_s) - ts)
            else:
                all_red_remaining = 0.0

            heartbeat_age = (
                max(0.0, ts - self._last_heartbeat_at)
                if self._last_heartbeat_at is not None
                else None
            )

            return {
                "state": state.value,
                "healthy": state == FailsafeState.NORMAL and not self._latched,
                "latched": self._latched,
                "lanes": list(self.lanes),
                "lamp_outputs": outputs,
                "tripped_at": self._tripped_at,
                "trip_trigger": self._trip_trigger,
                "trip_reason": self._trip_reason,
                "all_red_remaining_s": round(all_red_remaining, 6),
                "last_heartbeat_at": self._last_heartbeat_at,
                "heartbeat_age_s": round(heartbeat_age, 6) if heartbeat_age is not None else None,
                "consecutive_faults": self._consecutive_faults,
                "config": {
                    "heartbeat_timeout_s": self.config.heartbeat_timeout_s,
                    "all_red_transition_s": self.config.all_red_transition_s,
                    "flash_period_s": self.config.flash_period_s,
                    "max_consecutive_faults": self.config.max_consecutive_faults,
                },
                "fault_history": [dict(item) for item in self._fault_history],
                "audit_log": [dict(item) for item in self._audit_log],
            }


__all__ = [
    "FailsafeConfig",
    "FailsafeState",
    "SignalConflictMonitor",
]
