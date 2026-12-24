"""Coordinated arterial green-wave offset planner.

Standalone, stdlib-only traffic engineering utilities for computing
deterministic signal offsets, estimating two-way progression bandwidth,
and querying coordinated green windows along an arterial corridor.
"""

from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Any, Mapping, Sequence

_EPS = 1e-12
_CYCLE_TOL = 1e-9
_VALID_DIRECTIONS = frozenset({"outbound", "inbound"})


def _validate_finite_number(value: Any, name: str) -> float:
    """Validate that *value* is a finite real number (excluding bool)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number, got {value!r}")
    result = float(value)
    if not math.isfinite(result):
        raise ValueError(f"{name} must be a finite number, got {value!r}")
    return result


def _normalize_mod(value: float, modulus: float) -> float:
    """Return ``value % modulus`` normalized to ``[0.0, modulus)``."""
    rem = value % modulus
    if rem < 0.0 or math.isclose(rem, modulus, rel_tol=0.0, abs_tol=_EPS):
        return 0.0
    if math.isclose(rem, 0.0, rel_tol=0.0, abs_tol=_EPS):
        return 0.0
    return rem


def _kmh_to_mps(speed_kmh: float) -> float:
    """Validate and convert progression speed from km/h to m/s."""
    speed = _validate_finite_number(speed_kmh, "progression_speed_kmh")
    if speed <= 0.0:
        raise ValueError(f"progression_speed_kmh must be > 0, got {speed_kmh!r}")
    return speed / 3.6


def _validate_corridor(
    intersections: Sequence[CorridorIntersection],
) -> tuple[list[CorridorIntersection], float]:
    """Validate corridor intersections and return ``(list, shared_cycle_seconds)``."""
    items = list(intersections)
    if not items:
        raise ValueError("intersections must not be empty")

    seen_ids: set[str] = set()
    base_cycle: float | None = None
    for item in items:
        if not isinstance(item, CorridorIntersection):
            raise ValueError(
                f"intersections must contain CorridorIntersection instances, got {type(item).__name__}"
            )
        if item.intersection_id in seen_ids:
            raise ValueError(f"duplicate intersection_id: {item.intersection_id!r}")
        seen_ids.add(item.intersection_id)
        if base_cycle is None:
            base_cycle = item.cycle_seconds
        elif not math.isclose(item.cycle_seconds, base_cycle, rel_tol=0.0, abs_tol=_CYCLE_TOL):
            raise ValueError(
                f"all intersections must share a common cycle_seconds "
                f"(expected {base_cycle}, got {item.cycle_seconds} for {item.intersection_id!r})"
            )

    assert base_cycle is not None
    return items, base_cycle


def _circular_interval_to_linear(
    start: float, width: float, cycle: float
) -> list[tuple[float, float]]:
    """Convert circular arc ``[start, start + width) mod cycle`` to sorted linear intervals."""
    if width <= _EPS:
        return []
    if width >= cycle - _EPS:
        return [(0.0, cycle)]
    s = _normalize_mod(start, cycle)
    end = s + width
    if end <= cycle + _EPS:
        return [(s, min(end, cycle))]
    return [(0.0, end - cycle), (s, cycle)]


def _intersect_interval_lists(
    first: list[tuple[float, float]], second: list[tuple[float, float]]
) -> list[tuple[float, float]]:
    """Return the intersection of two sorted, disjoint interval lists."""
    result: list[tuple[float, float]] = []
    i = 0
    j = 0
    while i < len(first) and j < len(second):
        lo = max(first[i][0], second[j][0])
        hi = min(first[i][1], second[j][1])
        if hi - lo > _EPS:
            result.append((lo, hi))
        if first[i][1] < second[j][1]:
            i += 1
        else:
            j += 1
    return result


def _max_circular_arc_width(intervals: list[tuple[float, float]], cycle: float) -> float:
    """Return the widest contiguous circular arc length in ``[0.0, cycle]``."""
    if not intervals:
        return 0.0

    # Merge any touching intervals first.
    merged: list[tuple[float, float]] = [intervals[0]]
    for lo, hi in intervals[1:]:
        prev_lo, prev_hi = merged[-1]
        if lo - prev_hi <= _EPS:
            merged[-1] = (prev_lo, max(prev_hi, hi))
        else:
            merged.append((lo, hi))

    widths = [hi - lo for lo, hi in merged]

    # Check if the first and last intervals wrap seamlessly across the 0/cycle boundary.
    if len(merged) >= 2 and merged[0][0] <= _EPS and (cycle - merged[-1][1]) <= _EPS:
        widths.append((merged[0][1] - merged[0][0]) + (merged[-1][1] - merged[-1][0]))

    return min(cycle, max(0.0, max(widths)))


@dataclass(frozen=True)
class CorridorIntersection:
    """A signalized intersection along a coordinated arterial corridor."""

    intersection_id: str
    distance_from_origin_m: float
    green_seconds: float
    cycle_seconds: float

    def __post_init__(self) -> None:
        if not isinstance(self.intersection_id, str) or not self.intersection_id.strip():
            raise ValueError(
                f"intersection_id must be a non-empty string, got {self.intersection_id!r}"
            )
        distance = _validate_finite_number(
            self.distance_from_origin_m, "distance_from_origin_m"
        )
        if distance < 0.0:
            raise ValueError(
                f"distance_from_origin_m must be >= 0, got {self.distance_from_origin_m!r}"
            )
        cycle = _validate_finite_number(self.cycle_seconds, "cycle_seconds")
        if cycle <= 0.0:
            raise ValueError(f"cycle_seconds must be > 0, got {self.cycle_seconds!r}")
        green = _validate_finite_number(self.green_seconds, "green_seconds")
        if green <= 0.0 or green > cycle:
            raise ValueError(
                f"green_seconds must be in (0, cycle_seconds], "
                f"got green_seconds={self.green_seconds!r}, cycle_seconds={self.cycle_seconds!r}"
            )

        object.__setattr__(self, "distance_from_origin_m", distance)
        object.__setattr__(self, "green_seconds", green)
        object.__setattr__(self, "cycle_seconds", cycle)

    def to_dict(self) -> dict[str, str | float]:
        """Return a JSON-serializable dictionary representation."""
        return {
            "intersection_id": self.intersection_id,
            "distance_from_origin_m": self.distance_from_origin_m,
            "green_seconds": self.green_seconds,
            "cycle_seconds": self.cycle_seconds,
        }


@dataclass(frozen=True)
class ProgressionBandwidth:
    """Estimated two-way arterial green-wave progression bandwidth."""

    outbound_bandwidth_s: float
    inbound_bandwidth_s: float
    efficiency: float
    cycle_seconds: float

    def to_dict(self) -> dict[str, float]:
        """Return a JSON-serializable dictionary representation."""
        return {
            "outbound_bandwidth_s": self.outbound_bandwidth_s,
            "inbound_bandwidth_s": self.inbound_bandwidth_s,
            "efficiency": self.efficiency,
            "cycle_seconds": self.cycle_seconds,
        }


def compute_green_wave_offsets(
    intersections: Sequence[CorridorIntersection],
    progression_speed_kmh: float,
    *,
    direction: str = "outbound",
) -> dict[str, float]:
    """Compute deterministic phase offsets along a coordinated arterial corridor.

    Offsets are computed relative to the upstream master intersection:
    ``(relative_distance_m / speed_mps) % cycle_seconds``.

    For ``direction="outbound"``, traffic travels in the direction of increasing
    ``distance_from_origin_m`` and the master intersection is the one closest to
    the origin. For ``direction="inbound"``, traffic travels in the direction of
    decreasing ``distance_from_origin_m`` and the master intersection is the
    farthest intersection from the origin.
    """
    if direction not in _VALID_DIRECTIONS:
        raise ValueError(
            f"direction must be one of {sorted(_VALID_DIRECTIONS)}, got {direction!r}"
        )

    items, cycle_seconds = _validate_corridor(intersections)
    speed_mps = _kmh_to_mps(progression_speed_kmh)

    if direction == "outbound":
        ordered = sorted(items, key=lambda x: (x.distance_from_origin_m, x.intersection_id))
        origin_m = ordered[0].distance_from_origin_m
        offsets = {
            item.intersection_id: _normalize_mod(
                (item.distance_from_origin_m - origin_m) / speed_mps,
                cycle_seconds,
            )
            for item in ordered
        }
    else:
        ordered = sorted(items, key=lambda x: (-x.distance_from_origin_m, x.intersection_id))
        origin_m = ordered[0].distance_from_origin_m
        offsets = {
            item.intersection_id: _normalize_mod(
                (origin_m - item.distance_from_origin_m) / speed_mps,
                cycle_seconds,
            )
            for item in ordered
        }

    return offsets


def estimate_progression_bandwidth(
    intersections: Sequence[CorridorIntersection],
    offsets: Mapping[str, float],
    progression_speed_kmh: float,
) -> ProgressionBandwidth:
    """Estimate outbound and inbound green-band widths (s) and efficiency ``[0.0, 1.0]``.

    Projects each intersection's coordinated green window onto a common reference
    cycle circle for outbound (``offset - distance / speed``) and inbound
    (``offset + distance / speed``) vehicle trajectories, then computes the widest
    contiguous circular intersection for each direction.
    """
    items, cycle_seconds = _validate_corridor(intersections)
    speed_mps = _kmh_to_mps(progression_speed_kmh)

    if not isinstance(offsets, Mapping):
        raise ValueError("offsets must be a mapping of intersection_id to offset seconds")

    validated_offsets: dict[str, float] = {}
    for item in items:
        if item.intersection_id not in offsets:
            raise ValueError(f"missing offset for intersection_id: {item.intersection_id!r}")
        validated_offsets[item.intersection_id] = _validate_finite_number(
            offsets[item.intersection_id], f"offsets[{item.intersection_id!r}]"
        )

    outbound_arcs: list[tuple[float, float]] = [(0.0, cycle_seconds)]
    inbound_arcs: list[tuple[float, float]] = [(0.0, cycle_seconds)]

    for item in items:
        offset_s = validated_offsets[item.intersection_id]
        travel_s = item.distance_from_origin_m / speed_mps

        out_start = _normalize_mod(offset_s - travel_s, cycle_seconds)
        out_intervals = _circular_interval_to_linear(out_start, item.green_seconds, cycle_seconds)
        outbound_arcs = _intersect_interval_lists(outbound_arcs, out_intervals)

        in_start = _normalize_mod(offset_s + travel_s, cycle_seconds)
        in_intervals = _circular_interval_to_linear(in_start, item.green_seconds, cycle_seconds)
        inbound_arcs = _intersect_interval_lists(inbound_arcs, in_intervals)

    outbound_bw = _max_circular_arc_width(outbound_arcs, cycle_seconds)
    inbound_bw = _max_circular_arc_width(inbound_arcs, cycle_seconds)
    efficiency = min(1.0, max(0.0, (outbound_bw + inbound_bw) / (2.0 * cycle_seconds)))

    return ProgressionBandwidth(
        outbound_bandwidth_s=outbound_bw,
        inbound_bandwidth_s=inbound_bw,
        efficiency=efficiency,
        cycle_seconds=cycle_seconds,
    )


@dataclass(frozen=True)
class GreenWavePlan:
    """Complete coordinated arterial green-wave timing plan."""

    intersections: tuple[CorridorIntersection, ...]
    progression_speed_kmh: float
    direction: str
    cycle_seconds: float
    master_intersection_id: str
    offsets: dict[str, float]
    bandwidth: ProgressionBandwidth

    def __post_init__(self) -> None:
        if self.direction not in _VALID_DIRECTIONS:
            raise ValueError(
                f"direction must be one of {sorted(_VALID_DIRECTIONS)}, got {self.direction!r}"
            )
        items, shared_cycle = _validate_corridor(self.intersections)
        speed = _validate_finite_number(self.progression_speed_kmh, "progression_speed_kmh")
        if speed <= 0.0:
            raise ValueError(
                f"progression_speed_kmh must be > 0, got {self.progression_speed_kmh!r}"
            )
        cycle = _validate_finite_number(self.cycle_seconds, "cycle_seconds")
        if not math.isclose(cycle, shared_cycle, rel_tol=0.0, abs_tol=_CYCLE_TOL):
            raise ValueError(
                f"cycle_seconds ({cycle}) does not match corridor cycle_seconds ({shared_cycle})"
            )

        ids = {item.intersection_id for item in items}
        if self.master_intersection_id not in ids:
            raise ValueError(
                f"master_intersection_id {self.master_intersection_id!r} not in corridor intersections"
            )
        if not isinstance(self.offsets, Mapping):
            raise ValueError("offsets must be a mapping of intersection_id to offset seconds")
        normalized_offsets: dict[str, float] = {}
        for item in items:
            if item.intersection_id not in self.offsets:
                raise ValueError(f"missing offset for intersection_id: {item.intersection_id!r}")
            raw_offset = _validate_finite_number(
                self.offsets[item.intersection_id], f"offsets[{item.intersection_id!r}]"
            )
            normalized_offsets[item.intersection_id] = _normalize_mod(raw_offset, cycle)

        if not isinstance(self.bandwidth, ProgressionBandwidth):
            raise ValueError("bandwidth must be a ProgressionBandwidth instance")

        object.__setattr__(self, "intersections", tuple(items))
        object.__setattr__(self, "progression_speed_kmh", speed)
        object.__setattr__(self, "cycle_seconds", cycle)
        object.__setattr__(self, "offsets", normalized_offsets)

    @classmethod
    def from_corridor(
        cls,
        intersections: Sequence[CorridorIntersection],
        progression_speed_kmh: float,
        *,
        direction: str = "outbound",
    ) -> GreenWavePlan:
        """Build a :class:`GreenWavePlan` from corridor intersections and progression speed."""
        offsets = compute_green_wave_offsets(
            intersections, progression_speed_kmh, direction=direction
        )
        items, cycle_seconds = _validate_corridor(intersections)
        if direction == "outbound":
            ordered = tuple(
                sorted(items, key=lambda x: (x.distance_from_origin_m, x.intersection_id))
            )
        else:
            ordered = tuple(
                sorted(items, key=lambda x: (-x.distance_from_origin_m, x.intersection_id))
            )
        bandwidth = estimate_progression_bandwidth(ordered, offsets, progression_speed_kmh)
        return cls(
            intersections=ordered,
            progression_speed_kmh=float(progression_speed_kmh),
            direction=direction,
            cycle_seconds=cycle_seconds,
            master_intersection_id=ordered[0].intersection_id,
            offsets=offsets,
            bandwidth=bandwidth,
        )

    def _get_intersection(self, intersection_id: str) -> CorridorIntersection:
        for item in self.intersections:
            if item.intersection_id == intersection_id:
                return item
        raise ValueError(f"unknown intersection_id: {intersection_id!r}")

    def phase_at(self, intersection_id: str, cycle_time_s: float) -> str:
        """Return ``"GREEN"`` if *intersection_id* is in its coordinated green window, else ``"RED"``.

        Handles arbitrary positive, negative, and multi-cycle ``cycle_time_s`` values
        as well as green windows that wrap across the ``cycle_seconds`` boundary.
        """
        intersection = self._get_intersection(intersection_id)
        t = _validate_finite_number(cycle_time_s, "cycle_time_s")
        offset = self.offsets[intersection_id]
        elapsed = _normalize_mod(t - offset, self.cycle_seconds)

        if intersection.green_seconds >= self.cycle_seconds - _EPS:
            return "GREEN"
        if elapsed < intersection.green_seconds - _EPS:
            return "GREEN"
        return "RED"

    def is_green_at(self, intersection_id: str, cycle_time_s: float) -> bool:
        """Return ``True`` if *intersection_id* is in its coordinated green window."""
        return self.phase_at(intersection_id, cycle_time_s) == "GREEN"

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable summary of the green-wave plan."""
        return {
            "direction": self.direction,
            "progression_speed_kmh": self.progression_speed_kmh,
            "progression_speed_mps": self.progression_speed_kmh / 3.6,
            "cycle_seconds": self.cycle_seconds,
            "master_intersection_id": self.master_intersection_id,
            "offsets": dict(self.offsets),
            "bandwidth": self.bandwidth.to_dict(),
            "intersections": [
                {
                    **item.to_dict(),
                    "offset_seconds": self.offsets[item.intersection_id],
                }
                for item in self.intersections
            ],
        }
