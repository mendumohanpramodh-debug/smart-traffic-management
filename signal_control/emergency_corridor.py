"""Standalone emergency vehicle corridor preemption and recovery manager.

Implements a deterministic, stdlib-only preemption state machine with strict
traffic engineering safety invariants:

    NORMAL -> CLEARING_YELLOW -> CLEARING_ALL_RED -> PREEMPT_GREEN -> RECOVERING -> NORMAL

Key properties:
- Never abruptly switches green between conflicting approaches without full
  yellow + all-red clearance intervals.
- Same-lane requests while that lane is already green enter ``PREEMPT_GREEN``
  immediately without redundant clearance.
- Multi-approach priority queueing orders competing emergency vehicles by
  higher ``priority`` first, then earlier ``requested_at`` timestamp.
- Bounded ``max_hold_s`` safety timeout prevents indefinite corridor lockup.
- Starvation-compensated post-preemption recovery recommends the most-starved
  non-preempted approach for a ``recovery_boost_s`` recovery window.
- Bounded audit log records all preemption lifecycle transitions and actions.
"""

from __future__ import annotations

import math
import threading
from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

__all__ = [
    "PreemptionState",
    "EmergencyRequest",
    "PreemptionConfig",
    "PreemptionAuditEvent",
    "EmergencyPreemptionManager",
]

_MAX_TRANSITIONS_PER_TICK = 32


class PreemptionState(StrEnum):
    """Lifecycle states for emergency corridor preemption."""

    NORMAL = "NORMAL"
    CLEARING_YELLOW = "CLEARING_YELLOW"
    CLEARING_ALL_RED = "CLEARING_ALL_RED"
    PREEMPT_GREEN = "PREEMPT_GREEN"
    RECOVERING = "RECOVERING"


@dataclass(frozen=True)
class EmergencyRequest:
    """An emergency vehicle preemption request for a specific approach lane."""

    request_id: str
    lane: str
    priority: int = 1
    requested_at: float = 0.0
    vehicle_type: str = "ambulance"

    def __post_init__(self) -> None:
        if not isinstance(self.request_id, str) or not self.request_id.strip():
            raise ValueError("request_id must be a non-empty string")
        if not isinstance(self.lane, str) or not self.lane.strip():
            raise ValueError("lane must be a non-empty string")
        if isinstance(self.priority, bool) or not isinstance(self.priority, int) or self.priority < 0:
            raise ValueError("priority must be a non-negative integer")
        if isinstance(self.requested_at, bool) or not isinstance(self.requested_at, (int, float)):
            raise ValueError("requested_at must be a finite number")
        if not math.isfinite(float(self.requested_at)):
            raise ValueError("requested_at must be finite")
        if not isinstance(self.vehicle_type, str) or not self.vehicle_type.strip():
            raise ValueError("vehicle_type must be a non-empty string")

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "lane": self.lane,
            "priority": self.priority,
            "requested_at": float(self.requested_at),
            "vehicle_type": self.vehicle_type,
        }


@dataclass(frozen=True)
class PreemptionConfig:
    """Timing and safety configuration for emergency corridor preemption."""

    clearance_yellow_s: float = 3.0
    clearance_all_red_s: float = 1.0
    max_hold_s: float = 45.0
    min_hold_s: float = 8.0
    recovery_boost_s: float = 10.0
    max_audit_events: int = 200

    def __post_init__(self) -> None:
        for field_name in (
            "clearance_yellow_s",
            "clearance_all_red_s",
            "max_hold_s",
            "min_hold_s",
            "recovery_boost_s",
        ):
            val = getattr(self, field_name)
            if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(float(val)):
                raise ValueError(f"{field_name} must be a finite number")
            if float(val) < 0.0:
                raise ValueError(f"{field_name} must be >= 0")

        if float(self.max_hold_s) <= 0.0:
            raise ValueError("max_hold_s must be > 0")
        if float(self.min_hold_s) > float(self.max_hold_s):
            raise ValueError("min_hold_s must be <= max_hold_s")
        if (
            isinstance(self.max_audit_events, bool)
            or not isinstance(self.max_audit_events, int)
            or self.max_audit_events < 1
        ):
            raise ValueError("max_audit_events must be an integer >= 1")

    def to_dict(self) -> dict[str, Any]:
        return {
            "clearance_yellow_s": float(self.clearance_yellow_s),
            "clearance_all_red_s": float(self.clearance_all_red_s),
            "max_hold_s": float(self.max_hold_s),
            "min_hold_s": float(self.min_hold_s),
            "recovery_boost_s": float(self.recovery_boost_s),
            "max_audit_events": self.max_audit_events,
        }


