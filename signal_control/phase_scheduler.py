"""Standalone NEMA-style multi-phase intersection ring-barrier scheduler.

Provides deterministic, stdlib-only phase scheduling with:

- Explicit phase timing definitions (``min_green``, ``max_green``, ``yellow``,
  ``all_red``) and optional ring/barrier metadata.
- Conflict matrix validation (``validate_phase_group``) guaranteeing that no
  two conflicting movements can ever be scheduled green simultaneously.
- Safe clearance state machine:
  ``GREEN -> YELLOW -> ALL_RED -> next GREEN``
- Demand-weighted next-phase selection with starvation prevention and
  deterministic ``default_order`` tie-breaking.
- Injected monotonic timestamps (``now``) for 100% deterministic execution and
  JSON-serializable ``snapshot()`` reporting.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from enum import Enum
from typing import Any

__all__ = [
    "ConflictError",
    "MultiPhaseScheduler",
    "PhaseDefinition",
    "PhaseState",
    "validate_phase_group",
]


class PhaseState(str, Enum):
    """Signal indication states for an intersection phase."""

    RED = "RED"
    GREEN = "GREEN"
    YELLOW = "YELLOW"
    ALL_RED = "ALL_RED"


class ConflictError(ValueError):
    """Raised when conflicting phases or lane movements are grouped together."""


def _validate_finite_number(name: str, value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number, got {value!r}")
    num = float(value)
    if not math.isfinite(num):
        raise ValueError(f"{name} must be a finite number, got {value!r}")
    return num


def _validate_positive_int(name: str, value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{name} must be an integer >= 1, got {value!r}")
    return value


@dataclass(frozen=True)
class PhaseDefinition:
    """Immutable timing and lane configuration for a single signal phase.

    Parameters
    ----------
    phase_id:
        Unique non-empty identifier for the phase (e.g. ``"P2"`` or ``"NS_THRU"``).
    lanes:
        Non-empty collection of lane identifiers served when this phase is green.
    min_green:
        Minimum green duration in seconds (must be ``> 0``).
    max_green:
        Maximum green duration in seconds (must be ``>= min_green``).
    yellow:
        Yellow change interval in seconds (must be ``>= 0``).
    all_red:
        All-red clearance interval in seconds (must be ``>= 0``).
    ring:
        Optional NEMA ring number (1-indexed, default ``1``).
    barrier:
        Optional NEMA barrier group number (1-indexed, default ``1``).
    """

    phase_id: str
    lanes: tuple[str, ...]
    min_green: float = 8.0
    max_green: float = 45.0
    yellow: float = 3.0
    all_red: float = 1.0
    ring: int = 1
    barrier: int = 1

    def __post_init__(self) -> None:
        if not isinstance(self.phase_id, str) or not self.phase_id.strip():
            raise ValueError("phase_id must be a non-empty string")
        if isinstance(self.lanes, (str, bytes)) or not isinstance(self.lanes, Iterable):
            raise ValueError("lanes must be a non-empty collection of lane names")

        normalized_lanes: list[str] = []
        seen_lanes: set[str] = set()
        for lane in self.lanes:
            if not isinstance(lane, str) or not lane.strip():
                raise ValueError(f"each lane must be a non-empty string, got {lane!r}")
            if lane in seen_lanes:
                raise ValueError(f"duplicate lane {lane!r} in phase {self.phase_id!r}")
            seen_lanes.add(lane)
            normalized_lanes.append(lane)

        if not normalized_lanes:
            raise ValueError(f"phase {self.phase_id!r} must define at least one lane")

        min_green = _validate_finite_number("min_green", self.min_green)
        max_green = _validate_finite_number("max_green", self.max_green)
        yellow = _validate_finite_number("yellow", self.yellow)
        all_red = _validate_finite_number("all_red", self.all_red)
        ring = _validate_positive_int("ring", self.ring)
        barrier = _validate_positive_int("barrier", self.barrier)

        if min_green <= 0.0:
            raise ValueError(f"min_green must be > 0, got {min_green!r}")
        if max_green < min_green:
            raise ValueError(f"max_green ({max_green}) must be >= min_green ({min_green})")
        if yellow < 0.0:
            raise ValueError(f"yellow must be >= 0, got {yellow!r}")
        if all_red < 0.0:
            raise ValueError(f"all_red must be >= 0, got {all_red!r}")

        object.__setattr__(self, "lanes", tuple(normalized_lanes))
        object.__setattr__(self, "min_green", min_green)
        object.__setattr__(self, "max_green", max_green)
        object.__setattr__(self, "yellow", yellow)
        object.__setattr__(self, "all_red", all_red)
        object.__setattr__(self, "ring", ring)
        object.__setattr__(self, "barrier", barrier)


ConflictMatrix = Mapping[str, Iterable[str]] | Iterable[Sequence[str] | frozenset[str]] | None


def _normalize_conflicts(conflicts: ConflictMatrix) -> set[tuple[str, str]]:
    """Normalize a conflict matrix into symmetric ordered pairs ``(a, b)``."""
    pairs: set[tuple[str, str]] = set()
    if conflicts is None:
        return pairs

    if isinstance(conflicts, Mapping):
        for source, targets in conflicts.items():
            if not isinstance(source, str) or not source.strip():
                raise ValueError(f"conflict key must be a non-empty string, got {source!r}")
            if isinstance(targets, str):
                target_iter: Iterable[str] = (targets,)
            elif isinstance(targets, Iterable):
                target_iter = targets
            else:
                raise ValueError(f"conflict targets for {source!r} must be iterable")
            for target in target_iter:
                if not isinstance(target, str) or not target.strip():
                    raise ValueError(f"conflict target must be a non-empty string, got {target!r}")
                pairs.add((source, target))
                pairs.add((target, source))
        return pairs

    if isinstance(conflicts, (str, bytes)) or not isinstance(conflicts, Iterable):
        raise ValueError("conflicts must be a mapping or iterable of 2-element pairs")

    for entry in conflicts:
        if isinstance(entry, (str, bytes)) or not isinstance(entry, Iterable):
            raise ValueError(f"conflict entry must be a 2-element pair, got {entry!r}")
        items = list(entry)
        if len(items) != 2:
            raise ValueError(f"conflict entry must contain exactly 2 items, got {entry!r}")
        a, b = items
        if not isinstance(a, str) or not a.strip() or not isinstance(b, str) or not b.strip():
            raise ValueError(f"conflict identifiers must be non-empty strings, got {entry!r}")
        pairs.add((a, b))
        pairs.add((b, a))

    return pairs


def validate_phase_group(
    phases: Iterable[PhaseDefinition | str],
    conflicts: ConflictMatrix,
) -> bool:
    """Validate that no two movements in ``phases`` conflict.

    Checks:
    - Duplicate phase IDs within the same concurrent group.
    - Self-conflicts in the conflict matrix.
    - Pairwise conflicts between ``phase_id`` values (symmetrically).
    - Pairwise conflicts between lane names (when ``PhaseDefinition`` objects
      are provided), both across phases and within a single phase.

    Raises
    ------
    ConflictError
        If any conflicting pair is present in the group.
    ValueError
        If inputs are malformed.

    Returns
    -------
    bool
        ``True`` when the phase group is conflict-free.
    """
    if isinstance(phases, (str, bytes)) or not isinstance(phases, Iterable):
        raise ValueError("phases must be an iterable of PhaseDefinition or phase ID strings")

    conflict_pairs = _normalize_conflicts(conflicts)
    group = list(phases)
    phase_ids: list[str] = []
    phase_defs: list[PhaseDefinition] = []

    for item in group:
        if isinstance(item, PhaseDefinition):
            phase_ids.append(item.phase_id)
            phase_defs.append(item)
        elif isinstance(item, str) and item.strip():
            phase_ids.append(item)
        else:
            raise ValueError(f"phase group items must be PhaseDefinition or non-empty str, got {item!r}")

    seen_ids: set[str] = set()
    for pid in phase_ids:
        if pid in seen_ids:
            raise ConflictError(f"duplicate phase {pid!r} in concurrent phase group")
        seen_ids.add(pid)
        if (pid, pid) in conflict_pairs:
            raise ConflictError(f"phase {pid!r} conflicts with itself")

    for i, first in enumerate(phase_ids):
        for second in phase_ids[i + 1 :]:
            if (first, second) in conflict_pairs:
                raise ConflictError(f"conflicting phases cannot run simultaneously: {first!r} and {second!r}")

    # Also enforce lane-level conflicts when PhaseDefinition objects are given.
    all_lanes: list[tuple[str, str]] = []
    for phase_def in phase_defs:
        for lane in phase_def.lanes:
            if (lane, lane) in conflict_pairs:
                raise ConflictError(f"lane {lane!r} in phase {phase_def.phase_id!r} conflicts with itself")
            all_lanes.append((phase_def.phase_id, lane))

    for i, (pid_a, lane_a) in enumerate(all_lanes):
        for pid_b, lane_b in all_lanes[i + 1 :]:
            if (lane_a, lane_b) in conflict_pairs:
                raise ConflictError(
                    f"conflicting lanes cannot run simultaneously: "
                    f"{lane_a!r} ({pid_a}) and {lane_b!r} ({pid_b})"
                )

    return True


class MultiPhaseScheduler:
    """Deterministic NEMA-style multi-phase ring-barrier signal scheduler.

    Parameters
    ----------
    phases:
        Non-empty sequence of ``PhaseDefinition`` objects.
    conflicts:
        Optional conflict matrix (mapping or iterable of pairs) referencing
        phase IDs and/or lane names.
    default_order:
        Optional deterministic ordering of phase IDs (e.g. ``["P1", "P2"]``)
        or concurrent phase groups (e.g. ``[("P1", "P5"), ("P2", "P6")]``).
        Every defined phase must appear in ``default_order`` when provided,
        and every concurrent group is validated via ``validate_phase_group``.
    starvation_cycles:
        Optional number of skipped phase switches with non-zero demand after
        which a waiting stage is guaranteed service ahead of higher-demand
        stages. Defaults to ``len(stages)``.
    """

    def __init__(
        self,
        phases: Sequence[PhaseDefinition],
        conflicts: ConflictMatrix = None,
        *,
        default_order: Sequence[str | Sequence[str]] | None = None,
        starvation_cycles: int | None = None,
    ) -> None:
        if isinstance(phases, (str, bytes)) or not isinstance(phases, Iterable):
            raise ValueError("phases must be a non-empty sequence of PhaseDefinition")

        phase_list = list(phases)
        if not phase_list:
            raise ValueError("phases must not be empty")

        self._phases: dict[str, PhaseDefinition] = {}
        self._all_lanes: list[str] = []
        seen_lanes: set[str] = set()

        for phase in phase_list:
            if not isinstance(phase, PhaseDefinition):
                raise ValueError(f"expected PhaseDefinition, got {type(phase).__name__}")
            if phase.phase_id in self._phases:
                raise ValueError(f"duplicate phase_id {phase.phase_id!r}")
            self._phases[phase.phase_id] = phase
            for lane in phase.lanes:
                if lane not in seen_lanes:
                    seen_lanes.add(lane)
                    self._all_lanes.append(lane)

        self._conflict_pairs = _normalize_conflicts(conflicts)
        known_identifiers = set(self._phases.keys()) | set(self._all_lanes)
        for a, b in self._conflict_pairs:
            if a == b:
                raise ConflictError(f"self-conflict is not allowed: {a!r}")
            if a not in known_identifiers:
                raise ValueError(f"unknown phase or lane in conflicts: {a!r}")
            if b not in known_identifiers:
                raise ValueError(f"unknown phase or lane in conflicts: {b!r}")

        # Validate every individual phase against lane-level conflicts.
        for phase in self._phases.values():
            validate_phase_group([phase], self._conflict_pairs)

        self._stages: tuple[tuple[str, ...], ...] = self._build_stages(phase_list, default_order)
        for idx, stage in enumerate(self._stages):
            if self._stage_min_green(idx) > self._stage_max_green(idx):
                raise ValueError(
                    f"concurrent phase group {stage!r} has incompatible timing bounds: "
                    f"min_green ({self._stage_min_green(idx)}) > max_green ({self._stage_max_green(idx)})"
                )

        if starvation_cycles is None:
            self._starvation_cycles = len(self._stages)
        else:
            self._starvation_cycles = _validate_positive_int("starvation_cycles", starvation_cycles)

        # Runtime state
        self._state: PhaseState = PhaseState.RED
        self._active_stage_index: int | None = None
        self._state_started_at: float | None = None
        self._last_now: float | None = None
        self._cycle_count: int = 0
        self._last_demand: dict[str, float] = {lane: 0.0 for lane in self._all_lanes}
        self._idle_cycles: list[int] = [0 for _ in self._stages]
        self._starvation_wait: list[int] = [0 for _ in self._stages]

    # ------------------------------------------------------------------
    # Stage construction
    # ------------------------------------------------------------------
    def _build_stages(
        self,
        phase_list: list[PhaseDefinition],
        default_order: Sequence[str | Sequence[str]] | None,
    ) -> tuple[tuple[str, ...], ...]:
        if default_order is not None:
            if isinstance(default_order, (str, bytes)) or not isinstance(default_order, Iterable):
                raise ValueError("default_order must be a non-empty sequence of phase IDs or phase groups")
            order_items = list(default_order)
            if not order_items:
                raise ValueError("default_order must not be empty")

            stages: list[tuple[str, ...]] = []
            seen_stages: set[tuple[str, ...]] = set()
            covered_phases: set[str] = set()

            for item in order_items:
                if isinstance(item, str):
                    group_ids = (item,)
                elif isinstance(item, Iterable) and not isinstance(item, bytes):
                    group_ids = tuple(item)
                    if not group_ids:
                        raise ValueError("phase group in default_order must not be empty")
                else:
                    raise ValueError(f"invalid entry in default_order: {item!r}")

                group_defs: list[PhaseDefinition] = []
                for pid in group_ids:
                    if not isinstance(pid, str) or pid not in self._phases:
                        raise ValueError(f"unknown phase_id in default_order: {pid!r}")
                    group_defs.append(self._phases[pid])

                validate_phase_group(group_defs, self._conflict_pairs)

                if group_ids in seen_stages:
                    raise ValueError(f"duplicate stage in default_order: {group_ids!r}")
                seen_stages.add(group_ids)
                stages.append(group_ids)
                covered_phases.update(group_ids)

            missing = [p.phase_id for p in phase_list if p.phase_id not in covered_phases]
            if missing:
                raise ValueError(f"default_order is missing defined phases: {missing!r}")

            return tuple(stages)

        # No explicit default_order: check if phases define multiple rings within
        # a barrier; otherwise schedule each phase individually in definition order.
        rings = {p.ring for p in phase_list}
        if len(rings) == 1:
            return tuple((p.phase_id,) for p in phase_list)

        # Group non-conflicting phases across distinct rings within each barrier.
        barriers: list[int] = []
        for p in phase_list:
            if p.barrier not in barriers:
                barriers.append(p.barrier)

        stages_out: list[tuple[str, ...]] = []
        for barrier in barriers:
            barrier_phases = [p for p in phase_list if p.barrier == barrier]
            unassigned = list(barrier_phases)
            while unassigned:
                lead = unassigned.pop(0)
                group = [lead]
                used_rings = {lead.ring}
                remaining: list[PhaseDefinition] = []
                for candidate in unassigned:
                    if candidate.ring in used_rings:
                        remaining.append(candidate)
                        continue
                    try:
                        validate_phase_group([*group, candidate], self._conflict_pairs)
                    except ConflictError:
                        remaining.append(candidate)
                    else:
                        group.append(candidate)
                        used_rings.add(candidate.ring)
                unassigned = remaining
                stages_out.append(tuple(p.phase_id for p in group))

        return tuple(stages_out)

    # ------------------------------------------------------------------
    # Timing and demand helpers
    # ------------------------------------------------------------------
    def _stage_phases(self, stage_index: int) -> tuple[PhaseDefinition, ...]:
        return tuple(self._phases[pid] for pid in self._stages[stage_index])

    def _stage_min_green(self, stage_index: int) -> float:
        return max(p.min_green for p in self._stage_phases(stage_index))

    def _stage_max_green(self, stage_index: int) -> float:
        return min(p.max_green for p in self._stage_phases(stage_index))

    def _stage_yellow(self, stage_index: int) -> float:
        return max(p.yellow for p in self._stage_phases(stage_index))

    def _stage_all_red(self, stage_index: int) -> float:
        return max(p.all_red for p in self._stage_phases(stage_index))

    def _stage_demand(self, stage_index: int, demand_by_lane: Mapping[str, float]) -> float:
        seen: set[str] = set()
        total = 0.0
        for phase in self._stage_phases(stage_index):
            for lane in phase.lanes:
                if lane not in seen:
                    seen.add(lane)
                    total += demand_by_lane.get(lane, 0.0)
        return total

    def _normalize_demand(self, demand_by_lane: Mapping[str, float | int] | None) -> dict[str, float]:
        normalized = {lane: 0.0 for lane in self._all_lanes}
        if demand_by_lane is None:
            return normalized
        if not isinstance(demand_by_lane, Mapping):
            raise ValueError("demand_by_lane must be a mapping or None")
        for lane, raw_value in demand_by_lane.items():
            value = _validate_finite_number(f"demand[{lane!r}]", raw_value)
            if value < 0.0:
                raise ValueError(f"demand for lane {lane!r} must be >= 0, got {value!r}")
            normalized[lane] = value
        return normalized

    # ------------------------------------------------------------------
    # State transitions & selection
    # ------------------------------------------------------------------
    def _select_next_stage(self, demand: Mapping[str, float], exclude_index: int | None) -> int:
        candidates = [idx for idx in range(len(self._stages)) if idx != exclude_index]
        if not candidates:
            candidates = list(range(len(self._stages)))

        # 1. Starvation prevention: any waiting stage with demand > 0 that has
        #    been skipped at least ``starvation_cycles`` times gets priority.
        starved = [
            idx
            for idx in candidates
            if self._stage_demand(idx, demand) > 0.0 and self._starvation_wait[idx] >= self._starvation_cycles
        ]
        if starved:
            return min(
                starved,
                key=lambda idx: (
                    -self._starvation_wait[idx],
                    -self._stage_demand(idx, demand),
                    idx,
                ),
            )

        # 2. Demand-weighted selection; ties broken by longest idle_cycles and
        #    then deterministic default_order index.
        return min(
            candidates,
            key=lambda idx: (
                -self._stage_demand(idx, demand),
                -self._idle_cycles[idx],
                idx,
            ),
        )

    def _activate_green(self, stage_index: int, now: float, demand: Mapping[str, float]) -> None:
        # Runtime defense-in-depth invariant: never allow conflicting movements green.
        validate_phase_group(self._stage_phases(stage_index), self._conflict_pairs)

        self._active_stage_index = stage_index
        self._state = PhaseState.GREEN
        self._state_started_at = now
        self._cycle_count += 1

        for idx in range(len(self._stages)):
            if idx == stage_index:
                self._idle_cycles[idx] = 0
                self._starvation_wait[idx] = 0
            else:
                self._idle_cycles[idx] += 1
                if self._stage_demand(idx, demand) > 0.0:
                    self._starvation_wait[idx] += 1
                else:
                    self._starvation_wait[idx] = 0

    def _enter_yellow(self, now: float) -> None:
        self._state = PhaseState.YELLOW
        self._state_started_at = now

    def _enter_all_red(self, now: float) -> None:
        self._state = PhaseState.ALL_RED
        self._state_started_at = now

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------
    def step(self, demand_by_lane: Mapping[str, float | int] | None, now: float) -> dict[str, Any]:
        """Advance the scheduler deterministically to monotonic timestamp ``now``.

        Parameters
        ----------
        demand_by_lane:
            Mapping of lane ID to non-negative traffic demand (e.g. vehicle
            count or queue weight). Missing lanes default to ``0.0``.
        now:
            Injected monotonic timestamp in seconds. Must be finite and
            ``>=`` the previous ``now``.

        Returns
        -------
        dict[str, Any]
            JSON-serializable snapshot of scheduler state after stepping.
        """
        current_now = _validate_finite_number("now", now)
        if self._last_now is not None and current_now < self._last_now:
            raise ValueError(
                f"now must be monotonically non-decreasing: {current_now} < {self._last_now}"
            )

        demand = self._normalize_demand(demand_by_lane)
        self._last_demand = demand
        self._last_now = current_now

        if self._active_stage_index is None:
            initial_stage = self._select_next_stage(demand, exclude_index=None)
            self._activate_green(initial_stage, current_now, demand)
            return self.snapshot()

        assert self._state_started_at is not None
        elapsed = current_now - self._state_started_at
        stage_index = self._active_stage_index

        if self._state is PhaseState.GREEN:
            min_green = self._stage_min_green(stage_index)
            max_green = self._stage_max_green(stage_index)
            active_demand = self._stage_demand(stage_index, demand)

            if elapsed >= max_green:
                self._enter_yellow(current_now)
            elif elapsed >= min_green and active_demand <= 0.0:
                self._enter_yellow(current_now)
            return self.snapshot()

        if self._state is PhaseState.YELLOW:
            yellow = self._stage_yellow(stage_index)
            if elapsed >= yellow:
                self._enter_all_red(current_now)
            return self.snapshot()

        if self._state is PhaseState.ALL_RED:
            all_red = self._stage_all_red(stage_index)
            if elapsed >= all_red:
                next_stage = self._select_next_stage(demand, exclude_index=stage_index)
                self._activate_green(next_stage, current_now, demand)
            return self.snapshot()

        return self.snapshot()

    def active_green_lanes(self) -> list[str]:
        """Return lane IDs that currently have a ``GREEN`` indication."""
        if self._state is not PhaseState.GREEN or self._active_stage_index is None:
            return []
        lanes: list[str] = []
        seen: set[str] = set()
        for phase in self._stage_phases(self._active_stage_index):
            for lane in phase.lanes:
                if lane not in seen:
                    seen.add(lane)
                    lanes.append(lane)
        return lanes

    def snapshot(self) -> dict[str, Any]:
        """Return a JSON-serializable snapshot of the scheduler state."""
        active_phase_ids: list[str] = (
            list(self._stages[self._active_stage_index])
            if self._active_stage_index is not None and self._state in (PhaseState.GREEN, PhaseState.YELLOW)
            else []
        )
        active_set = set(active_phase_ids)

        phase_states: dict[str, str] = {}
        for pid in self._phases:
            if pid in active_set:
                phase_states[pid] = self._state.value
            else:
                phase_states[pid] = PhaseState.RED.value

        lane_states: dict[str, str] = {lane: PhaseState.RED.value for lane in self._all_lanes}
        if self._active_stage_index is not None and self._state in (PhaseState.GREEN, PhaseState.YELLOW):
            for phase in self._stage_phases(self._active_stage_index):
                for lane in phase.lanes:
                    lane_states[lane] = self._state.value

        elapsed = 0.0
        remaining = 0.0
        if (
            self._active_stage_index is not None
            and self._state_started_at is not None
            and self._last_now is not None
        ):
            elapsed = max(0.0, self._last_now - self._state_started_at)
            if self._state is PhaseState.GREEN:
                min_green = self._stage_min_green(self._active_stage_index)
                max_green = self._stage_max_green(self._active_stage_index)
                active_demand = self._stage_demand(self._active_stage_index, self._last_demand)
                target = max_green if active_demand > 0.0 else min_green
                remaining = max(0.0, target - elapsed)
            elif self._state is PhaseState.YELLOW:
                remaining = max(0.0, self._stage_yellow(self._active_stage_index) - elapsed)
            elif self._state is PhaseState.ALL_RED:
                remaining = max(0.0, self._stage_all_red(self._active_stage_index) - elapsed)

        wait_cycles_by_phase: dict[str, int] = {}
        for idx, stage in enumerate(self._stages):
            for pid in stage:
                wait_cycles_by_phase[pid] = self._starvation_wait[idx]

        return {
            "state": self._state.value,
            "active_phases": active_phase_ids,
            "active_green_lanes": self.active_green_lanes(),
            "phase_states": phase_states,
            "lane_states": lane_states,
            "elapsed": round(elapsed, 6),
            "remaining": round(remaining, 6),
            "cycle_count": self._cycle_count,
            "now": self._last_now,
            "demand_by_lane": dict(self._last_demand),
            "wait_cycles": wait_cycles_by_phase,
            "phases": {
                pid: {
                    "phase_id": p.phase_id,
                    "lanes": list(p.lanes),
                    "min_green": p.min_green,
                    "max_green": p.max_green,
                    "yellow": p.yellow,
                    "all_red": p.all_red,
                    "ring": p.ring,
                    "barrier": p.barrier,
                    "state": phase_states[pid],
                }
                for pid, p in self._phases.items()
            },
        }
