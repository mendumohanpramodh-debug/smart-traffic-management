from __future__ import annotations

import json
import math

import pytest

from signal_control.pedestrian_phase import (
    CrosswalkConfig,
    PedestrianPhaseController,
    PedestrianSignalState,
    compute_clearance_seconds,
)


# ---------------------------------------------------------------------------
# MUTCD / ADA clearance timing
# ---------------------------------------------------------------------------


def test_compute_clearance_seconds_defaults_and_custom():
    assert compute_clearance_seconds(12.0) == pytest.approx(12.0 / 1.1 + 2.0)
    assert compute_clearance_seconds(11.0, walking_speed_mps=1.1, buffer_seconds=2.0) == pytest.approx(12.0)
    assert compute_clearance_seconds(15.0, walking_speed_mps=1.0, buffer_seconds=0.0) == pytest.approx(15.0)
    assert compute_clearance_seconds(10.0, walking_speed_mps=1.25, buffer_seconds=3.0) == pytest.approx(11.0)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"length_m": 0.0},
        {"length_m": -5.0},
        {"length_m": math.nan},
        {"length_m": math.inf},
        {"length_m": True},
        {"length_m": 12.0, "walking_speed_mps": 0.0},
        {"length_m": 12.0, "walking_speed_mps": -1.1},
        {"length_m": 12.0, "walking_speed_mps": math.nan},
        {"length_m": 12.0, "buffer_seconds": -0.5},
        {"length_m": 12.0, "buffer_seconds": math.inf},
        {"length_m": 12.0, "buffer_seconds": False},
    ],
)
def test_compute_clearance_seconds_rejects_invalid_inputs(kwargs):
    with pytest.raises(ValueError):
        compute_clearance_seconds(**kwargs)


# ---------------------------------------------------------------------------
# CrosswalkConfig & controller validation
# ---------------------------------------------------------------------------


def test_crosswalk_config_defaults_and_deduplication():
    cfg = CrosswalkConfig(
        crosswalk_id="cw_north",
        conflicting_lanes=["north", "south", "north"],
    )
    assert cfg.crosswalk_id == "cw_north"
    assert cfg.conflicting_lanes == ("north", "south")
    assert cfg.crosswalk_length_m == 12.0
    assert cfg.walk_seconds == 7.0
    assert cfg.walking_speed_mps == 1.1
    assert cfg.buffer_seconds == 2.0
    assert cfg.clearance_seconds == pytest.approx(compute_clearance_seconds(12.0, 1.1, 2.0))


@pytest.mark.parametrize(
    "kwargs",
    [
        {"crosswalk_id": "", "conflicting_lanes": ["north"]},
        {"crosswalk_id": "   ", "conflicting_lanes": ["north"]},
        {"crosswalk_id": "cw_n", "conflicting_lanes": "north"},
        {"crosswalk_id": "cw_n", "conflicting_lanes": ["north", ""]},
        {"crosswalk_id": "cw_n", "conflicting_lanes": ["north"], "crosswalk_length_m": 0.0},
        {"crosswalk_id": "cw_n", "conflicting_lanes": ["north"], "walk_seconds": 0.0},
        {"crosswalk_id": "cw_n", "conflicting_lanes": ["north"], "walk_seconds": -3.0},
        {"crosswalk_id": "cw_n", "conflicting_lanes": ["north"], "walking_speed_mps": 0.0},
        {"crosswalk_id": "cw_n", "conflicting_lanes": ["north"], "buffer_seconds": -1.0},
        {"crosswalk_id": "cw_n", "conflicting_lanes": ["north"], "walk_seconds": math.nan},
    ],
)
def test_crosswalk_config_validation_errors(kwargs):
    with pytest.raises(ValueError):
        CrosswalkConfig(**kwargs)


def test_controller_constructor_validation():
    with pytest.raises(ValueError, match="at least one"):
        PedestrianPhaseController([])

    cfg = CrosswalkConfig("cw_n", ["north"])
    with pytest.raises(ValueError, match="duplicate"):
        PedestrianPhaseController([cfg, cfg])

    with pytest.raises(ValueError, match="CrosswalkConfig"):
        PedestrianPhaseController(["not_a_config"])  # type: ignore[list-item]


def test_unknown_crosswalk_rejected():
    ctrl = PedestrianPhaseController([CrosswalkConfig("cw_n", ["north"])])
    with pytest.raises(ValueError, match="unknown crosswalk"):
        ctrl.request_crossing("cw_missing", now=10.0)
    with pytest.raises(ValueError, match="unknown crosswalk"):
        ctrl.can_serve("cw_missing", ["north"])
    with pytest.raises(ValueError, match="unknown crosswalk"):
        ctrl.start_crossing("cw_missing", now=10.0)


# ---------------------------------------------------------------------------
# Push-button latching & deduplication
# ---------------------------------------------------------------------------


