"""Deterministic unit tests for signal_control.phase_scheduler."""

from __future__ import annotations

import json
import math

import pytest

from signal_control.phase_scheduler import (
    ConflictError,
    MultiPhaseScheduler,
    PhaseDefinition,
    PhaseState,
    validate_phase_group,
)


def _standard_phases() -> list[PhaseDefinition]:
    return [
        PhaseDefinition("NS_THRU", ("north", "south"), min_green=8.0, max_green=20.0, yellow=3.0, all_red=1.0),
        PhaseDefinition("EW_THRU", ("east", "west"), min_green=8.0, max_green=20.0, yellow=3.0, all_red=1.0),
        PhaseDefinition("NS_LEFT", ("north_left", "south_left"), min_green=6.0, max_green=15.0, yellow=3.0, all_red=1.0),
    ]


# ---------------------------------------------------------------------------
# Conflict matrix validation tests
# ---------------------------------------------------------------------------
class TestConflictMatrixValidation:
    def test_accepts_non_conflicting_group(self):
        p2 = PhaseDefinition("P2", ("nb_thru",), ring=1, barrier=1)
        p6 = PhaseDefinition("P6", ("sb_thru",), ring=2, barrier=1)
        conflicts = {"P2": {"P4", "P8"}, "P6": {"P4", "P8"}}
        assert validate_phase_group([p2, p6], conflicts) is True

    def test_rejects_conflicting_phase_ids_symmetrically(self):
        # Only one direction declared; validator must treat conflicts symmetrically.
        conflicts = {"P2": ["P4"]}
        with pytest.raises(ConflictError, match="conflicting phases"):
            validate_phase_group(["P4", "P2"], conflicts)

    def test_rejects_conflicting_pairs_iterable(self):
        p1 = PhaseDefinition("P1", ("nb_left",))
        p2 = PhaseDefinition("P2", ("nb_thru",))
        with pytest.raises(ConflictError, match="conflicting phases"):
            validate_phase_group([p1, p2], [("P1", "P2")])

    def test_rejects_lane_level_conflicts_across_phases(self):
        p1 = PhaseDefinition("P1", ("north_left",))
        p2 = PhaseDefinition("P2", ("south_thru",))
        conflicts = {"north_left": {"south_thru"}}
        with pytest.raises(ConflictError, match="conflicting lanes"):
            validate_phase_group([p1, p2], conflicts)

    def test_rejects_duplicate_phase_in_group(self):
        with pytest.raises(ConflictError, match="duplicate phase"):
            validate_phase_group(["P1", "P1"], None)

    def test_rejects_self_conflict(self):
        with pytest.raises(ConflictError, match="conflicts with itself"):
            validate_phase_group(["P1"], {"P1": {"P1"}})

    def test_scheduler_rejects_conflicting_default_order_group(self):
        phases = _standard_phases()
        conflicts = {"NS_THRU": {"EW_THRU"}}
        with pytest.raises(ConflictError):
            MultiPhaseScheduler(
                phases,
                conflicts=conflicts,
                default_order=[("NS_THRU", "EW_THRU"), "NS_LEFT"],
            )


