"""Standalone pedestrian crossing phase controller.

Implements MUTCD/ADA-aligned pedestrian clearance timing, idempotent push-button
call latching, vehicle-conflict interlocking, and deterministic phase transitions:

    DONT_WALK -> WALK -> FLASHING_DONT_WALK -> DONT_WALK

This module is strictly stdlib-only and designed to operate independently or
alongside a vehicle signal controller without modifying vehicle scheduling.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from enum import Enum
import math
import threading
import time
from typing import Any


class PedestrianSignalState(str, Enum):
    """Signal indications for a pedestrian crosswalk."""

    DONT_WALK = "DONT_WALK"
    WALK = "WALK"
    FLASHING_DONT_WALK = "FLASHING_DONT_WALK"


def _validate_finite_float(name: str, value: float, *, allow_zero: bool = False) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number, got {value!r}")
    numeric = float(value)
    if not math.isfinite(numeric):
        raise ValueError(f"{name} must be finite, got {value!r}")
    if allow_zero:
        if numeric < 0.0:
            raise ValueError(f"{name} must be >= 0, got {numeric}")
    else:
        if numeric <= 0.0:
            raise ValueError(f"{name} must be > 0, got {numeric}")
    return numeric


def _validate_lane_iterable(name: str, lanes: Iterable[str]) -> tuple[str, ...]:
    if isinstance(lanes, (str, bytes)):
        raise ValueError(f"{name} must be an iterable of lane names, not a string/bytes")
    try:
        iterator = iter(lanes)
    except TypeError as exc:
        raise ValueError(f"{name} must be an iterable of lane names") from exc

    cleaned: list[str] = []
    seen: set[str] = set()
    for lane in iterator:
        if not isinstance(lane, str) or not lane.strip():
            raise ValueError(f"{name} entries must be non-empty strings, got {lane!r}")
        if lane not in seen:
            seen.add(lane)
            cleaned.append(lane)
    return tuple(cleaned)


def compute_clearance_seconds(
    length_m: float,
    walking_speed_mps: float = 1.1,
    buffer_seconds: float = 2.0,
) -> float:
    """Compute MUTCD/ADA pedestrian clearance (FLASHING_DONT_WALK) duration.

    Per MUTCD Section 4E.06 / 4I.06 guidance, pedestrian clearance time equals
    crosswalk length divided by design walking speed (default 1.1 m/s, ~3.5 ft/s)
    plus an optional clearance buffer interval (default 2.0 s).
    """
    length = _validate_finite_float("length_m", length_m, allow_zero=False)
    speed = _validate_finite_float("walking_speed_mps", walking_speed_mps, allow_zero=False)
    buffer = _validate_finite_float("buffer_seconds", buffer_seconds, allow_zero=True)
    return (length / speed) + buffer


@dataclass(frozen=True)
class CrosswalkConfig:
    """Validated static configuration for a single pedestrian crosswalk."""

    crosswalk_id: str
    conflicting_lanes: tuple[str, ...]
    crosswalk_length_m: float = 12.0
    walk_seconds: float = 7.0
    walking_speed_mps: float = 1.1
    buffer_seconds: float = 2.0

    def __post_init__(self) -> None:
        if not isinstance(self.crosswalk_id, str) or not self.crosswalk_id.strip():
            raise ValueError(f"crosswalk_id must be a non-empty string, got {self.crosswalk_id!r}")
        lanes = _validate_lane_iterable("conflicting_lanes", self.conflicting_lanes)
        length = _validate_finite_float("crosswalk_length_m", self.crosswalk_length_m, allow_zero=False)
        walk = _validate_finite_float("walk_seconds", self.walk_seconds, allow_zero=False)
        speed = _validate_finite_float("walking_speed_mps", self.walking_speed_mps, allow_zero=False)
        buffer = _validate_finite_float("buffer_seconds", self.buffer_seconds, allow_zero=True)

        object.__setattr__(self, "conflicting_lanes", lanes)
        object.__setattr__(self, "crosswalk_length_m", length)
        object.__setattr__(self, "walk_seconds", walk)
        object.__setattr__(self, "walking_speed_mps", speed)
        object.__setattr__(self, "buffer_seconds", buffer)

    @property
    def clearance_seconds(self) -> float:
        """Computed FLASHING_DONT_WALK clearance duration in seconds."""
        return compute_clearance_seconds(
            self.crosswalk_length_m,
            self.walking_speed_mps,
            self.buffer_seconds,
        )


@dataclass
class _CrosswalkRuntime:
    config: CrosswalkConfig
    clearance_seconds: float
    state: PedestrianSignalState = PedestrianSignalState.DONT_WALK
    requested: bool = False
    requested_at: float | None = None
    phase_started_at: float | None = None
    phase_until: float | None = None
    served_count: int = 0


class PedestrianPhaseController:
    """Thread-safe, deterministic controller for intersection pedestrian phases."""

    def __init__(
        self,
        crosswalks: Iterable[CrosswalkConfig],
        *,
        lock: threading.RLock | None = None,
    ) -> None:
        if isinstance(crosswalks, (str, bytes)):
            raise ValueError("crosswalks must be an iterable of CrosswalkConfig")
        try:
            items = list(crosswalks)
        except TypeError as exc:
            raise ValueError("crosswalks must be an iterable of CrosswalkConfig") from exc

        if not items:
            raise ValueError("crosswalks must contain at least one CrosswalkConfig")

        self._lock = lock if lock is not None else threading.RLock()
        self._crosswalks: dict[str, _CrosswalkRuntime] = {}
        for cfg in items:
            if not isinstance(cfg, CrosswalkConfig):
                raise ValueError(f"expected CrosswalkConfig, got {type(cfg).__name__}")
            if cfg.crosswalk_id in self._crosswalks:
                raise ValueError(f"duplicate crosswalk_id {cfg.crosswalk_id!r}")
            self._crosswalks[cfg.crosswalk_id] = _CrosswalkRuntime(
                config=cfg,
                clearance_seconds=cfg.clearance_seconds,
            )

    def _resolve_now(self, now: float | None) -> float:
        if now is None:
            return time.monotonic()
        if isinstance(now, bool) or not isinstance(now, (int, float)):
            raise ValueError(f"now must be a finite number or None, got {now!r}")
        ts = float(now)
        if not math.isfinite(ts):
            raise ValueError(f"now must be finite, got {now!r}")
        return ts

    def _get_runtime(self, crosswalk_id: str) -> _CrosswalkRuntime:
        runtime = self._crosswalks.get(crosswalk_id)
        if runtime is None:
            raise ValueError(f"unknown crosswalk {crosswalk_id!r}")
        return runtime

    def _advance_runtime(self, rt: _CrosswalkRuntime, now: float) -> None:
        if rt.state is PedestrianSignalState.WALK:
            if rt.phase_until is not None and now >= rt.phase_until:
                fdw_start = rt.phase_until
                rt.state = PedestrianSignalState.FLASHING_DONT_WALK
                rt.phase_started_at = fdw_start
                rt.phase_until = fdw_start + rt.clearance_seconds

        if rt.state is PedestrianSignalState.FLASHING_DONT_WALK:
            if rt.phase_until is not None and now >= rt.phase_until:
                rt.state = PedestrianSignalState.DONT_WALK
                rt.phase_started_at = rt.phase_until
                rt.phase_until = None
                rt.served_count += 1

    def request_crossing(self, crosswalk_id: str, now: float | None = None) -> bool:
        """Latch a pedestrian push-button request idempotently.

        Returns ``True`` if a new request was latched, or ``False`` if a request
        was already latched or the crosswalk is currently in ``WALK``.
        """
        with self._lock:
            rt = self._get_runtime(crosswalk_id)
            ts = self._resolve_now(now)
            self._advance_runtime(rt, ts)

            if rt.state is PedestrianSignalState.WALK:
                return False
            if rt.requested:
                return False

            rt.requested = True
            rt.requested_at = ts
            return True

    def can_serve(self, crosswalk_id: str, active_green_lanes: Iterable[str]) -> bool:
        """Return ``True`` iff no conflicting vehicle lane is currently green."""
        with self._lock:
            rt = self._get_runtime(crosswalk_id)
            active = set(_validate_lane_iterable("active_green_lanes", active_green_lanes))
            return all(lane not in active for lane in rt.config.conflicting_lanes)

    def start_crossing(
        self,
        crosswalk_id: str,
        now: float | None = None,
        *,
        active_green_lanes: Iterable[str] | None = None,
    ) -> bool:
        """Start the ``WALK`` interval for ``crosswalk_id``.

        If ``active_green_lanes`` is provided, enforces the conflict interlock and
        raises ``ValueError`` when any conflicting vehicle lane is green.
        Returns ``True`` if ``WALK`` started, or ``False`` if the crosswalk is
        already in ``WALK`` or ``FLASHING_DONT_WALK``.
        """
        with self._lock:
            rt = self._get_runtime(crosswalk_id)
            ts = self._resolve_now(now)
            self._advance_runtime(rt, ts)

            if active_green_lanes is not None and not self.can_serve(crosswalk_id, active_green_lanes):
                raise ValueError(
                    f"cannot serve crosswalk {crosswalk_id!r}: conflicting vehicle lane is green"
                )

            if rt.state is not PedestrianSignalState.DONT_WALK:
                return False

            rt.state = PedestrianSignalState.WALK
            rt.requested = False
            rt.requested_at = None
            rt.phase_started_at = ts
            rt.phase_until = ts + rt.config.walk_seconds
            return True

    def step(self, now: float | None = None) -> dict[str, Any]:
        """Advance all crosswalk phase timers to ``now`` and return status."""
        with self._lock:
            ts = self._resolve_now(now)
            for rt in self._crosswalks.values():
                self._advance_runtime(rt, ts)
            return self._build_status_locked(ts)

    def status(self, now: float | None = None) -> dict[str, Any]:
        """Return a JSON-serializable snapshot of all crosswalk states at ``now``."""
        with self._lock:
            ts = self._resolve_now(now)
            return self._build_status_locked(ts)

    def _build_status_locked(self, now: float) -> dict[str, Any]:
        crosswalks_status: dict[str, dict[str, Any]] = {}
        active_crosswalks: list[str] = []
        pending_requests: list[str] = []

        for cid, rt in self._crosswalks.items():
            if rt.state is PedestrianSignalState.DONT_WALK or rt.phase_until is None:
                remaining = 0.0
            else:
                phase_duration = (
                    rt.config.walk_seconds
                    if rt.state is PedestrianSignalState.WALK
                    else rt.clearance_seconds
                )
                remaining = min(phase_duration, max(0.0, rt.phase_until - now))

            if rt.state is not PedestrianSignalState.DONT_WALK:
                active_crosswalks.append(cid)
            if rt.requested:
                pending_requests.append(cid)

            crosswalks_status[cid] = {
                "crosswalk_id": cid,
                "state": rt.state.value,
                "remaining_seconds": remaining,
                "requested": rt.requested,
                "requested_at": rt.requested_at,
                "walk_seconds": rt.config.walk_seconds,
                "clearance_seconds": rt.clearance_seconds,
                "conflicting_lanes": list(rt.config.conflicting_lanes),
                "served_count": rt.served_count,
            }

        return {
            "crosswalks": crosswalks_status,
            "active_crosswalks": active_crosswalks,
            "pending_requests": pending_requests,
        }