def test_push_button_latching_and_deduplication():
    ctrl = PedestrianPhaseController(
        [CrosswalkConfig("cw_n", ["north"], crosswalk_length_m=11.0, walk_seconds=7.0, walking_speed_mps=1.1, buffer_seconds=2.0)]
    )

    assert ctrl.request_crossing("cw_n", now=100.0) is True
    # Repeated presses are idempotent and preserve the first timestamp.
    assert ctrl.request_crossing("cw_n", now=101.5) is False
    assert ctrl.request_crossing("cw_n", now=104.0) is False

    snap = ctrl.status(now=104.0)
    assert snap["crosswalks"]["cw_n"]["requested"] is True
    assert snap["crosswalks"]["cw_n"]["requested_at"] == 100.0
    assert snap["pending_requests"] == ["cw_n"]

    # Starting WALK clears the latched request; pressing during WALK does not re-latch.
    assert ctrl.start_crossing("cw_n", now=105.0) is True
    assert ctrl.request_crossing("cw_n", now=106.0) is False
    assert ctrl.status(now=106.0)["crosswalks"]["cw_n"]["requested"] is False

    # Pressing during FLASHING_DONT_WALK latches a call for the next cycle.
    ctrl.step(now=112.0)
    assert ctrl.status(now=112.0)["crosswalks"]["cw_n"]["state"] == PedestrianSignalState.FLASHING_DONT_WALK.value
    assert ctrl.request_crossing("cw_n", now=115.0) is True
    assert ctrl.request_crossing("cw_n", now=118.0) is False

    # After clearance finishes, the latched request remains queued.
    ctrl.step(now=124.0)
    final_snap = ctrl.status(now=124.0)
    assert final_snap["crosswalks"]["cw_n"]["state"] == PedestrianSignalState.DONT_WALK.value
    assert final_snap["crosswalks"]["cw_n"]["requested"] is True
    assert final_snap["crosswalks"]["cw_n"]["requested_at"] == 115.0


# ---------------------------------------------------------------------------
# Vehicle conflict interlock
# ---------------------------------------------------------------------------


def test_vehicle_conflict_interlock():
    ctrl = PedestrianPhaseController(
        [
            CrosswalkConfig("cw_ns", ["north", "south"]),
            CrosswalkConfig("cw_ew", ["east", "west"]),
        ]
    )

    # All red -> both crosswalks can be served.
    assert ctrl.can_serve("cw_ns", []) is True
    assert ctrl.can_serve("cw_ew", []) is True

    # North green conflicts with cw_ns, but not with cw_ew.
    assert ctrl.can_serve("cw_ns", ["north"]) is False
    assert ctrl.can_serve("cw_ew", ["north"]) is True

    # Multiple active greens.
    assert ctrl.can_serve("cw_ns", ["east", "south"]) is False
    assert ctrl.can_serve("cw_ew", ["east", "south"]) is False

    # Optional interlock enforcement in start_crossing.
    with pytest.raises(ValueError, match="conflicting vehicle lane is green"):
        ctrl.start_crossing("cw_ns", now=10.0, active_green_lanes=["north"])
    assert ctrl.status(now=10.0)["crosswalks"]["cw_ns"]["state"] == PedestrianSignalState.DONT_WALK.value

    # Bare string is rejected to prevent character-wise iteration bugs.
    with pytest.raises(ValueError):
        ctrl.can_serve("cw_ns", "north")


# ---------------------------------------------------------------------------
# Full WALK -> FLASHING_DONT_WALK -> DONT_WALK lifecycle & countdowns
# ---------------------------------------------------------------------------


def test_full_crossing_lifecycle_and_accurate_countdown():
    # clearance = 11.0 / 1.1 + 2.0 = 12.0s; walk = 7.0s
    ctrl = PedestrianPhaseController(
        [
            CrosswalkConfig(
                "cw_main",
                ["north", "south"],
                crosswalk_length_m=11.0,
                walk_seconds=7.0,
                walking_speed_mps=1.1,
                buffer_seconds=2.0,
            )
        ]
    )

    assert ctrl.status(now=0.0)["crosswalks"]["cw_main"]["state"] == PedestrianSignalState.DONT_WALK.value
    assert ctrl.status(now=0.0)["crosswalks"]["cw_main"]["remaining_seconds"] == 0.0

    ctrl.request_crossing("cw_main", now=5.0)
    assert ctrl.start_crossing("cw_main", now=10.0) is True

    # Cannot restart while active.
    assert ctrl.start_crossing("cw_main", now=11.0) is False

    # Mid-WALK countdown: 10.0 + 7.0 - 12.5 = 4.5s
    s1 = ctrl.step(now=12.5)
    assert s1["crosswalks"]["cw_main"]["state"] == PedestrianSignalState.WALK.value
    assert s1["crosswalks"]["cw_main"]["remaining_seconds"] == pytest.approx(4.5)
    assert s1["active_crosswalks"] == ["cw_main"]

    # Exact transition WALK -> FLASHING_DONT_WALK at t=17.0
    s2 = ctrl.step(now=17.0)
    assert s2["crosswalks"]["cw_main"]["state"] == PedestrianSignalState.FLASHING_DONT_WALK.value
    assert s2["crosswalks"]["cw_main"]["remaining_seconds"] == pytest.approx(12.0)

    # Cannot restart during FLASHING_DONT_WALK.
    assert ctrl.start_crossing("cw_main", now=20.0) is False

    # Mid-FLASHING_DONT_WALK countdown: 17.0 + 12.0 - 23.25 = 5.75s
    s3 = ctrl.step(now=23.25)
    assert s3["crosswalks"]["cw_main"]["state"] == PedestrianSignalState.FLASHING_DONT_WALK.value
    assert s3["crosswalks"]["cw_main"]["remaining_seconds"] == pytest.approx(5.75)

    # Exact transition FLASHING_DONT_WALK -> DONT_WALK at t=29.0
    s4 = ctrl.step(now=29.0)
    assert s4["crosswalks"]["cw_main"]["state"] == PedestrianSignalState.DONT_WALK.value
    assert s4["crosswalks"]["cw_main"]["remaining_seconds"] == 0.0
    assert s4["crosswalks"]["cw_main"]["served_count"] == 1
    assert s4["active_crosswalks"] == []


