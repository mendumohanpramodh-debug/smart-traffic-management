"""Webster optimal cycle-length and green-split traffic signal optimizer.

Implements F. V. Webster's (1958) classical fixed-time signal timing model
using Python's standard library only:

* Optimal cycle length: ``C_opt = (1.5 * L + 5.0) / (1.0 - Y)``, safely
  clamped to ``[min_cycle_s, max_cycle_s]`` and guarded against over-saturation
  (``Y >= max_critical_y``).
* Bounded proportional green allocation across phases honoring per-phase
  ``[min_green_s, max_green_s]`` constraints via iterative water-filling.
* Uniform delay estimation using Webster's first-term delay formula.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
import math
from typing import Any


def _validate_finite_float(name: str, value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number, got {type(value).__name__}")
    result = float(value)
    if not math.isfinite(result):
        raise ValueError(f"{name} must be finite, got {value!r}")
    return result


@dataclass(frozen=True)
class PhaseFlowInput:
    """Traffic demand and timing constraints for a single signal phase."""

    phase_id: str
    arrival_rate_vph: float
    saturation_flow_vph: float = 1800.0
    min_green_s: float = 8.0
    max_green_s: float = 60.0

    def __post_init__(self) -> None:
        if not isinstance(self.phase_id, str) or not self.phase_id.strip():
            raise ValueError("phase_id must be a non-empty string")

        arrival = _validate_finite_float("arrival_rate_vph", self.arrival_rate_vph)
        if arrival < 0.0:
            raise ValueError(f"arrival_rate_vph must be >= 0, got {arrival}")

        saturation = _validate_finite_float("saturation_flow_vph", self.saturation_flow_vph)
        if saturation <= 0.0:
            raise ValueError(f"saturation_flow_vph must be > 0, got {saturation}")

        min_green = _validate_finite_float("min_green_s", self.min_green_s)
        if min_green < 0.0:
            raise ValueError(f"min_green_s must be >= 0, got {min_green}")

        max_green = _validate_finite_float("max_green_s", self.max_green_s)
        if max_green <= 0.0:
            raise ValueError(f"max_green_s must be > 0, got {max_green}")
        if max_green < min_green:
            raise ValueError(
                f"max_green_s ({max_green}) must be >= min_green_s ({min_green})"
            )

        object.__setattr__(self, "arrival_rate_vph", arrival)
        object.__setattr__(self, "saturation_flow_vph", saturation)
        object.__setattr__(self, "min_green_s", min_green)
        object.__setattr__(self, "max_green_s", max_green)


@dataclass(frozen=True)
class WebsterResult:
    """Computed Webster signal timing plan and uniform delay estimate."""

    optimal_cycle_s: float
    effective_green_total_s: float
    total_lost_time_s: float
    critical_flow_ratio_y: float
    saturated: bool
    phase_greens_s: dict[str, float]
    estimated_avg_delay_s: float

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation of the result."""
        return {
            "optimal_cycle_s": self.optimal_cycle_s,
            "effective_green_total_s": self.effective_green_total_s,
            "total_lost_time_s": self.total_lost_time_s,
            "critical_flow_ratio_y": self.critical_flow_ratio_y,
            "saturated": self.saturated,
            "phase_greens_s": dict(self.phase_greens_s),
            "estimated_avg_delay_s": self.estimated_avg_delay_s,
        }


