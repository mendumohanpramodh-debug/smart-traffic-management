"""Safety-invariant and state-machine tests for ``signal_control.smart_signal``.

Verifies critical traffic-engineering invariants over multi-step simulations
(200+ simulated ticks) using deterministic synthetic clocks:

- Mutual exclusion (never >= 2 GREEN lanes, never GREEN + YELLOW conflict)
- Timing bounds (``min_green`` and ``max_green`` respected under normal cycling)
- Clearance transitions (``GREEN -> YELLOW -> ALL_RED -> next GREEN``)
- Emergency preemption and recovery to normal adaptive cycling
- Manual override (valid override and safe rejection of invalid lane names)
- Starvation prevention under sustained heavy traffic on a single lane
"""

from __future__ import annotations

import copy
import random

import pytest

from signal_control.smart_signal import SmartSignalController

VALID_STATES = {"RED", "YELLOW", "GREEN"}
VALID_PHASES = {"GREEN", "YELLOW", "ALL_RED"}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def make_controller(
    *,
    lanes: list[str] | dict | None = None,
    on_change=None,
    **signal_overrides,
) -> SmartSignalController:
    config: dict = {
        "lanes": lanes if lanes is not None else ["north", "east", "south", "west"],
        "signal": {
            "min_green": 8,
            "max_green": 30,
            "yellow": 3,
            "all_red": 1,
            "adaptive": True,
            **signal_overrides,
        },
    }
    return SmartSignalController(config, on_change=on_change)


def density(**counts: int) -> dict[str, dict[str, int]]:
    return {"lane_counts": counts}


def assert_safety_invariants(controller: SmartSignalController, now: float) -> dict:
    """Assert per-tick traffic-engineering safety invariants on internal and API state."""
    status = controller.get_signal_status(now=now)
    signals = status["signals"]
    phase = status["phase"]
    green_lane = status["green_lane"]

    assert phase in VALID_PHASES, f"unexpected phase {phase!r} at t={now}"
    assert set(signals.keys()) == set(controller.lanes)
    assert set(controller.state.keys()) == set(controller.lanes)

    # Check both internal controller.state and public get_signal_status() snapshot.
    for source_name, lane_map in (("state", controller.state), ("status", signals)):
        greens = [lane for lane, info in lane_map.items() if info["state"] == "GREEN"]
        yellows = [lane for lane, info in lane_map.items() if info["state"] == "YELLOW"]
        non_reds = [lane for lane, info in lane_map.items() if info["state"] != "RED"]

        for lane, info in lane_map.items():
            assert info["state"] in VALID_STATES, (
                f"{source_name}[{lane!r}] has invalid state {info['state']!r} at t={now}"
            )
            assert info["remaining"] >= 0.0, (
                f"{source_name}[{lane!r}] has negative remaining {info['remaining']} at t={now}"
            )

        # Mutual exclusion: never >= 2 GREEN, never GREEN + YELLOW, never >= 2 non-RED.
        assert len(greens) <= 1, f"{source_name}: multiple GREEN lanes {greens} at t={now}"
        assert not (greens and yellows), (
            f"{source_name}: GREEN ({greens}) + YELLOW ({yellows}) conflict at t={now}"
        )
        assert len(non_reds) <= 1, (
            f"{source_name}: multiple non-RED lanes {non_reds} at t={now}"
        )

        # Phase state consistency with per-lane states.
        if phase == "GREEN":
            assert greens == [green_lane], (
                f"{source_name}: phase GREEN but greens={greens}, green_lane={green_lane!r} at t={now}"
            )
            assert yellows == []
        elif phase == "YELLOW":
            assert yellows == [green_lane], (
                f"{source_name}: phase YELLOW but yellows={yellows}, green_lane={green_lane!r} at t={now}"
            )
            assert greens == []
        elif phase == "ALL_RED":
            assert non_reds == [], (
                f"{source_name}: phase ALL_RED but non_reds={non_reds} at t={now}"
            )

    return status


# ---------------------------------------------------------------------------
# 1. Mutual Exclusion Invariants
# ---------------------------------------------------------------------------