# ---------------------------------------------------------------------------
# Safe clearance transitions: GREEN -> YELLOW -> ALL_RED -> next GREEN
# ---------------------------------------------------------------------------
class TestSafeClearanceTransitions:
    def test_full_green_yellow_all_red_next_green_cycle(self):
        scheduler = MultiPhaseScheduler(_standard_phases())

        # Initial step picks highest demand (NS_THRU = 10).
        snap = scheduler.step({"north": 6, "south": 4, "east": 5, "west": 0}, now=100.0)
        assert snap["state"] == PhaseState.GREEN.value
        assert snap["active_phases"] == ["NS_THRU"]
        assert scheduler.active_green_lanes() == ["north", "south"]

        # Queue clears on NS_THRU; at min_green (t=108.0), transitions to YELLOW.
        snap = scheduler.step({"north": 0, "south": 0, "east": 5, "west": 2}, now=108.0)
        assert snap["state"] == PhaseState.YELLOW.value
        assert snap["active_phases"] == ["NS_THRU"]
        assert scheduler.active_green_lanes() == []
        assert snap["lane_states"]["north"] == PhaseState.YELLOW.value
        assert snap["lane_states"]["east"] == PhaseState.RED.value

        # Still YELLOW before yellow=3.0 expires.
        snap = scheduler.step({"north": 0, "south": 0, "east": 5, "west": 2}, now=110.5)
        assert snap["state"] == PhaseState.YELLOW.value
        assert scheduler.active_green_lanes() == []

        # At t=111.0 (yellow elapsed), transitions to ALL_RED.
        snap = scheduler.step({"north": 0, "south": 0, "east": 5, "west": 2}, now=111.0)
        assert snap["state"] == PhaseState.ALL_RED.value
        assert snap["active_phases"] == []
        assert scheduler.active_green_lanes() == []
        assert all(state == PhaseState.RED.value for state in snap["lane_states"].values())

        # Still ALL_RED before all_red=1.0 expires.
        snap = scheduler.step({"north": 0, "south": 0, "east": 5, "west": 2}, now=111.5)
        assert snap["state"] == PhaseState.ALL_RED.value

        # At t=112.0 (all_red elapsed), transitions to next GREEN (EW_THRU).
        snap = scheduler.step({"north": 0, "south": 0, "east": 5, "west": 2}, now=112.0)
        assert snap["state"] == PhaseState.GREEN.value
        assert snap["active_phases"] == ["EW_THRU"]
        assert scheduler.active_green_lanes() == ["east", "west"]

    def test_large_time_jump_never_skips_yellow_or_all_red(self):
        scheduler = MultiPhaseScheduler(_standard_phases())
        scheduler.step({"north": 5, "east": 3}, now=0.0)
        assert scheduler.snapshot()["state"] == PhaseState.GREEN.value

        # Huge jump from GREEN -> must land in YELLOW, never straight to next GREEN.
        snap = scheduler.step({"north": 0, "east": 10}, now=500.0)
        assert snap["state"] == PhaseState.YELLOW.value
        assert scheduler.active_green_lanes() == []

        # Huge jump from YELLOW -> must land in ALL_RED, never straight to next GREEN.
        snap = scheduler.step({"north": 0, "east": 10}, now=1000.0)
        assert snap["state"] == PhaseState.ALL_RED.value
        assert scheduler.active_green_lanes() == []

        # After all_red clearance -> enters next GREEN.
        snap = scheduler.step({"north": 0, "east": 10}, now=1001.0)
        assert snap["state"] == PhaseState.GREEN.value
        assert snap["active_phases"] == ["EW_THRU"]


# ---------------------------------------------------------------------------
# min_green and max_green enforcement
# ---------------------------------------------------------------------------
class TestTimingEnforcement:
    def test_min_green_prevents_early_termination(self):
        scheduler = MultiPhaseScheduler(_standard_phases())
        scheduler.step({"north": 2, "east": 0}, now=0.0)
        assert scheduler.snapshot()["active_phases"] == ["NS_THRU"]

        # Demand drops to 0 on NS_THRU while EW_THRU has huge demand; must hold until t=8.0.
        for t in (1.0, 4.0, 7.9):
            snap = scheduler.step({"north": 0, "south": 0, "east": 50, "west": 50}, now=t)
            assert snap["state"] == PhaseState.GREEN.value
            assert snap["active_phases"] == ["NS_THRU"]

        # Exactly at min_green=8.0, yields to YELLOW.
        snap = scheduler.step({"north": 0, "south": 0, "east": 50, "west": 50}, now=8.0)
        assert snap["state"] == PhaseState.YELLOW.value

    def test_max_green_forces_yellow_despite_continuous_heavy_demand(self):
        scheduler = MultiPhaseScheduler(_standard_phases())
        heavy_ns = {"north": 25, "south": 20, "east": 5, "west": 5}
        scheduler.step(heavy_ns, now=0.0)

        # Past min_green (8.0) with demand > 0 -> extends green up to max_green (20.0).
        for t in (8.0, 12.0, 19.9):
            snap = scheduler.step(heavy_ns, now=t)
            assert snap["state"] == PhaseState.GREEN.value
            assert snap["active_phases"] == ["NS_THRU"]

        # Exactly at max_green=20.0 -> must transition to YELLOW.
        snap = scheduler.step(heavy_ns, now=20.0)
        assert snap["state"] == PhaseState.YELLOW.value
        assert scheduler.active_green_lanes() == []