def test_step_handles_drift_free_time_jumps():
    # walk=5.0s, clearance=10.0s (total 15.0s)
    ctrl = PedestrianPhaseController(
        [
            CrosswalkConfig(
                "cw_jump",
                ["east"],
                crosswalk_length_m=8.0,
                walk_seconds=5.0,
                walking_speed_mps=1.0,
                buffer_seconds=2.0,
            )
        ]
    )
    ctrl.start_crossing("cw_jump", now=100.0)

    # Jump straight into FLASHING_DONT_WALK (100 + 5 = 105; at 108, remaining = 7.0s)
    s_mid = ctrl.step(now=108.0)
    assert s_mid["crosswalks"]["cw_jump"]["state"] == PedestrianSignalState.FLASHING_DONT_WALK.value
    assert s_mid["crosswalks"]["cw_jump"]["remaining_seconds"] == pytest.approx(7.0)

    # Start another cycle and jump completely past both WALK and FLASHING_DONT_WALK.
    ctrl.step(now=115.0)
    assert ctrl.start_crossing("cw_jump", now=200.0) is True
    s_done = ctrl.step(now=250.0)
    assert s_done["crosswalks"]["cw_jump"]["state"] == PedestrianSignalState.DONT_WALK.value
    assert s_done["crosswalks"]["cw_jump"]["remaining_seconds"] == 0.0
    assert s_done["crosswalks"]["cw_jump"]["served_count"] == 2


# ---------------------------------------------------------------------------
# Multiple crosswalks & JSON serializability
# ---------------------------------------------------------------------------


def test_multiple_crosswalks_independent_lifecycles_and_json_status():
    ctrl = PedestrianPhaseController(
        [
            CrosswalkConfig(
                "cw_north",
                ["north", "south"],
                crosswalk_length_m=10.0,
                walk_seconds=6.0,
                walking_speed_mps=1.0,
                buffer_seconds=2.0,
            ),
            CrosswalkConfig(
                "cw_east",
                ["east", "west"],
                crosswalk_length_m=16.0,
                walk_seconds=8.0,
                walking_speed_mps=1.0,
                buffer_seconds=2.0,
            ),
        ]
    )

    ctrl.request_crossing("cw_north", now=0.0)
    ctrl.request_crossing("cw_east", now=1.0)

    # Start cw_north at t=2.0 (WALK 2..8, FDW 8..20, DONT_WALK at 20)
    assert ctrl.start_crossing("cw_north", now=2.0, active_green_lanes=["east"]) is True
    # Start cw_east at t=5.0 (WALK 5..13, FDW 13..31, DONT_WALK at 31)
    assert ctrl.start_crossing("cw_east", now=5.0, active_green_lanes=[]) is True

    snap = ctrl.step(now=10.0)
    assert snap["crosswalks"]["cw_north"]["state"] == PedestrianSignalState.FLASHING_DONT_WALK.value
    assert snap["crosswalks"]["cw_north"]["remaining_seconds"] == pytest.approx(10.0)
    assert snap["crosswalks"]["cw_east"]["state"] == PedestrianSignalState.WALK.value
    assert snap["crosswalks"]["cw_east"]["remaining_seconds"] == pytest.approx(3.0)
    assert set(snap["active_crosswalks"]) == {"cw_north", "cw_east"}

    # Verify strict JSON serializability.
    encoded = json.dumps(snap)
    decoded = json.loads(encoded)
    assert decoded["crosswalks"]["cw_north"]["state"] == "FLASHING_DONT_WALK"
    assert decoded["crosswalks"]["cw_east"]["state"] == "WALK"

    # At t=20.0 cw_north finishes while cw_east is still in FLASHING_DONT_WALK.
    snap2 = ctrl.step(now=20.0)
    assert snap2["crosswalks"]["cw_north"]["state"] == PedestrianSignalState.DONT_WALK.value
    assert snap2["crosswalks"]["cw_east"]["state"] == PedestrianSignalState.FLASHING_DONT_WALK.value
    assert snap2["crosswalks"]["cw_east"]["remaining_seconds"] == pytest.approx(11.0)
    assert snap2["active_crosswalks"] == ["cw_east"]