@dataclass(frozen=True)
class PreemptionAuditEvent:
    """Immutable audit log entry for preemption lifecycle events."""

    timestamp: float
    event: str
    from_state: str
    to_state: str
    lane: str | None = None
    request_id: str | None = None
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "timestamp": float(self.timestamp),
            "event": self.event,
            "from_state": self.from_state,
            "to_state": self.to_state,
            "lane": self.lane,
            "request_id": self.request_id,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class _QueuedEntry:
    request: EmergencyRequest
    seq: int

    def sort_key(self) -> tuple[int, float, int]:
        # Higher priority wins, then earlier requested_at, then FIFO insertion order.
        return (-self.request.priority, float(self.request.requested_at), self.seq)


class EmergencyPreemptionManager:
    """Deterministic emergency corridor preemption and post-preemption recovery manager."""

    def __init__(
        self,
        lanes: Sequence[str] | Mapping[str, Any],
        config: PreemptionConfig | None = None,
        current_green_lane: str | None = None,
    ) -> None:
        if isinstance(lanes, Mapping):
            raw_lanes = list(lanes.keys())
        elif isinstance(lanes, (str, bytes)):
            raise ValueError("lanes must be a sequence or mapping of lane names")
        else:
            raw_lanes = list(lanes)

        if not raw_lanes:
            raise ValueError("lanes must contain at least one lane")

        seen: set[str] = set()
        normalized: list[str] = []
        for lane in raw_lanes:
            if not isinstance(lane, str) or not lane.strip():
                raise ValueError(f"invalid lane name: {lane!r}")
            if lane in seen:
                raise ValueError(f"duplicate lane name: {lane!r}")
            seen.add(lane)
            normalized.append(lane)

        self._lanes: tuple[str, ...] = tuple(normalized)
        self._lanes_set: frozenset[str] = frozenset(normalized)
        self._config: PreemptionConfig = config if config is not None else PreemptionConfig()
        self._lock = threading.RLock()

        if current_green_lane is not None and current_green_lane not in self._lanes_set:
            raise ValueError(f"unknown lane: {current_green_lane!r}")

        self._state: PreemptionState = PreemptionState.NORMAL
        self._normal_green_lane: str | None = current_green_lane
        self._clearing_lane: str | None = None
        self._active_request: EmergencyRequest | None = None
        self._target_request: EmergencyRequest | None = None
        self._last_preempted_lane: str | None = None
        self._recovery_lane: str | None = None

        self._queue: list[_QueuedEntry] = []
        self._seq: int = 0

        self._clock_initialized: bool = False
        self._last_now: float = 0.0
        self._phase_started_at: float = 0.0
        self._phase_until: float | None = None
        self._hold_started_at: float | None = None
        self._hold_until: float | None = None

        self._starvation_s: dict[str, float] = {lane: 0.0 for lane in self._lanes}
        self._demand: dict[str, int] = {lane: 0 for lane in self._lanes}
        self._audit: deque[PreemptionAuditEvent] = deque(maxlen=self._config.max_audit_events)

    # ------------------------------------------------------------------
    # Properties
    # ------------------------------------------------------------------
    @property
    def lanes(self) -> tuple[str, ...]:
        return self._lanes

    @property
    def config(self) -> PreemptionConfig:
        return self._config

    @property
    def state(self) -> PreemptionState:
        with self._lock:
            return self._state

    @property
    def active_request(self) -> EmergencyRequest | None:
        with self._lock:
            return self._active_request

    @property
    def target_request(self) -> EmergencyRequest | None:
        with self._lock:
            return self._target_request

    @property
    def pending_requests(self) -> list[EmergencyRequest]:
        with self._lock:
            return [entry.request for entry in self._sorted_queue()]

    @property
    def recovery_lane(self) -> str | None:
        with self._lock:
            return self._recovery_lane

    @property
    def is_preempting(self) -> bool:
        with self._lock:
            return self._state != PreemptionState.NORMAL

    @property
    def audit_log(self) -> list[PreemptionAuditEvent]:
        with self._lock:
            return list(self._audit)

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------
    def _validate_now(self, now: float) -> float:
        if isinstance(now, bool) or not isinstance(now, (int, float)) or not math.isfinite(float(now)):
            raise ValueError("now must be a finite number")
        return float(now)

    def _validate_lane(self, lane: str) -> None:
        if lane not in self._lanes_set:
            raise ValueError(f"unknown lane: {lane!r}")

    def _sorted_queue(self) -> list[_QueuedEntry]:
        return sorted(self._queue, key=lambda entry: entry.sort_key())

    def _enqueue(self, req: EmergencyRequest) -> None:
        self._seq += 1
        self._queue.append(_QueuedEntry(request=req, seq=self._seq))

    def _pop_next_request(self) -> EmergencyRequest | None:
        if not self._queue:
            return None
        best = min(self._queue, key=lambda entry: entry.sort_key())
        self._queue.remove(best)
        return best.request

    def _peek_next_request(self) -> EmergencyRequest | None:
        if not self._queue:
            return None
        return min(self._queue, key=lambda entry: entry.sort_key()).request

    def _has_request_id(self, request_id: str) -> bool:
        if self._active_request is not None and self._active_request.request_id == request_id:
            return True
        if self._target_request is not None and self._target_request.request_id == request_id:
            return True
        return any(entry.request.request_id == request_id for entry in self._queue)

    def _record_audit(
        self,
        timestamp: float,
        event: str,
        from_state: PreemptionState,
        to_state: PreemptionState,
        lane: str | None = None,
        request_id: str | None = None,
        reason: str = "",
    ) -> None:
        self._audit.append(
            PreemptionAuditEvent(
                timestamp=float(timestamp),
                event=event,
                from_state=str(from_state),
                to_state=str(to_state),
                lane=lane,
                request_id=request_id,
                reason=reason,
            )
        )

    def _current_green_lane_locked(self) -> str | None:
        if self._state == PreemptionState.PREEMPT_GREEN and self._active_request is not None:
            return self._active_request.lane
        if self._state == PreemptionState.RECOVERING:
            return self._recovery_lane
        if self._state == PreemptionState.NORMAL:
            return self._normal_green_lane
        return None

    def _advance_starvation(self, dt: float) -> None:
        if dt <= 0.0:
            return
        green = self._current_green_lane_locked()
        for lane in self._lanes:
            if lane == green:
                self._starvation_s[lane] = 0.0
            else:
                self._starvation_s[lane] += dt

    def _update_demand(self, lane_counts: Mapping[str, int] | None) -> None:
        if lane_counts is None:
            return
        for lane in self._lanes:
            if lane in lane_counts:
                self._demand[lane] = max(0, int(lane_counts[lane]))

    def _select_recovery_lane_locked(self, lane_counts: Mapping[str, int] | None = None) -> str | None:
        if not self._lanes:
            return None
        if len(self._lanes) == 1:
            return self._lanes[0]

        demand_map = dict(self._demand)
        if lane_counts is not None:
            for lane in self._lanes:
                if lane in lane_counts:
                    demand_map[lane] = max(0, int(lane_counts[lane]))

        candidates = [lane for lane in self._lanes if lane != self._last_preempted_lane]
        if not candidates:
            candidates = list(self._lanes)

        # Highest starvation wait time wins; tie-break by demand, then deterministic lane order.
        return max(
            candidates,
            key=lambda lane: (
                round(self._starvation_s.get(lane, 0.0), 6),
                demand_map.get(lane, 0),
                -self._lanes.index(lane),
            ),
        )

    # ------------------------------------------------------------------
    # State transition primitives
    # ------------------------------------------------------------------
    def _enter_clearing_yellow(
        self,
        now: float,
        clearing_lane: str | None,
        target: EmergencyRequest,
        reason: str,
    ) -> None:
        prev = self._state
        self._state = PreemptionState.CLEARING_YELLOW
        self._clearing_lane = clearing_lane
        self._active_request = None
        self._target_request = target
        self._recovery_lane = None
        self._phase_started_at = now
        self._phase_until = now + float(self._config.clearance_yellow_s)
        self._hold_started_at = None
        self._hold_until = None
        self._record_audit(
            timestamp=now,
            event="clearance_yellow_started",
            from_state=prev,
            to_state=self._state,
            lane=clearing_lane,
            request_id=target.request_id,
            reason=reason,
        )

    def _enter_clearing_all_red(self, now: float, reason: str = "yellow clearance complete") -> None:
        prev = self._state
        self._state = PreemptionState.CLEARING_ALL_RED
        self._clearing_lane = None
        self._phase_started_at = now
        self._phase_until = now + float(self._config.clearance_all_red_s)
        self._record_audit(
            timestamp=now,
            event="clearance_all_red_started",
            from_state=prev,
            to_state=self._state,
            lane=None,
            request_id=self._target_request.request_id if self._target_request else None,
            reason=reason,
        )

    def _enter_preempt_green(self, now: float, req: EmergencyRequest, reason: str) -> None:
        prev = self._state
        self._state = PreemptionState.PREEMPT_GREEN
        self._clearing_lane = None
        self._target_request = None
        self._recovery_lane = None
        self._active_request = req
        self._last_preempted_lane = req.lane
        self._normal_green_lane = req.lane
        self._phase_started_at = now
        self._phase_until = now + float(self._config.max_hold_s)
        self._hold_started_at = now
        self._hold_until = now + float(self._config.max_hold_s)
        self._starvation_s[req.lane] = 0.0
        self._record_audit(
            timestamp=now,
            event="preempt_green_granted",
            from_state=prev,
            to_state=self._state,
            lane=req.lane,
            request_id=req.request_id,
            reason=reason,
        )

    def _enter_recovering(self, now: float, reason: str) -> None:
        prev = self._state
        rec_lane = self._select_recovery_lane_locked()
        self._state = PreemptionState.RECOVERING
        self._clearing_lane = None
        self._active_request = None
        self._target_request = None
        self._recovery_lane = rec_lane
        self._normal_green_lane = rec_lane
        self._phase_started_at = now
        self._phase_until = now + float(self._config.recovery_boost_s)
        self._hold_started_at = None
        self._hold_until = None
        if rec_lane is not None:
            self._starvation_s[rec_lane] = 0.0
        self._record_audit(
            timestamp=now,
            event="recovery_started",
            from_state=prev,
            to_state=self._state,
            lane=rec_lane,
            request_id=None,
            reason=reason,
        )

    def _enter_normal(self, now: float, reason: str = "recovery complete") -> None:
        prev = self._state
        lane = self._recovery_lane or self._normal_green_lane
        self._state = PreemptionState.NORMAL
        self._clearing_lane = None
        self._active_request = None
        self._target_request = None
        self._recovery_lane = None
        self._normal_green_lane = lane
        self._phase_started_at = now
        self._phase_until = None
        self._hold_started_at = None
        self._hold_until = None
        self._record_audit(
            timestamp=now,
            event="returned_to_normal",
            from_state=prev,
            to_state=self._state,
            lane=lane,
            request_id=None,
            reason=reason,
        )

    def _transition_after_active_finished(self, now: float, finished_lane: str, reason: str) -> None:
        next_req = self._pop_next_request()
        if next_req is None:
            self._enter_recovering(now, reason=reason)
            return
        if next_req.lane == finished_lane:
            self._enter_preempt_green(now, next_req, reason="same-lane queued handoff")
        else:
            self._enter_clearing_yellow(
                now,
                clearing_lane=finished_lane,
                target=next_req,
                reason=f"{reason}; clearing for queued request {next_req.request_id}",
            )

    def _advance_to(self, now: float) -> None:
        if not self._clock_initialized:
            self._clock_initialized = True
            self._last_now = now
            self._phase_started_at = now
            return

        if now < self._last_now:
            return

        transitions = 0
        while transitions < _MAX_TRANSITIONS_PER_TICK:
            transitions += 1

            if self._state == PreemptionState.NORMAL:
                self._advance_starvation(now - self._last_now)
                self._last_now = now
                return

            if self._state == PreemptionState.CLEARING_YELLOW:
                assert self._phase_until is not None
                if now < self._phase_until:
                    self._advance_starvation(now - self._last_now)
                    self._last_now = now
                    return
                boundary = max(self._last_now, self._phase_until)
                self._advance_starvation(boundary - self._last_now)
                self._last_now = boundary
                self._enter_clearing_all_red(boundary)
                continue

            if self._state == PreemptionState.CLEARING_ALL_RED:
                assert self._phase_until is not None
                if now < self._phase_until:
                    self._advance_starvation(now - self._last_now)
                    self._last_now = now
                    return
                boundary = max(self._last_now, self._phase_until)
                self._advance_starvation(boundary - self._last_now)
                self._last_now = boundary
                target = self._target_request
                if target is None:
                    target = self._pop_next_request()
                if target is not None:
                    self._enter_preempt_green(boundary, target, reason="clearance complete")
                else:
                    self._enter_recovering(boundary, reason="clearance complete with no active target")
                continue

            if self._state == PreemptionState.PREEMPT_GREEN:
                assert self._active_request is not None
                assert self._hold_started_at is not None
                assert self._hold_until is not None

                # Determine earliest scheduled boundary: either max_hold timeout or
                # higher-priority preemption once min_hold_s has elapsed.
                next_boundary = self._hold_until
                boundary_kind = "max_hold"

                top_queued = self._peek_next_request()
                if (
                    top_queued is not None
                    and top_queued.lane != self._active_request.lane
                    and top_queued.priority > self._active_request.priority
                ):
                    preempt_at = max(
                        self._hold_started_at + float(self._config.min_hold_s),
                        float(top_queued.requested_at),
                    )
                    if preempt_at < next_boundary:
                        next_boundary = preempt_at
                        boundary_kind = "higher_priority_preempt"

                if now < next_boundary:
                    self._advance_starvation(now - self._last_now)
                    self._last_now = now
                    return

                boundary = max(self._last_now, next_boundary)
                self._advance_starvation(boundary - self._last_now)
                self._last_now = boundary

                if boundary_kind == "higher_priority_preempt":
                    displaced = self._active_request
                    winner = self._pop_next_request()
                    assert winner is not None
                    self._enqueue(displaced)
                    self._record_audit(
                        timestamp=boundary,
                        event="request_preempted_by_higher_priority",
                        from_state=self._state,
                        to_state=PreemptionState.CLEARING_YELLOW,
                        lane=displaced.lane,
                        request_id=displaced.request_id,
                        reason=f"displaced by {winner.request_id} (priority {winner.priority} > {displaced.priority})",
                    )
                    self._enter_clearing_yellow(
                        boundary,
                        clearing_lane=displaced.lane,
                        target=winner,
                        reason=f"higher-priority preemption by {winner.request_id}",
                    )
                    continue

                # max_hold_s auto-release safety timeout
                expired = self._active_request
                self._record_audit(
                    timestamp=boundary,
                    event="max_hold_auto_release",
                    from_state=self._state,
                    to_state=self._state,
                    lane=expired.lane,
                    request_id=expired.request_id,
                    reason=f"max_hold_s ({self._config.max_hold_s}s) exceeded",
                )
                self._transition_after_active_finished(
                    boundary,
                    finished_lane=expired.lane,
                    reason="max_hold_s auto-release",
                )
                continue

            if self._state == PreemptionState.RECOVERING:
                assert self._phase_until is not None
                if now < self._phase_until:
                    self._advance_starvation(now - self._last_now)
                    self._last_now = now
                    return
                boundary = max(self._last_now, self._phase_until)
                self._advance_starvation(boundary - self._last_now)
                self._last_now = boundary
                self._enter_normal(boundary, reason="recovery boost complete")
                continue

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------
    def request(
        self,
        req: EmergencyRequest,
        now: float | None = None,
        current_green_lane: str | None = None,
    ) -> PreemptionState:
        """Register an emergency vehicle preemption request and advance the state machine."""
        if not isinstance(req, EmergencyRequest):
            raise TypeError("req must be an EmergencyRequest instance")

        with self._lock:
            self._validate_lane(req.lane)
            if current_green_lane is not None:
                self._validate_lane(current_green_lane)

            event_now = self._validate_now(req.requested_at if now is None else now)

            if current_green_lane is not None and self._state == PreemptionState.NORMAL:
                self._normal_green_lane = current_green_lane

            self._advance_to(event_now)

            if self._has_request_id(req.request_id):
                raise ValueError(f"duplicate request_id: {req.request_id!r}")

            self._record_audit(
                timestamp=event_now,
                event="request_received",
                from_state=self._state,
                to_state=self._state,
                lane=req.lane,
                request_id=req.request_id,
                reason=f"{req.vehicle_type} priority={req.priority}",
            )

            if self._state == PreemptionState.NORMAL:
                if self._normal_green_lane == req.lane:
                    self._enter_preempt_green(
                        event_now,
                        req,
                        reason="same-lane immediate hold without redundant clearance",
                    )
                else:
                    self._enter_clearing_yellow(
                        event_now,
                        clearing_lane=self._normal_green_lane,
                        target=req,
                        reason="conflicting approach requires yellow+all-red clearance",
                    )
                return self._state

            if self._state == PreemptionState.RECOVERING:
                if self._recovery_lane == req.lane:
                    self._enter_preempt_green(
                        event_now,
                        req,
                        reason="same-lane immediate hold during recovery",
                    )
                else:
                    self._enter_clearing_yellow(
                        event_now,
                        clearing_lane=self._recovery_lane,
                        target=req,
                        reason="clearing recovery lane for emergency approach",
                    )
                return self._state

            if self._state in (PreemptionState.CLEARING_YELLOW, PreemptionState.CLEARING_ALL_RED):
                if self._target_request is None:
                    self._target_request = req
                else:
                    # Compare incoming request against current clearance target;
                    # higher priority (or earlier timestamp on equal priority) wins
                    # while keeping the in-progress clearance intact.
                    incoming_key = (-req.priority, float(req.requested_at))
                    target_key = (-self._target_request.priority, float(self._target_request.requested_at))
                    if incoming_key < target_key:
                        displaced = self._target_request
                        self._enqueue(displaced)
                        self._target_request = req
                        self._record_audit(
                            timestamp=event_now,
                            event="clearance_retargeted",
                            from_state=self._state,
                            to_state=self._state,
                            lane=req.lane,
                            request_id=req.request_id,
                            reason=f"higher-precedence target replaced {displaced.request_id}",
                        )
                    else:
                        self._enqueue(req)
                return self._state

            # Currently in PREEMPT_GREEN
            self._enqueue(req)
            # Re-evaluate immediately in case min_hold_s has already elapsed and req has higher priority.
            self._advance_to(event_now)
            return self._state

    def release(self, request_id: str, now: float) -> bool:
        """Manually release an active/target preemption request or cancel a queued one."""
        with self._lock:
            event_now = self._validate_now(now)
            self._advance_to(event_now)

            # Check active request in PREEMPT_GREEN
            if self._active_request is not None and self._active_request.request_id == request_id:
                released = self._active_request
                self._record_audit(
                    timestamp=event_now,
                    event="request_released",
                    from_state=self._state,
                    to_state=self._state,
                    lane=released.lane,
                    request_id=released.request_id,
                    reason="manual release",
                )
                self._transition_after_active_finished(
                    event_now,
                    finished_lane=released.lane,
                    reason="manual release",
                )
                return True

            # Check target request during clearance
            if self._target_request is not None and self._target_request.request_id == request_id:
                cancelled = self._target_request
                self._target_request = self._pop_next_request()
                self._record_audit(
                    timestamp=event_now,
                    event="target_released_during_clearance",
                    from_state=self._state,
                    to_state=self._state,
                    lane=cancelled.lane,
                    request_id=cancelled.request_id,
                    reason="manual release during clearance",
                )
                return True

            # Check pending queue
            for idx, entry in enumerate(self._queue):
                if entry.request.request_id == request_id:
                    removed = self._queue.pop(idx).request
                    self._record_audit(
                        timestamp=event_now,
                        event="queued_request_cancelled",
                        from_state=self._state,
                        to_state=self._state,
                        lane=removed.lane,
                        request_id=removed.request_id,
                        reason="manual release from queue",
                    )
                    return True

            return False

    def tick(
        self,
        now: float,
        current_green_lane: str | None = None,
        lane_counts: Mapping[str, int] | None = None,
    ) -> PreemptionState:
        """Advance the preemption state machine to ``now``."""
        with self._lock:
            event_now = self._validate_now(now)
            if current_green_lane is not None:
                self._validate_lane(current_green_lane)
            self._update_demand(lane_counts)
            if current_green_lane is not None and self._state == PreemptionState.NORMAL:
                self._normal_green_lane = current_green_lane
            self._advance_to(event_now)
            return self._state

    def recommend_recovery_lane(self, lane_counts: Mapping[str, int] | None = None) -> str | None:
        """Recommend the post-preemption recovery lane based on starvation and demand."""
        with self._lock:
            return self._select_recovery_lane_locked(lane_counts=lane_counts)

    def _signal_aspects_locked(self) -> dict[str, str]:
        aspects = {lane: "RED" for lane in self._lanes}
        if self._state == PreemptionState.CLEARING_YELLOW:
            if self._clearing_lane is not None:
                aspects[self._clearing_lane] = "YELLOW"
        elif self._state == PreemptionState.CLEARING_ALL_RED:
            pass  # All lanes RED
        elif self._state == PreemptionState.PREEMPT_GREEN:
            if self._active_request is not None:
                aspects[self._active_request.lane] = "GREEN"
        elif self._state == PreemptionState.RECOVERING:
            if self._recovery_lane is not None:
                aspects[self._recovery_lane] = "GREEN"
        elif self._state == PreemptionState.NORMAL:
            if self._normal_green_lane is not None:
                aspects[self._normal_green_lane] = "GREEN"
        return aspects

    def status(self, now: float | None = None) -> dict[str, Any]:
        """Return a read-only, JSON-serializable snapshot of preemption status."""
        with self._lock:
            ref_now = self._last_now if now is None else self._validate_now(now)

            phase_remaining_s = 0.0
            if self._phase_until is not None:
                phase_remaining_s = max(0.0, self._phase_until - ref_now)

            hold_elapsed_s = 0.0
            hold_remaining_s = 0.0
            if self._state == PreemptionState.PREEMPT_GREEN and self._hold_started_at is not None:
                hold_elapsed_s = max(0.0, ref_now - self._hold_started_at)
                if self._hold_until is not None:
                    hold_remaining_s = max(0.0, self._hold_until - ref_now)

            queued = [entry.request.to_dict() for entry in self._sorted_queue()]
            active_lane = self._current_green_lane_locked()

            return {
                "state": str(self._state),
                "preempting": self._state != PreemptionState.NORMAL,
                "now": float(ref_now),
                "lanes": list(self._lanes),
                "active_lane": active_lane,
                "clearing_lane": self._clearing_lane,
                "target_lane": self._target_request.lane if self._target_request else None,
                "recovery_lane": self._recovery_lane,
                "recommended_recovery_lane": self._select_recovery_lane_locked(),
                "signal_aspects": self._signal_aspects_locked(),
                "active_request": self._active_request.to_dict() if self._active_request else None,
                "target_request": self._target_request.to_dict() if self._target_request else None,
                "queued_requests": queued,
                "queue_depth": len(queued),
                "phase_started_at": float(self._phase_started_at),
                "phase_until": float(self._phase_until) if self._phase_until is not None else None,
                "phase_remaining_s": round(phase_remaining_s, 3),
                "hold_elapsed_s": round(hold_elapsed_s, 3),
                "hold_remaining_s": round(hold_remaining_s, 3),
                "starvation_seconds": {
                    lane: round(self._starvation_s[lane], 3) for lane in self._lanes
                },
                "config": self._config.to_dict(),
                "audit_log": [event.to_dict() for event in self._audit],
                "audit_log_size": len(self._audit),
            }