# ---------------------------------------------------------------------------
# Demand-weighted selection, starvation prevention, and multi-ring groups
# ---------------------------------------------------------------------------
class TestSelectionAndStarvation:
    def test_demand_weighted_next_phase_selection(self):
        scheduler = MultiPhaseScheduler(_standard_phases())
        # Start on NS_THRU.
        scheduler.step({"north": 10, "east": 2, "north_left": 1}, now=0.0)
        # Clear NS_THRU; NS_LEFT now has higher demand (9) than EW_THRU (3).
        demand = {"north": 0, "south": 0, "east": 2, "west": 1, "north_left": 5, "south_left": 4}
        scheduler.step(demand, now=8.0)   # -> YELLOW
        scheduler.step(demand, now=11.0)  # -> ALL_RED
        snap = scheduler.step(demand, now=12.0)  # -> GREEN
        assert snap["state"] == PhaseState.GREEN.value
        assert snap["active_phases"] == ["NS_LEFT"]
        assert scheduler.active_green_lanes() == ["north_left", "south_left"]

    def test_default_order_tie_breaking_on_equal_demand(self):
        phases = _standard_phases()
        scheduler = MultiPhaseScheduler(
            phases,
            default_order=["EW_THRU", "NS_LEFT", "NS_THRU"],
        )
        t = 0.0
        served: list[str] = []
        zero_demand = {}
        for _ in range(3):
            snap = scheduler.step(zero_demand, now=t)
            assert snap["state"] == PhaseState.GREEN.value
            active = snap["active_phases"][0]
            served.append(active)
            p = next(x for x in phases if x.phase_id == active)
            t += p.min_green
            assert scheduler.step(zero_demand, now=t)["state"] == PhaseState.YELLOW.value
            t += p.yellow
            assert scheduler.step(zero_demand, now=t)["state"] == PhaseState.ALL_RED.value
            t += p.all_red

        assert served == ["EW_THRU", "NS_LEFT", "NS_THRU"]

    def test_starvation_prevention_guarantees_low_demand_phase_service(self):
        phases = [
            PhaseDefinition("P1", ("l1",), min_green=4.0, max_green=6.0, yellow=1.0, all_red=1.0),
            PhaseDefinition("P2", ("l2",), min_green=4.0, max_green=6.0, yellow=1.0, all_red=1.0),
            PhaseDefinition("P3", ("l3",), min_green=4.0, max_green=6.0, yellow=1.0, all_red=1.0),
        ]
        scheduler = MultiPhaseScheduler(phases, starvation_cycles=3)
        # P1 and P2 always have heavy demand; P3 has tiny constant demand (1).
        demand = {"l1": 30, "l2": 25, "l3": 1}

        t = 0.0
        served: list[str] = []
        for _ in range(4):
            snap = scheduler.step(demand, now=t)
            assert snap["state"] == PhaseState.GREEN.value
            served.append(snap["active_phases"][0])
            t += 6.0  # max_green
            assert scheduler.step(demand, now=t)["state"] == PhaseState.YELLOW.value
            t += 1.0  # yellow
            assert scheduler.step(demand, now=t)["state"] == PhaseState.ALL_RED.value
            t += 1.0  # all_red

        # P1, P2, P1 run first; on the 4th green, P3 has waited 3 cycles and MUST be served.
        assert served[:3] == ["P1", "P2", "P1"]
        assert served[3] == "P3"

    def test_dual_ring_concurrent_non_conflicting_group_scheduling(self):
        phases = [
            PhaseDefinition("P2", ("nb_thru",), min_green=8.0, max_green=20.0, yellow=3.0, all_red=1.0, ring=1, barrier=1),
            PhaseDefinition("P6", ("sb_thru",), min_green=8.0, max_green=20.0, yellow=3.0, all_red=1.0, ring=2, barrier=1),
            PhaseDefinition("P4", ("eb_thru",), min_green=8.0, max_green=20.0, yellow=3.0, all_red=1.0, ring=1, barrier=2),
            PhaseDefinition("P8", ("wb_thru",), min_green=8.0, max_green=20.0, yellow=3.0, all_red=1.0, ring=2, barrier=2),
        ]
        conflicts = {
            "P2": {"P4", "P8"},
            "P6": {"P4", "P8"},
        }
        scheduler = MultiPhaseScheduler(phases, conflicts=conflicts)

        snap = scheduler.step({"nb_thru": 5, "sb_thru": 5, "eb_thru": 2, "wb_thru": 2}, now=0.0)
        assert snap["state"] == PhaseState.GREEN.value
        assert snap["active_phases"] == ["P2", "P6"]
        assert scheduler.active_green_lanes() == ["nb_thru", "sb_thru"]

        # Transition across barrier to (P4, P8).
        scheduler.step({"nb_thru": 0, "sb_thru": 0, "eb_thru": 4, "wb_thru": 3}, now=8.0)
        scheduler.step({"nb_thru": 0, "sb_thru": 0, "eb_thru": 4, "wb_thru": 3}, now=11.0)
        snap = scheduler.step({"nb_thru": 0, "sb_thru": 0, "eb_thru": 4, "wb_thru": 3}, now=12.0)
        assert snap["state"] == PhaseState.GREEN.value
        assert snap["active_phases"] == ["P4", "P8"]
        assert scheduler.active_green_lanes() == ["eb_thru", "wb_thru"]