def _allocate_bounded_greens(
    phases: list[PhaseFlowInput],
    weights: dict[str, float],
    total_green_budget_s: float,
) -> dict[str, float]:
    """Distribute ``total_green_budget_s`` proportionally while honoring bounds.

    Uses exact iterative water-filling when ``sum(min_green_s) <= budget <=
    sum(max_green_s)``. When the budget falls outside the feasible interval,
    every phase is clamped to its respective bound so per-phase limits are never
    violated.
    """
    min_sum = sum(p.min_green_s for p in phases)
    max_sum = sum(p.max_green_s for p in phases)

    if total_green_budget_s <= min_sum:
        return {p.phase_id: p.min_green_s for p in phases}
    if total_green_budget_s >= max_sum:
        return {p.phase_id: p.max_green_s for p in phases}

    fixed: dict[str, float] = {}
    free = list(phases)
    remaining = total_green_budget_s

    while free:
        free_weight = sum(weights[p.phase_id] for p in free)
        raw: dict[str, float] = {}
        clamped: dict[str, float] = {}
        for p in free:
            if free_weight > 0.0:
                share = remaining * (weights[p.phase_id] / free_weight)
            else:
                share = remaining / len(free)
            raw[p.phase_id] = share
            clamped[p.phase_id] = min(max(share, p.min_green_s), p.max_green_s)

        delta = remaining - sum(clamped.values())
        if abs(delta) <= 1e-12:
            for p in free:
                fixed[p.phase_id] = clamped[p.phase_id]
            break

        next_free: list[PhaseFlowInput] = []
        if delta > 0.0:
            # Surplus arises from phases capped at max_green_s; lock those at max.
            for p in free:
                if raw[p.phase_id] >= p.max_green_s:
                    fixed[p.phase_id] = p.max_green_s
                    remaining -= p.max_green_s
                else:
                    next_free.append(p)
        else:
            # Deficit arises from phases raised to min_green_s; lock those at min.
            for p in free:
                if raw[p.phase_id] <= p.min_green_s:
                    fixed[p.phase_id] = p.min_green_s
                    remaining -= p.min_green_s
                else:
                    next_free.append(p)

        if len(next_free) == len(free):  # pragma: no cover - numerical safeguard
            for p in free:
                fixed[p.phase_id] = clamped[p.phase_id]
            break
        free = next_free

    return {p.phase_id: fixed[p.phase_id] for p in phases}


def _estimate_uniform_delay(
    phases: list[PhaseFlowInput],
    flow_ratios: dict[str, float],
    phase_greens_s: dict[str, float],
    cycle_s: float,
) -> float:
    """Estimate intersection-wide average uniform delay (Webster first term).

    For each phase ``i`` with green ratio ``lambda_i = g_i / C`` and flow ratio
    ``y_i = q_i / s_i``, Webster's first-term uniform delay is:

        d_i = C * (1 - lambda_i)^2 / (2 * (1 - min(y_i, lambda_i)))

    Capping ``y_i`` at ``lambda_i`` corresponds to capping the degree of
    saturation ``x_i = y_i / lambda_i`` at ``1.0`` (standard HCM / Webster
    treatment for over-saturated approaches), avoiding division by zero or
    negative delays when ``y_i >= 1.0``.
    """
    per_phase_delays: dict[str, float] = {}
    for p in phases:
        green_ratio = min(max(phase_greens_s[p.phase_id] / cycle_s, 0.0), 1.0)
        if green_ratio >= 1.0:
            per_phase_delays[p.phase_id] = 0.0
            continue
        y_eff = min(flow_ratios[p.phase_id], green_ratio)
        red_ratio = 1.0 - green_ratio
        per_phase_delays[p.phase_id] = (cycle_s * (red_ratio ** 2)) / (2.0 * (1.0 - y_eff))

    total_arrival = sum(p.arrival_rate_vph for p in phases)
    if total_arrival > 0.0:
        return sum(p.arrival_rate_vph * per_phase_delays[p.phase_id] for p in phases) / total_arrival
    return sum(per_phase_delays.values()) / len(phases)


