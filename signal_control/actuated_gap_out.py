"""Traffic-actuated gap-out and max-out phase termination controller.

Implements NEMA-style volume-density green phase termination logic:

- Minimum green protection (``min_green_hold``) guarantees a phase stays green
  for at least ``min_green_s`` regardless of vehicle gaps or conflicting calls.
- Rest-in-green (``no_conflicting_demand``) holds the active green phase when
  no conflicting movement has waiting demand.
- Volume-density gap reduction linearly tightens the allowable headway from
  ``initial_passage_s`` down to ``min_gap_s`` over ``time_to_reduce_s``
  starting after ``time_before_reduction_s`` of green elapsed time.
- Gap-out (``gap_out``) terminates the phase once the elapsed headway since
  the last vehicle actuation reaches or exceeds the current allowable gap.
- Max-out (``max_out``) enforces a hard upper bound of ``max_green_s`` under
  continuous vehicle arrivals when conflicting demand is present.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Literal

TerminationReason = Literal[
    "min_green_hold",
    "active_flow",
    "no_conflicting_demand",
    "gap_out",
    "max_out",
]


def _validate_finite_number(name: str, value: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number, got {value!r}")
    numeric = float(value)
    if not math.isfinite(numeric):
        raise ValueError(f"{name} must be finite, got {value!r}")
    return numeric


@dataclass(frozen=True)
class GapOutConfig:
    """Configuration for a volume-density actuated phase termination timer."""

    min_green_s: float = 8.0
    max_green_s: float = 50.0
    initial_passage_s: float = 3.5
    min_gap_s: float = 1.5
    time_before_reduction_s: float = 15.0
    time_to_reduce_s: float = 20.0

    def __post_init__(self) -> None:
        min_green = _validate_finite_number("min_green_s", self.min_green_s)
        max_green = _validate_finite_number("max_green_s", self.max_green_s)
        initial_passage = _validate_finite_number("initial_passage_s", self.initial_passage_s)
        min_gap = _validate_finite_number("min_gap_s", self.min_gap_s)
        time_before_reduction = _validate_finite_number(
            "time_before_reduction_s", self.time_before_reduction_s
        )
        time_to_reduce = _validate_finite_number("time_to_reduce_s", self.time_to_reduce_s)

        if not (0.0 < min_green <= max_green):
            raise ValueError(
                f"Expected 0 < min_green_s <= max_green_s, got "
                f"min_green_s={min_green}, max_green_s={max_green}"
            )
        if not (0.0 < min_gap <= initial_passage):
            raise ValueError(
                f"Expected 0 < min_gap_s <= initial_passage_s, got "
                f"min_gap_s={min_gap}, initial_passage_s={initial_passage}"
            )
        if time_before_reduction < 0.0:
            raise ValueError(
                f"time_before_reduction_s must be >= 0, got {time_before_reduction}"
            )
        if time_to_reduce < 0.0:
            raise ValueError(f"time_to_reduce_s must be >= 0, got {time_to_reduce}")


@dataclass(frozen=True)
class PhaseDecision:
    """Structured termination evaluation for an active green phase."""

    should_terminate: bool
    reason: TerminationReason
    elapsed_s: float
    current_gap_s: float
    allowable_gap_s: float
    remaining_max_s: float


class ActuatedPhaseTimer:
    """Stateful volume-density gap-out / max-out timer for a single green phase."""

    def __init__(self, config: GapOutConfig | None = None) -> None:
        self.config: GapOutConfig = config if config is not None else GapOutConfig()
        self._phase_start: float | None = None
        self._last_actuation: float | None = None

    @property
    def phase_start(self) -> float | None:
        """Timestamp when the current green phase began, or ``None`` if idle."""
        return self._phase_start

    @property
    def last_actuation(self) -> float | None:
        """Timestamp of the most recent vehicle actuation (or phase start)."""
        return self._last_actuation

    @property
    def is_active(self) -> bool:
        """Return ``True`` if a green phase has been started."""
        return self._phase_start is not None

    def _require_started_and_validate_now(self, now: float) -> float:
        if self._phase_start is None or self._last_actuation is None:
            raise RuntimeError("Phase has not been started; call start_phase(now) first.")
        timestamp = _validate_finite_number("now", now)
        if timestamp < self._phase_start:
            raise ValueError(
                f"now ({timestamp}) cannot precede phase start ({self._phase_start})"
            )
        return timestamp

    def start_phase(self, now: float) -> None:
        """Begin (or restart) a green phase at timestamp ``now`` (seconds)."""
        timestamp = _validate_finite_number("now", now)
        self._phase_start = timestamp
        self._last_actuation = timestamp

    def record_actuation(self, now: float) -> None:
        """Record a vehicle detector actuation at ``now``, resetting the gap timer."""
        timestamp = self._require_started_and_validate_now(now)
        assert self._last_actuation is not None
        if timestamp > self._last_actuation:
            self._last_actuation = timestamp

    def allowable_gap(self, now: float) -> float:
        """Compute the volume-density allowable headway gap at timestamp ``now``."""
        timestamp = self._require_started_and_validate_now(now)
        assert self._phase_start is not None
        elapsed = timestamp - self._phase_start
        cfg = self.config

        if elapsed < cfg.time_before_reduction_s:
            return float(cfg.initial_passage_s)
        if cfg.time_to_reduce_s == 0.0:
            return float(cfg.min_gap_s)
        if elapsed >= cfg.time_before_reduction_s + cfg.time_to_reduce_s:
            return float(cfg.min_gap_s)

        progress = (elapsed - cfg.time_before_reduction_s) / cfg.time_to_reduce_s
        return float(cfg.initial_passage_s - progress * (cfg.initial_passage_s - cfg.min_gap_s))

    def evaluate(self, now: float, *, conflicting_demand: bool = True) -> PhaseDecision:
        """Evaluate whether the current green phase should terminate at ``now``."""
        timestamp = self._require_started_and_validate_now(now)
        assert self._phase_start is not None and self._last_actuation is not None

        cfg = self.config
        elapsed_s = timestamp - self._phase_start
        current_gap_s = max(0.0, timestamp - self._last_actuation)
        allowable_gap_s = self.allowable_gap(timestamp)
        remaining_max_s = max(0.0, cfg.max_green_s - elapsed_s)

        if elapsed_s < cfg.min_green_s:
            return PhaseDecision(
                should_terminate=False,
                reason="min_green_hold",
                elapsed_s=elapsed_s,
                current_gap_s=current_gap_s,
                allowable_gap_s=allowable_gap_s,
                remaining_max_s=remaining_max_s,
            )

        if not conflicting_demand:
            return PhaseDecision(
                should_terminate=False,
                reason="no_conflicting_demand",
                elapsed_s=elapsed_s,
                current_gap_s=current_gap_s,
                allowable_gap_s=allowable_gap_s,
                remaining_max_s=remaining_max_s,
            )

        if elapsed_s >= cfg.max_green_s:
            return PhaseDecision(
                should_terminate=True,
                reason="max_out",
                elapsed_s=elapsed_s,
                current_gap_s=current_gap_s,
                allowable_gap_s=allowable_gap_s,
                remaining_max_s=remaining_max_s,
            )

        if current_gap_s >= allowable_gap_s:
            return PhaseDecision(
                should_terminate=True,
                reason="gap_out",
                elapsed_s=elapsed_s,
                current_gap_s=current_gap_s,
                allowable_gap_s=allowable_gap_s,
                remaining_max_s=remaining_max_s,
            )

        return PhaseDecision(
            should_terminate=False,
            reason="active_flow",
            elapsed_s=elapsed_s,
            current_gap_s=current_gap_s,
            allowable_gap_s=allowable_gap_s,
            remaining_max_s=remaining_max_s,
        )


__all__ = [
    "ActuatedPhaseTimer",
    "GapOutConfig",
    "PhaseDecision",
    "TerminationReason",
]