# ---------------------------------------------------------------------------
# Invalid configuration & runtime input validation
# ---------------------------------------------------------------------------
class TestValidation:
    @pytest.mark.parametrize(
        "kwargs",
        [
            {"phase_id": "", "lanes": ("north",)},
            {"phase_id": "   ", "lanes": ("north",)},
            {"phase_id": "P1", "lanes": ()},
            {"phase_id": "P1", "lanes": "north"},
            {"phase_id": "P1", "lanes": ("north", "north")},
            {"phase_id": "P1", "lanes": ("",)},
            {"phase_id": "P1", "lanes": ("north",), "min_green": 0.0},
            {"phase_id": "P1", "lanes": ("north",), "min_green": -5.0},
            {"phase_id": "P1", "lanes": ("north",), "min_green": 20.0, "max_green": 10.0},
            {"phase_id": "P1", "lanes": ("north",), "yellow": -1.0},
            {"phase_id": "P1", "lanes": ("north",), "all_red": -0.5},
            {"phase_id": "P1", "lanes": ("north",), "min_green": math.nan},
            {"phase_id": "P1", "lanes": ("north",), "max_green": math.inf},
            {"phase_id": "P1", "lanes": ("north",), "min_green": True},
            {"phase_id": "P1", "lanes": ("north",), "ring": 0},
            {"phase_id": "P1", "lanes": ("north",), "barrier": -1},
        ],
    )
    def test_invalid_phase_definition_raises_value_error(self, kwargs):
        with pytest.raises(ValueError):
            PhaseDefinition(**kwargs)

    def test_empty_phases_rejected(self):
        with pytest.raises(ValueError, match="must not be empty"):
            MultiPhaseScheduler([])

    def test_duplicate_phase_ids_rejected(self):
        p = PhaseDefinition("P1", ("north",))
        with pytest.raises(ValueError, match="duplicate phase_id"):
            MultiPhaseScheduler([p, p])

    def test_unknown_conflict_identifier_rejected(self):
        with pytest.raises(ValueError, match="unknown phase or lane"):
            MultiPhaseScheduler(_standard_phases(), conflicts={"NS_THRU": {"DOES_NOT_EXIST"}})

    def test_invalid_default_order_rejected(self):
        phases = _standard_phases()
        with pytest.raises(ValueError, match="must not be empty"):
            MultiPhaseScheduler(phases, default_order=[])
        with pytest.raises(ValueError, match="unknown phase_id"):
            MultiPhaseScheduler(phases, default_order=["NS_THRU", "UNKNOWN"])
        with pytest.raises(ValueError, match="missing defined phases"):
            MultiPhaseScheduler(phases, default_order=["NS_THRU", "EW_THRU"])

    def test_non_monotonic_timestamp_rejected(self):
        scheduler = MultiPhaseScheduler(_standard_phases())
        scheduler.step({"north": 3}, now=10.0)
        with pytest.raises(ValueError, match="monotonically non-decreasing"):
            scheduler.step({"north": 3}, now=9.9)

    def test_negative_demand_and_non_finite_now_rejected(self):
        scheduler = MultiPhaseScheduler(_standard_phases())
        with pytest.raises(ValueError, match=">= 0"):
            scheduler.step({"north": -1}, now=0.0)
        with pytest.raises(ValueError, match="finite number"):
            scheduler.step({"north": 1}, now=math.nan)

    def test_incompatible_concurrent_stage_timing_bounds_rejected(self):
        p1 = PhaseDefinition("P1", ("nb",), min_green=10.0, max_green=15.0)
        p2 = PhaseDefinition("P2", ("sb",), min_green=20.0, max_green=30.0)
        with pytest.raises(ValueError, match="incompatible timing bounds"):
            MultiPhaseScheduler([p1, p2], default_order=[("P1", "P2")])

    def test_single_phase_and_none_demand_handled_cleanly(self):
        p1 = PhaseDefinition("ONLY", ("north",), min_green=5.0, max_green=10.0, yellow=2.0, all_red=1.0)
        scheduler = MultiPhaseScheduler([p1])
        assert scheduler.step(None, now=0.0)["state"] == PhaseState.GREEN.value
        assert scheduler.step(None, now=5.0)["state"] == PhaseState.YELLOW.value
        assert scheduler.step(None, now=7.0)["state"] == PhaseState.ALL_RED.value
        snap = scheduler.step(None, now=8.0)
        assert snap["state"] == PhaseState.GREEN.value
        assert snap["active_phases"] == ["ONLY"]
        assert snap["cycle_count"] == 2