def test_mutual_exclusion_over_long_adaptive_simulation():
    """Over 300+ ticks of fluctuating adaptive demand, mutual exclusion never fails."""
    rng = random.Random(42)
    controller = make_controller(min_green=6, max_green=20, yellow=3, all_red=1, adaptive=True)

    t = 1000.0
    dt = 0.5
    observed_phases = set()
    served_lanes = set()

    for _ in range(360):
        counts = {lane: rng.randint(0, 15) for lane in controller.lanes}
        controller.update({"lane_counts": counts}, now=t)
        status = assert_safety_invariants(controller, now=t)
        observed_phases.add(status["phase"])
        if status["phase"] == "GREEN":
            served_lanes.add(status["green_lane"])
        t += dt

    assert observed_phases == {"GREEN", "YELLOW", "ALL_RED"}
    assert len(served_lanes) >= 2


def test_mutual_exclusion_over_non_adaptive_simulation():
    """Over 250+ ticks in non-adaptive mode, mutual exclusion holds at every tick."""
    controller = make_controller(min_green=5, max_green=20, yellow=2, all_red=1, adaptive=False)

    t = 0.0
    dt = 0.5
    observed_phases = set()

    for tick in range(260):
        counts = {"north": 50 if tick % 2 == 0 else 0, "east": 1, "south": 2, "west": 3}
        controller.update({"lane_counts": counts}, now=t)
        status = assert_safety_invariants(controller, now=t)
        observed_phases.add(status["phase"])
        t += dt

    assert observed_phases == {"GREEN", "YELLOW", "ALL_RED"}


def test_mutual_exclusion_under_interleaved_emergencies_and_overrides():
    """Mutual exclusion holds across 250+ ticks with repeated emergencies, overrides, and clears."""
    rng = random.Random(1337)
    controller = make_controller(min_green=6, max_green=18, yellow=2, all_red=1, adaptive=True)

    t = 500.0
    dt = 0.5

    for tick in range(260):
        counts = {lane: rng.randint(0, 12) for lane in controller.lanes}
        controller.update({"lane_counts": counts}, now=t)
        assert_safety_invariants(controller, now=t)

        if tick in (25, 90, 175):
            # Trigger emergency on a currently RED lane.
            red_lanes = [l for l in controller.lanes if controller.state[l]["state"] == "RED"]
            target = rng.choice(red_lanes)
            controller.handle_emergency_vehicle(target, "AMBULANCE", duration=6.0, now=t)
            assert_safety_invariants(controller, now=t)
        elif tick in (60, 140):
            target = rng.choice(controller.lanes)
            controller.force_green(target, duration=5.0, reason="manual override", now=t)
            assert_safety_invariants(controller, now=t)
        elif tick in (66, 180):
            controller.clear_emergency(now=t)
            assert_safety_invariants(controller, now=t)

        t += dt


@pytest.mark.parametrize(
    "lanes",
    [
        ["north", "south"],
        ["north", "northeast", "east", "south", "southwest", "west"],
    ],
)
def test_mutual_exclusion_with_custom_lane_counts(lanes):
    """Mutual exclusion holds for 2-lane and 6-lane intersection topologies."""
    rng = random.Random(7)
    controller = make_controller(lanes=lanes, min_green=4, max_green=12, yellow=2, all_red=1)

    t = 0.0
    for _ in range(220):
        counts = {lane: rng.randint(0, 10) for lane in lanes}
        controller.update({"lane_counts": counts}, now=t)
        assert_safety_invariants(controller, now=t)
        t += 0.5