def compute_webster_timing(
    phases: Iterable[PhaseFlowInput],
    *,
    lost_time_per_phase_s: float = 4.0,
    min_cycle_s: float = 30.0,
    max_cycle_s: float = 150.0,
    max_critical_y: float = 0.90,
) -> WebsterResult:
    """Compute Webster optimal cycle length, bounded green splits, and delay.

    Parameters
    ----------
    phases:
        Non-empty iterable of :class:`PhaseFlowInput` instances with unique
        ``phase_id`` values.
    lost_time_per_phase_s:
        Start-up and clearance lost time per phase in seconds (>= 0).
    min_cycle_s:
        Lower bound on the cycle length in seconds (> 0).
    max_cycle_s:
        Upper bound on the cycle length in seconds (>= ``min_cycle_s``).
    max_critical_y:
        Saturation threshold in ``(0, 1)`` above which the cycle is clamped to
        ``max_cycle_s`` and marked ``saturated=True``.

    Returns
    -------
    WebsterResult
        Computed cycle length, effective green allocations, saturation flag,
        and uniform delay estimate.
    """
    phase_list = list(phases)
    if not phase_list:
        raise ValueError("phases must contain at least one PhaseFlowInput")

    seen_ids: set[str] = set()
    for p in phase_list:
        if not isinstance(p, PhaseFlowInput):
            raise ValueError(f"Each phase must be a PhaseFlowInput, got {type(p).__name__}")
        if p.phase_id in seen_ids:
            raise ValueError(f"Duplicate phase_id: {p.phase_id!r}")
        seen_ids.add(p.phase_id)

    lost_per_phase = _validate_finite_float("lost_time_per_phase_s", lost_time_per_phase_s)
    if lost_per_phase < 0.0:
        raise ValueError(f"lost_time_per_phase_s must be >= 0, got {lost_per_phase}")

    min_cycle = _validate_finite_float("min_cycle_s", min_cycle_s)
    if min_cycle <= 0.0:
        raise ValueError(f"min_cycle_s must be > 0, got {min_cycle}")

    max_cycle = _validate_finite_float("max_cycle_s", max_cycle_s)
    if max_cycle < min_cycle:
        raise ValueError(f"max_cycle_s ({max_cycle}) must be >= min_cycle_s ({min_cycle})")

    max_crit_y = _validate_finite_float("max_critical_y", max_critical_y)
    if not (0.0 < max_crit_y < 1.0):
        raise ValueError(f"max_critical_y must be in (0, 1), got {max_crit_y}")

    total_lost_time_s = len(phase_list) * lost_per_phase
    if total_lost_time_s >= max_cycle:
        raise ValueError(
            f"total_lost_time_s ({total_lost_time_s}) must be < max_cycle_s ({max_cycle})"
        )

    flow_ratios = {
        p.phase_id: p.arrival_rate_vph / p.saturation_flow_vph for p in phase_list
    }
    critical_y = sum(flow_ratios.values())

    if critical_y >= max_crit_y:
        saturated = True
        optimal_cycle_s = max_cycle
    else:
        saturated = False
        raw_cycle_s = (1.5 * total_lost_time_s + 5.0) / (1.0 - critical_y)
        optimal_cycle_s = max(min_cycle, min(max_cycle, raw_cycle_s))

    green_budget_s = max(0.0, optimal_cycle_s - total_lost_time_s)
    if critical_y > 0.0:
        weights = flow_ratios
    else:
        weights = {p.phase_id: 1.0 for p in phase_list}

    phase_greens_s = _allocate_bounded_greens(phase_list, weights, green_budget_s)
    effective_green_total_s = sum(phase_greens_s.values())
    estimated_avg_delay_s = _estimate_uniform_delay(
        phase_list, flow_ratios, phase_greens_s, optimal_cycle_s
    )

    return WebsterResult(
        optimal_cycle_s=optimal_cycle_s,
        effective_green_total_s=effective_green_total_s,
        total_lost_time_s=total_lost_time_s,
        critical_flow_ratio_y=critical_y,
        saturated=saturated,
        phase_greens_s=phase_greens_s,
        estimated_avg_delay_s=estimated_avg_delay_s,
    )


__all__ = [
    "PhaseFlowInput",
    "WebsterResult",
    "compute_webster_timing",
]