# ---------------------------------------------------------------------------
# Snapshot serialization tests
# ---------------------------------------------------------------------------
class TestSnapshotSerialization:
    def test_snapshot_is_json_serializable_before_and_after_step(self):
        scheduler = MultiPhaseScheduler(_standard_phases())

        initial_snap = scheduler.snapshot()
        encoded_initial = json.dumps(initial_snap)
        decoded_initial = json.loads(encoded_initial)
        assert decoded_initial["state"] == "RED"
        assert decoded_initial["active_phases"] == []
        assert decoded_initial["active_green_lanes"] == []
        assert decoded_initial["now"] is None
        assert decoded_initial["cycle_count"] == 0

        after_snap = scheduler.step({"north": 4, "south": 2, "east": 1}, now=42.5)
        encoded_after = json.dumps(after_snap)
        decoded_after = json.loads(encoded_after)

        assert decoded_after["state"] == "GREEN"
        assert decoded_after["active_phases"] == ["NS_THRU"]
        assert decoded_after["active_green_lanes"] == ["north", "south"]
        assert decoded_after["now"] == 42.5
        assert decoded_after["cycle_count"] == 1
        assert decoded_after["phase_states"]["NS_THRU"] == "GREEN"
        assert decoded_after["phase_states"]["EW_THRU"] == "RED"
        assert decoded_after["lane_states"]["north"] == "GREEN"
        assert decoded_after["lane_states"]["east"] == "RED"
        assert set(decoded_after["phases"].keys()) == {"NS_THRU", "EW_THRU", "NS_LEFT"}