# ---------------------------------------------------------------------------
# 2. Timing Bounds (min_green and max_green)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("min_green", "max_green", "dt"),
    [
        (5.0, 15.0, 0.5),
        (8.0, 20.0, 1.0),
        (6.0, 18.0, 0.25),
    ],
)
def test_green_duration_respects_min_and_max_green_under_normal_operation(
    min_green: float,
    max_green: float,
    dt: float,
):
    """Under normal cycling, every completed GREEN phase lasts >= min_green and is bounded by max_green."""
    controller = make_controller(
        min_green=min_green,
        max_green=max_green,
        yellow=2.0,
        all_red=1.0,
        adaptive=True,
    )

    # Alternate between heavy-demand and light-demand periods so both min_green
    # yields and max_green extensions are exercised over 250+ ticks.
    t = 0.0
    green_start: float | None = None
    completed_green_durations: list[tuple[float, bool]] = []
    was_heavy = False

    total_ticks = max(250, int((max_green + 6) * 8 / dt))
    for tick in range(total_ticks):
        heavy_mode = (tick // 80) % 2 == 0
        counts = (
            {"north": 12, "east": 12, "south": 12, "west": 12}
            if heavy_mode
            else {"north": 2, "east": 2, "south": 2, "west": 2}
        )
        prev_phase = controller.phase_state if controller._initialized else None
        controller.update({"lane_counts": counts}, now=t)
        assert_safety_invariants(controller, now=t)
        cur_phase = controller.phase_state

        if cur_phase == "GREEN" and prev_phase != "GREEN":
            green_start = t
            was_heavy = heavy_mode
        elif prev_phase == "GREEN" and cur_phase == "YELLOW":
            assert green_start is not None
            duration = t - green_start
            completed_green_durations.append((duration, was_heavy))
            green_start = None

        t += dt

    assert len(completed_green_durations) >= 6, "simulation should complete multiple green phases"

    for duration, _ in completed_green_durations:
        # Never cut short before min_green under normal operation.
        assert duration >= min_green - 1e-9, (
            f"GREEN ended early after {duration:.3f}s < min_green={min_green}s"
        )
        # Adaptive extension triggers only while elapsed < max_green and remaining < 2.0,
        # adding min(max_green - elapsed, 5.0) to phase_until; thus phase_until can exceed
        # phase_started + max_green by at most the < 2.0s remaining window plus one tick.
        assert duration <= max_green + 2.0 + dt + 1e-9, (
            f"GREEN exceeded max_green bound: {duration:.3f}s > {max_green}s (+2s window)"
        )

    # Confirm busy lanes actually extended beyond min_green, and light lanes yielded at min_green.
    heavy_durations = [d for d, heavy in completed_green_durations if heavy]
    light_durations = [d for d, heavy in completed_green_durations if not heavy]
    assert any(d > min_green for d in heavy_durations), "busy lane should extend beyond min_green"
    assert any(abs(d - min_green) <= dt + 1e-9 for d in light_durations), (
        "light-demand lane should yield at min_green"
    )


def test_light_demand_yields_exactly_at_min_green():
    """When demand is below extension threshold (< 6), GREEN never exceeds min_green."""
    min_green = 7.0
    controller = make_controller(min_green=min_green, max_green=30.0, yellow=2.0, all_red=1.0)

    t = 0.0
    dt = 0.5
    green_start: float | None = None
    durations: list[float] = []

    for _ in range(240):
        prev_phase = controller.phase_state if controller._initialized else None
        controller.update(density(north=3, east=4, south=1, west=0), now=t)
        assert_safety_invariants(controller, now=t)
        if controller.phase_state == "GREEN" and prev_phase != "GREEN":
            green_start = t
        elif prev_phase == "GREEN" and controller.phase_state == "YELLOW":
            assert green_start is not None
            durations.append(t - green_start)
            green_start = None
        t += dt

    assert len(durations) >= 10
    for duration in durations:
        assert duration == pytest.approx(min_green, abs=1e-9)


# ---------------------------------------------------------------------------
# 3. Clearance Transitions (GREEN -> YELLOW -> ALL_RED -> next GREEN)
# ---------------------------------------------------------------------------


def test_clearance_transitions_green_yellow_all_red_before_next_green():
    """Every normal lane switch passes through YELLOW and ALL_RED with configured durations."""
    min_green, yellow, all_red = 5.0, 3.0, 2.0
    events: list[tuple[str, str, str, str, float | None]] = []
    controller = make_controller(
        min_green=min_green,
        max_green=15.0,
        yellow=yellow,
        all_red=all_red,
        adaptive=True,
        on_change=lambda *args: events.append(args),
    )

    rng = random.Random(99)
    t = 0.0
    dt = 0.5

    phase_history: list[tuple[float, str, str | None]] = []
    prev_lane_states: dict[str, str] | None = None
    phase_entered_at: float | None = None
    prev_phase: str | None = None

    yellow_durations: list[float] = []
    all_red_durations: list[float] = []

    for _ in range(320):
        counts = {lane: rng.randint(0, 10) for lane in controller.lanes}
        controller.update({"lane_counts": counts}, now=t)
        assert_safety_invariants(controller, now=t)

        cur_phase = controller.phase_state
        cur_lane_states = {lane: info["state"] for lane, info in controller.state.items()}

        if prev_phase is None:
            phase_history.append((t, cur_phase, controller.green_lane))
            phase_entered_at = t
        elif cur_phase != prev_phase:
            assert phase_entered_at is not None
            elapsed = t - phase_entered_at
            # Validate allowed phase transitions.
            allowed_next = {
                "GREEN": "YELLOW",
                "YELLOW": "ALL_RED",
                "ALL_RED": "GREEN",
            }
            assert cur_phase == allowed_next[prev_phase], (
                f"illegal phase transition {prev_phase} -> {cur_phase} at t={t}"
            )
            if prev_phase == "YELLOW":
                yellow_durations.append(elapsed)
                assert elapsed >= yellow - 1e-9, (
                    f"YELLOW clearance too short: {elapsed}s < {yellow}s"
                )
            elif prev_phase == "ALL_RED":
                all_red_durations.append(elapsed)
                assert elapsed >= all_red - 1e-9, (
                    f"ALL_RED clearance too short: {elapsed}s < {all_red}s"
                )
            phase_history.append((t, cur_phase, controller.green_lane))
            phase_entered_at = t

        # Validate per-lane transitions: never GREEN -> RED directly, never RED -> YELLOW.
        if prev_lane_states is not None:
            for lane in controller.lanes:
                old_s, new_s = prev_lane_states[lane], cur_lane_states[lane]
                if old_s != new_s:
                    assert (old_s, new_s) in {
                        ("RED", "GREEN"),
                        ("GREEN", "YELLOW"),
                        ("YELLOW", "RED"),
                    }, f"illegal lane transition on {lane!r}: {old_s} -> {new_s} at t={t}"

        prev_phase = cur_phase
        prev_lane_states = cur_lane_states
        t += dt

    assert len(yellow_durations) >= 8
    assert len(all_red_durations) >= 8

    # Verify every GREEN -> GREEN switch in phase_history had YELLOW and ALL_RED in between.
    green_indices = [i for i, (_, p, _) in enumerate(phase_history) if p == "GREEN"]
    assert len(green_indices) >= 8
    for idx_a, idx_b in zip(green_indices, green_indices[1:]):
        between = [phase_history[i][1] for i in range(idx_a + 1, idx_b)]
        assert between == ["YELLOW", "ALL_RED"], (
            f"expected YELLOW then ALL_RED between GREEN phases, got {between}"
        )
        lane_a = phase_history[idx_a][2]
        lane_b = phase_history[idx_b][2]
        assert lane_a != lane_b, "next GREEN after ALL_RED should switch to another lane"

    # Verify on_change callbacks emitted no duplicate no-op transitions and respected legal edges.
    assert events, "expected on_change events to be emitted"
    for lane, previous, new, _reason, _duration in events:
        assert lane in controller.lanes
        assert previous != new, f"no-op event emitted for {lane!r}: {previous} -> {new}"
        assert (previous, new) in {
            ("RED", "GREEN"),
            ("GREEN", "YELLOW"),
            ("YELLOW", "RED"),
        }, f"illegal callback transition on {lane!r}: {previous} -> {new}"


# ---------------------------------------------------------------------------
# 4. Emergency Preemption and Recovery
# ---------------------------------------------------------------------------


def test_emergency_preemption_on_red_lane_and_recovery_to_adaptive_cycling():
    """Emergency on a RED lane preempts safely, holds priority, clears via YELLOW->ALL_RED, and resumes adaptive cycling."""
    controller = make_controller(min_green=6, max_green=18, yellow=3, all_red=1, adaptive=True)

    # Start normal adaptive cycling with north busy -> north gets GREEN.
    t = 100.0
    dt = 0.5
    controller.update(density(north=12, east=2, south=1, west=0), now=t)
    status = assert_safety_invariants(controller, now=t)
    assert status["green_lane"] == "north"
    assert status["signals"]["west"]["state"] == "RED"
    assert status["emergency"] is False

    # Advance a couple of ticks during normal operation.
    for _ in range(4):
        t += dt
        controller.update(density(north=12, east=2, south=1, west=0), now=t)
        assert_safety_invariants(controller, now=t)

    # Emergency vehicle arrives on RED lane "west".
    emergency_start = t
    emergency_duration = 10.0
    controller.handle_emergency_vehicle("west", vehicle_type="AMBULANCE", duration=emergency_duration, now=t)
    status = assert_safety_invariants(controller, now=t)
    assert status["phase"] == "GREEN"
    assert status["green_lane"] == "west"
    assert status["signals"]["west"]["state"] == "GREEN"
    assert status["signals"]["north"]["state"] == "RED"
    assert status["emergency"] is True
    assert status["emergency_lane"] == "west"

    # During the entire emergency window, west stays GREEN even with heavy demand elsewhere.
    while t + dt < emergency_start + emergency_duration:
        t += dt
        controller.update(density(north=30, east=25, south=20, west=0), now=t)
        status = assert_safety_invariants(controller, now=t)
        assert status["phase"] == "GREEN"
        assert status["green_lane"] == "west"
        assert status["emergency"] is True
        assert status["emergency_lane"] == "west"

    # At emergency expiration, transition must go through YELLOW -> ALL_RED -> next GREEN.
    t = emergency_start + emergency_duration
    controller.update(density(north=30, east=5, south=2, west=0), now=t)
    status = assert_safety_invariants(controller, now=t)
    assert status["phase"] == "YELLOW"
    assert status["signals"]["west"]["state"] == "YELLOW"
    assert status["emergency"] is False
    assert status["emergency_lane"] is None

    # Wait through YELLOW clearance.
    t += 3.0
    controller.update(density(north=30, east=5, south=2, west=0), now=t)
    status = assert_safety_invariants(controller, now=t)
    assert status["phase"] == "ALL_RED"
    assert status["emergency"] is False

    # Wait through ALL_RED clearance -> adaptive scheduler picks highest-demand lane ("north").
    t += 1.0
    controller.update(density(north=30, east=5, south=2, west=0), now=t)
    status = assert_safety_invariants(controller, now=t)
    assert status["phase"] == "GREEN"
    assert status["green_lane"] == "north"
    assert status["emergency"] is False

    # Continue 200+ ticks of normal adaptive cycling to verify full recovery.
    rng = random.Random(2025)
    lanes_served_after_recovery = {status["green_lane"]}
    phases_after_recovery = {status["phase"]}
    for _ in range(220):
        t += dt
        counts = {lane: rng.randint(0, 12) for lane in controller.lanes}
        controller.update({"lane_counts": counts}, now=t)
        status = assert_safety_invariants(controller, now=t)
        assert status["emergency"] is False
        phases_after_recovery.add(status["phase"])
        if status["phase"] == "GREEN":
            lanes_served_after_recovery.add(status["green_lane"])

    assert phases_after_recovery == {"GREEN", "YELLOW", "ALL_RED"}
    assert len(lanes_served_after_recovery) >= 2


def test_emergency_clear_early_and_noop_when_inactive():
    """clear_emergency() exits priority via YELLOW -> ALL_RED -> GREEN and is a safe no-op when inactive."""
    events: list[tuple] = []
    controller = make_controller(
        min_green=6, max_green=20, yellow=2, all_red=1, on_change=lambda *a: events.append(a)
    )
    controller.update(density(north=10, east=4, south=0, west=0), now=0.0)
    assert_safety_invariants(controller, now=0.0)

    # Clearing when no emergency is active must not alter state or emit events.
    events.clear()
    before_state = copy.deepcopy(controller.state)
    before_phase = controller.phase_state
    before_green = controller.green_lane
    controller.clear_emergency(now=1.0)
    assert controller.state == before_state
    assert controller.phase_state == before_phase
    assert controller.green_lane == before_green
    assert events == []

    # Trigger emergency on south, then clear early.
    controller.handle_emergency_vehicle("south", "FIRE", duration=30.0, now=2.0)
    assert_safety_invariants(controller, now=2.0)
    assert controller.green_lane == "south"
    assert controller.get_signal_status(now=2.0)["emergency"] is True

    controller.clear_emergency(now=5.0)
    status = assert_safety_invariants(controller, now=5.0)
    assert status["phase"] == "YELLOW"
    assert status["signals"]["south"]["state"] == "YELLOW"
    assert status["emergency"] is False

    controller.update(density(north=10, east=4, south=0, west=0), now=7.0)
    assert assert_safety_invariants(controller, now=7.0)["phase"] == "ALL_RED"

    controller.update(density(north=10, east=4, south=0, west=0), now=8.0)
    status = assert_safety_invariants(controller, now=8.0)
    assert status["phase"] == "GREEN"
    assert status["green_lane"] == "north"


# ---------------------------------------------------------------------------
# 5. Manual Override and Invalid Lane Rejection
# ---------------------------------------------------------------------------


def test_manual_override_valid_lane_and_duration_clamping():
    """force_green switches to the requested lane, clamps sub-1s durations to >=1s, and recovers cleanly."""
    controller = make_controller(min_green=6, max_green=20, yellow=2, all_red=1)
    controller.update(density(north=8, east=1, south=0, west=0), now=0.0)
    assert controller.green_lane == "north"

    # Request a very short duration (0.2s); controller enforces at least 1.0s.
    controller.force_green("east", duration=0.2, reason="operator override", now=2.0)
    status = assert_safety_invariants(controller, now=2.0)
    assert status["phase"] == "GREEN"
    assert status["green_lane"] == "east"
    assert status["signals"]["north"]["state"] == "RED"

    # At t=2.5s (0.5s elapsed), override must still be active due to max(1.0, duration).
    controller.update(density(north=8, east=0, south=0, west=0), now=2.5)
    status = assert_safety_invariants(controller, now=2.5)
    assert status["phase"] == "GREEN"
    assert status["green_lane"] == "east"

    # At t=3.0s (1.0s elapsed), override expires into YELLOW -> ALL_RED -> GREEN.
    controller.update(density(north=8, east=0, south=0, west=0), now=3.0)
    assert assert_safety_invariants(controller, now=3.0)["phase"] == "YELLOW"
    controller.update(density(north=8, east=0, south=0, west=0), now=5.0)
    assert assert_safety_invariants(controller, now=5.0)["phase"] == "ALL_RED"
    controller.update(density(north=8, east=0, south=0, west=0), now=6.0)
    status = assert_safety_invariants(controller, now=6.0)
    assert status["phase"] == "GREEN"
    assert status["green_lane"] == "north"


@pytest.mark.parametrize("bad_lane", ["invalid", "", "NORTH", "up", None])
def test_manual_override_and_emergency_reject_invalid_lane_without_corrupting_state(bad_lane):
    """Invalid lane names raise ValueError and leave all controller state and callbacks untouched."""
    events: list[tuple] = []
    controller = make_controller(
        min_green=8, max_green=30, yellow=3, all_red=1, on_change=lambda *a: events.append(a)
    )
    controller.update(density(north=10, east=4, south=2, west=1), now=10.0)
    assert_safety_invariants(controller, now=10.0)
    events.clear()

    # Snapshot every piece of mutable state before the rejected calls.
    snap_state = copy.deepcopy(controller.state)
    snap_demand = copy.deepcopy(controller.demand)
    snap_green = controller.green_lane
    snap_phase = controller.phase_state
    snap_started = controller.phase_started
    snap_until = controller.phase_until
    snap_emergency_lane = controller._emergency_lane
    snap_emergency_until = controller._emergency_until
    snap_status = controller.get_signal_status(now=10.0)

    with pytest.raises(ValueError, match="unknown lane"):
        controller.force_green(bad_lane, duration=15.0, now=11.0)  # type: ignore[arg-type]

    with pytest.raises(ValueError, match="unknown lane"):
        controller.handle_emergency_vehicle(bad_lane, "AMBULANCE", duration=15.0, now=11.0)  # type: ignore[arg-type]

    assert controller.state == snap_state
    assert controller.demand == snap_demand
    assert controller.green_lane == snap_green
    assert controller.phase_state == snap_phase
    assert controller.phase_started == snap_started
    assert controller.phase_until == snap_until
    assert controller._emergency_lane == snap_emergency_lane
    assert controller._emergency_until == snap_emergency_until
    assert events == []

    # Controller continues operating normally after rejected overrides.
    after_status = assert_safety_invariants(controller, now=10.0)
    assert after_status["signals"] == snap_status["signals"]
    assert after_status["phase"] == snap_status["phase"]
    assert after_status["green_lane"] == snap_status["green_lane"]

    controller.update(density(north=0, east=4, south=2, west=1), now=18.0)
    assert assert_safety_invariants(controller, now=18.0)["phase"] == "YELLOW"


# ---------------------------------------------------------------------------
# 6. Starvation Prevention
# ---------------------------------------------------------------------------


def test_starvation_prevention_heavy_lane_does_not_starve_waiting_lane():
    """Sustained heavy traffic on north still yields after max_green so a waiting lane receives service."""
    controller = make_controller(min_green=5, max_green=12, yellow=2, all_red=1, adaptive=True)

    t = 0.0
    dt = 0.5
    green_entries: dict[str, int] = {lane: 0 for lane in controller.lanes}
    prev_phase: str | None = None

    for _ in range(260):
        # Sustained heavy load on north, persistent waiting traffic on east.
        controller.update(density(north=50, east=3, south=0, west=0), now=t)
        status = assert_safety_invariants(controller, now=t)
        if status["phase"] == "GREEN" and prev_phase != "GREEN":
            green_entries[status["green_lane"]] += 1
        prev_phase = status["phase"]
        t += dt

    assert green_entries["north"] >= 3
    assert green_entries["east"] >= 3, (
        f"waiting lane 'east' was starved under heavy 'north' traffic: {green_entries}"
    )


def test_starvation_prevention_all_waiting_lanes_served_in_queue_simulation():
    """In a 400+ tick queue simulation with one heavily congested lane, all 4 lanes with arrivals receive service."""
    controller = make_controller(min_green=5, max_green=12, yellow=2, all_red=1, adaptive=True)

    # Simulated vehicle queues: north has heavy continuous inflow; east/south/west
    # have steady moderate inflow; whichever lane is GREEN discharges vehicles.
    queues: dict[str, float] = {"north": 20.0, "east": 2.0, "south": 2.0, "west": 2.0}
    arrival_rates = {"north": 1.2, "east": 0.25, "south": 0.25, "west": 0.25}
    discharge_rate = 1.5

    t = 0.0
    dt = 0.5
    green_ticks: dict[str, int] = {lane: 0 for lane in controller.lanes}
    green_phases: dict[str, int] = {lane: 0 for lane in controller.lanes}
    prev_phase: str | None = None

    for _ in range(420):
        counts = {lane: int(round(q)) for lane, q in queues.items()}
        controller.update({"lane_counts": counts}, now=t)
        status = assert_safety_invariants(controller, now=t)

        if status["phase"] == "GREEN":
            active = status["green_lane"]
            green_ticks[active] += 1
            if prev_phase != "GREEN":
                green_phases[active] += 1

        # Evolve queues for next tick.
        for lane in controller.lanes:
            queues[lane] += arrival_rates[lane] * dt
            if status["signals"][lane]["state"] == "GREEN":
                queues[lane] = max(0.0, queues[lane] - discharge_rate * dt)

        prev_phase = status["phase"]
        t += dt

    for lane in controller.lanes:
        assert green_phases[lane] >= 2, (
            f"lane {lane!r} was starved (served {green_phases[lane]} times): {green_phases}"
        )
        assert green_ticks[lane] >= 10, (
            f"lane {lane!r} received insufficient green ticks: {green_ticks}"
        )
