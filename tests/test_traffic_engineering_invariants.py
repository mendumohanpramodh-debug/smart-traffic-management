"""Traffic-engineering safety, fairness, timing, preemption, and concurrency invariants.

Standalone, deterministic test suite exercising
``signal_control.smart_signal.SmartSignalController`` across thousands of
simulated ticks under seeded randomized demand traces, rapid load spikes,
empty intersections, emergency overrides/clears, and concurrent reads/writes.
"""

from __future__ import annotations

import random
import threading

import pytest

from signal_control.smart_signal import SmartSignalController

VALID_STATES = frozenset({"GREEN", "YELLOW", "RED"})
DEFAULT_LANES = ("north", "east", "south", "west")


class FakeClock:
    """Deterministic monotonic clock for monkeypatching ``time.monotonic``."""

    def __init__(self, start: float = 1000.0) -> None:
        self._now = float(start)
        self._lock = threading.Lock()

    def __call__(self) -> float:
        with self._lock:
            return self._now

    def advance(self, delta: float) -> float:
        if delta < 0:
            raise ValueError("monotonic clock cannot move backwards")
        with self._lock:
            self._now += float(delta)
            return self._now

    @property
    def now(self) -> float:
        return self()


def _make_controller(
    *,
    lanes: list[str] | tuple[str, ...] = DEFAULT_LANES,
    min_green: float = 8.0,
    max_green: float = 30.0,
    yellow: float = 3.0,
    all_red: float = 1.0,
    adaptive: bool = True,
    on_change=None,
) -> SmartSignalController:
    config = {
        "lanes": list(lanes),
        "signal": {
            "min_green": min_green,
            "max_green": max_green,
            "yellow": yellow,
            "all_red": all_red,
            "adaptive": adaptive,
        },
    }
    return SmartSignalController(config, on_change=on_change)


def _install_clock(monkeypatch: pytest.MonkeyPatch, start: float = 1000.0) -> FakeClock:
    clock = FakeClock(start=start)
    monkeypatch.setattr("signal_control.smart_signal.time.monotonic", clock)
    return clock


def _assert_snapshot_invariants(status: dict, lanes: tuple[str, ...] | list[str]) -> None:
    """Assert mutual exclusion and phase consistency on a single status snapshot."""
    signals = status["signals"]
    assert set(signals.keys()) == set(lanes)

    green_lanes: list[str] = []
    yellow_lanes: list[str] = []
    for lane in lanes:
        info = signals[lane]
        state = info["state"]
        assert state in VALID_STATES, f"unexpected signal state {state!r} on lane {lane!r}"
        assert info["remaining"] >= 0.0, f"negative remaining time on lane {lane!r}: {info['remaining']}"
        if state == "GREEN":
            green_lanes.append(lane)
        elif state == "YELLOW":
            yellow_lanes.append(lane)

    # Invariant 1: Mutual exclusion.
    assert len(green_lanes) <= 1, f"multiple GREEN lanes simultaneously: {green_lanes}"
    assert len(green_lanes) + len(yellow_lanes) <= 1, (
        f"conflicting active lanes (GREEN={green_lanes}, YELLOW={yellow_lanes})"
    )

    # Phase consistency with per-lane signal states.
    phase = status["phase"]
    green_lane = status["green_lane"]
    if phase == "GREEN":
        assert green_lane in lanes
        assert green_lanes == [green_lane]
        assert yellow_lanes == []
    elif phase == "YELLOW":
        assert green_lane in lanes
        assert green_lanes == []
        assert yellow_lanes == [green_lane]
    elif phase == "ALL_RED":
        assert green_lanes == []
        assert yellow_lanes == []
    else:
        pytest.fail(f"unexpected phase_state: {phase!r}")


# ---------------------------------------------------------------------------
# 1. Mutual Exclusion
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("seed", [1, 42, 2026])
def test_mutual_exclusion_under_seeded_randomized_demand_traces(monkeypatch, seed):
    """Across thousands of randomized demand ticks, at most 1 lane is GREEN or YELLOW."""
    clock = _install_clock(monkeypatch)
    rng = random.Random(seed)
    controller = _make_controller(min_green=6.0, max_green=24.0, yellow=3.0, all_red=1.0)

    ticks = 2500
    for _ in range(ticks):
        counts = {lane: rng.randint(0, 20) for lane in DEFAULT_LANES}
        controller.update({"lane_counts": counts})
        _assert_snapshot_invariants(controller.get_signal_status(), DEFAULT_LANES)
        clock.advance(0.5)


def test_mutual_exclusion_under_rapid_load_spikes_and_empty_intersections(monkeypatch):
    """Rapid load spikes, oscillating extremes, and empty intersections preserve mutual exclusion."""
    clock = _install_clock(monkeypatch)
    rng = random.Random(99)
    controller = _make_controller(min_green=5.0, max_green=20.0, yellow=2.0, all_red=1.0)

    # Phase A: Empty intersection (all zeros) for 600 ticks.
    for _ in range(600):
        controller.update({"lane_counts": {lane: 0 for lane in DEFAULT_LANES}})
        _assert_snapshot_invariants(controller.get_signal_status(), DEFAULT_LANES)
        clock.advance(0.5)

    # Phase B: Rapid alternating spikes (0 <-> 100) across lanes for 1200 ticks.
    for tick in range(1200):
        hot_lane = DEFAULT_LANES[(tick // 3) % len(DEFAULT_LANES)]
        counts = {
            lane: (100 if lane == hot_lane else (rng.choice([0, 1, 50]) if tick % 5 == 0 else 0))
            for lane in DEFAULT_LANES
        }
        controller.update({"lane_counts": counts})
        _assert_snapshot_invariants(controller.get_signal_status(), DEFAULT_LANES)
        clock.advance(0.5)

    # Phase C: Mixed spikes with intermittent emergency overrides and clears for 800 ticks.
    for tick in range(800):
        if tick % 97 == 10:
            target = DEFAULT_LANES[rng.randrange(len(DEFAULT_LANES))]
            controller.handle_emergency_vehicle(target, "AMBULANCE", duration=rng.choice([4.0, 10.0]))
            _assert_snapshot_invariants(controller.get_signal_status(), DEFAULT_LANES)
        elif tick % 97 == 25:
            controller.clear_emergency()
            _assert_snapshot_invariants(controller.get_signal_status(), DEFAULT_LANES)

        counts = {lane: rng.choice([0, 0, 5, 15, 60]) for lane in DEFAULT_LANES}
        controller.update({"lane_counts": counts})
        _assert_snapshot_invariants(controller.get_signal_status(), DEFAULT_LANES)
        clock.advance(0.5)


# ---------------------------------------------------------------------------
# 2. Clearance Safety
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("seed", [7, 123])
def test_clearance_safety_green_always_transitions_through_yellow_and_all_red(monkeypatch, seed):
    """Every normal GREEN -> RED transition passes through YELLOW and ALL_RED before a new GREEN."""
    clock = _install_clock(monkeypatch)
    rng = random.Random(seed)
    yellow_dur = 3.0
    all_red_dur = 1.0
    events: list[tuple[str, str, str, str, float | None]] = []

    controller = _make_controller(
        min_green=6.0,
        max_green=20.0,
        yellow=yellow_dur,
        all_red=all_red_dur,
        on_change=lambda lane, prev, new, reason, dur: events.append((lane, prev, new, reason, dur)),
    )

    prev_states = {lane: "RED" for lane in DEFAULT_LANES}
    yellow_started_at: dict[str, float] = {}
    all_red_started_at: float | None = None
    completed_clearances = 0

    for _ in range(3000):
        counts = {lane: rng.randint(0, 14) for lane in DEFAULT_LANES}
        controller.update({"lane_counts": counts})
        status = controller.get_signal_status()
        _assert_snapshot_invariants(status, DEFAULT_LANES)

        now = clock.now
        curr_states = {lane: status["signals"][lane]["state"] for lane in DEFAULT_LANES}

        for lane in DEFAULT_LANES:
            old, new = prev_states[lane], curr_states[lane]
            if old == new:
                continue
            # Forbidden direct transitions in normal cycling.
            assert not (old == "GREEN" and new == "RED"), (
                f"unsafe direct GREEN -> RED jump on lane {lane!r} at t={now}"
            )
            assert not (old == "RED" and new == "YELLOW"), (
                f"invalid RED -> YELLOW transition on lane {lane!r} at t={now}"
            )
            assert not (old == "YELLOW" and new == "GREEN"), (
                f"invalid YELLOW -> GREEN transition on lane {lane!r} at t={now}"
            )

            if old == "GREEN" and new == "YELLOW":
                yellow_started_at[lane] = now
            elif old == "YELLOW" and new == "RED":
                assert lane in yellow_started_at
                assert now - yellow_started_at[lane] >= yellow_dur - 1e-9
                all_red_started_at = now
            elif old == "RED" and new == "GREEN":
                # No other lane may be YELLOW when a new lane turns GREEN.
                other_yellows = [
                    other for other in DEFAULT_LANES if other != lane and prev_states[other] == "YELLOW"
                ]
                assert not other_yellows, (
                    f"lane {lane!r} turned GREEN while {other_yellows} was YELLOW at t={now}"
                )
                if all_red_started_at is not None:
                    assert now - all_red_started_at >= all_red_dur - 1e-9
                    completed_clearances += 1

        prev_states = curr_states
        clock.advance(0.5)

    # Verify the full event stream also contains zero forbidden transitions.
    allowed_normal_transitions = {("RED", "GREEN"), ("GREEN", "YELLOW"), ("YELLOW", "RED")}
    for lane, prev, new, reason, _ in events:
        assert (prev, new) in allowed_normal_transitions, (
            f"unexpected event transition {prev} -> {new} on lane {lane!r} (reason={reason!r})"
        )
    assert completed_clearances >= 50, f"expected many completed clearance cycles, got {completed_clearances}"


def test_emergency_exit_always_clears_through_yellow_and_all_red(monkeypatch):
    """Both emergency expiry and manual clear_emergency() pass through YELLOW -> ALL_RED -> GREEN."""
    clock = _install_clock(monkeypatch)
    controller = _make_controller(min_green=6.0, max_green=20.0, yellow=3.0, all_red=1.0)
    controller.update({"lane_counts": {"north": 8, "east": 4, "south": 4, "west": 4}})

    # Case 1: Natural expiry.
    controller.handle_emergency_vehicle("south", "FIRE_TRUCK", duration=5.0)
    assert controller.get_signal_status()["signals"]["south"]["state"] == "GREEN"

    clock.advance(5.0)
    controller.update({"lane_counts": {"north": 8, "east": 4, "south": 4, "west": 4}})
    status_yellow = controller.get_signal_status()
    assert status_yellow["phase"] == "YELLOW"
    assert status_yellow["signals"]["south"]["state"] == "YELLOW"
    _assert_snapshot_invariants(status_yellow, DEFAULT_LANES)

    clock.advance(3.0)
    controller.update({"lane_counts": {"north": 8, "east": 4, "south": 4, "west": 4}})
    status_all_red = controller.get_signal_status()
    assert status_all_red["phase"] == "ALL_RED"
    _assert_snapshot_invariants(status_all_red, DEFAULT_LANES)

    clock.advance(1.0)
    controller.update({"lane_counts": {"north": 8, "east": 4, "south": 4, "west": 4}})
    status_resumed = controller.get_signal_status()
    assert status_resumed["phase"] == "GREEN"
    assert status_resumed["green_lane"] != "south"
    _assert_snapshot_invariants(status_resumed, DEFAULT_LANES)

    # Case 2: Explicit clear_emergency().
    controller.force_green("west", duration=20.0, reason="manual override")
    assert controller.get_signal_status()["signals"]["west"]["state"] == "GREEN"

    clock.advance(4.0)
    controller.clear_emergency()
    status_yellow = controller.get_signal_status()
    assert status_yellow["phase"] == "YELLOW"
    assert status_yellow["signals"]["west"]["state"] == "YELLOW"
    _assert_snapshot_invariants(status_yellow, DEFAULT_LANES)

    clock.advance(3.0)
    controller.update({"lane_counts": {"north": 5, "east": 5, "south": 5, "west": 5}})
    assert controller.get_signal_status()["phase"] == "ALL_RED"

    clock.advance(1.0)
    controller.update({"lane_counts": {"north": 5, "east": 5, "south": 5, "west": 5}})
    status_next = controller.get_signal_status()
    assert status_next["phase"] == "GREEN"
    assert status_next["green_lane"] != "west"
    _assert_snapshot_invariants(status_next, DEFAULT_LANES)


# ---------------------------------------------------------------------------
# 3. Anti-Starvation Fairness
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "seed,arrival_rates",
    [
        (11, {"north": 0.4, "east": 0.4, "south": 0.4, "west": 0.4}),
        (29, {"north": 0.8, "east": 0.3, "south": 0.5, "west": 0.25}),
        (77, {"north": 1.0, "east": 0.2, "south": 0.2, "west": 0.2}),
    ],
)
def test_anti_starvation_fairness_under_sustained_queue_demand(monkeypatch, seed, arrival_rates):
    """Under sustained non-zero demand on all lanes, every lane receives green within bounded time/cycles."""
    clock = _install_clock(monkeypatch)
    rng = random.Random(seed)
    min_green = 6.0
    max_green = 18.0
    yellow = 2.0
    all_red = 1.0
    controller = _make_controller(
        min_green=min_green,
        max_green=max_green,
        yellow=yellow,
        all_red=all_red,
        adaptive=True,
    )

    # Realistic intersection queue model: red lanes accumulate arrivals; green lane discharges vehicles.
    queues: dict[str, float] = {lane: 3.0 for lane in DEFAULT_LANES}
    last_green_time: dict[str, float] = {lane: clock.now for lane in DEFAULT_LANES}
    max_wait_seconds: dict[str, float] = {lane: 0.0 for lane in DEFAULT_LANES}
    green_visits: dict[str, int] = {lane: 0 for lane in DEFAULT_LANES}
    green_phase_index = 0
    last_green_cycle: dict[str, int] = {lane: 0 for lane in DEFAULT_LANES}
    max_cycle_gap: dict[str, int] = {lane: 0 for lane in DEFAULT_LANES}
    prev_phase = "ALL_RED"
    prev_green_lane: str | None = None

    dt = 1.0
    for _ in range(1500):
        counts = {lane: max(1, int(round(queues[lane]))) for lane in DEFAULT_LANES}
        controller.update({"lane_counts": counts})
        status = controller.get_signal_status()
        _assert_snapshot_invariants(status, DEFAULT_LANES)

        phase = status["phase"]
        active = status["green_lane"]
        now = clock.now

        if phase == "GREEN" and (prev_phase != "GREEN" or active != prev_green_lane):
            green_phase_index += 1
            assert active is not None
            green_visits[active] += 1
            max_wait_seconds[active] = max(max_wait_seconds[active], now - last_green_time[active])
            max_cycle_gap[active] = max(max_cycle_gap[active], green_phase_index - last_green_cycle[active])
            last_green_time[active] = now
            last_green_cycle[active] = green_phase_index
        elif phase == "GREEN" and active is not None:
            last_green_time[active] = now

        # Advance queue state for next tick (saturation flow > total arrival rate).
        for lane in DEFAULT_LANES:
            # Sustained non-zero arrivals with small deterministic jitter.
            arrivals = arrival_rates[lane] * (0.85 + 0.3 * rng.random())
            if phase == "GREEN" and lane == active:
                queues[lane] = max(0.0, queues[lane] + arrivals - 2.5)
            else:
                queues[lane] = min(200.0, queues[lane] + arrivals)

        prev_phase = phase
        prev_green_lane = active
        clock.advance(dt)

    # Every lane must be served repeatedly and never starved.
    max_single_phase_s = max_green + 2.0 + yellow + all_red
    max_allowed_wait_s = max_single_phase_s * 12
    for lane in DEFAULT_LANES:
        assert green_visits[lane] >= 5, f"lane {lane!r} starved: only {green_visits[lane]} green phases"
        assert max_wait_seconds[lane] <= max_allowed_wait_s, (
            f"lane {lane!r} waited {max_wait_seconds[lane]:.1f}s (bound={max_allowed_wait_s:.1f}s)"
        )
        assert max_cycle_gap[lane] <= 12, (
            f"lane {lane!r} skipped for {max_cycle_gap[lane]} phases without green service"
        )


@pytest.mark.parametrize("lanes", [("north", "south"), ("north", "east", "south")])
def test_anti_starvation_fairness_non_adaptive_round_robin(monkeypatch, lanes):
    """Non-adaptive mode cycles through all lanes within bounded time even under skewed demand."""
    clock = _install_clock(monkeypatch)
    min_green = 4.0
    yellow = 1.0
    all_red = 1.0
    controller = _make_controller(
        lanes=lanes,
        min_green=min_green,
        max_green=20.0,
        yellow=yellow,
        all_red=all_red,
        adaptive=False,
    )

    skewed_counts = {lane: (50 if idx == 0 else 1) for idx, lane in enumerate(lanes)}
    visits = {lane: 0 for lane in lanes}
    prev_phase = "ALL_RED"
    prev_lane: str | None = None

    for _ in range(400):
        controller.update({"lane_counts": skewed_counts})
        status = controller.get_signal_status()
        _assert_snapshot_invariants(status, lanes)
        if status["phase"] == "GREEN" and (prev_phase != "GREEN" or status["green_lane"] != prev_lane):
            visits[status["green_lane"]] += 1
        prev_phase = status["phase"]
        prev_lane = status["green_lane"]
        clock.advance(0.5)

    assert min(visits.values()) >= 8, f"unfair round-robin distribution: {visits}"
    assert max(visits.values()) - min(visits.values()) <= 2, f"imbalanced round-robin counts: {visits}"


# ---------------------------------------------------------------------------
# 4. Minimum & Maximum Green Bounds
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "min_green,max_green,yellow,all_red",
    [
        (5.0, 15.0, 2.0, 1.0),
        (8.0, 25.0, 3.0, 1.0),
        (10.0, 35.0, 3.0, 2.0),
    ],
)
def test_normal_green_durations_respect_min_and_max_bounds(monkeypatch, min_green, max_green, yellow, all_red):
    """Normal (non-emergency) green phases never end before min_green and never exceed max_green bounds."""
    clock = _install_clock(monkeypatch)
    rng = random.Random(int(min_green * 100 + max_green))
    controller = _make_controller(
        min_green=min_green,
        max_green=max_green,
        yellow=yellow,
        all_red=all_red,
        adaptive=True,
    )

    # SmartSignalController._update_locked grants an extension of min(max_green - elapsed, 5.0)
    # whenever elapsed < max_green and remaining < 2.0, which bounds phase_until - phase_started
    # strictly below max_green + 2.0.
    dt = 0.5
    upper_bound = max_green + 2.0 + dt

    green_started_at: float | None = None
    observed_durations: list[float] = []
    prev_phase = "ALL_RED"

    for tick in range(2400):
        # Alternate between sustained heavy load (to trigger extensions up to max_green)
        # and light/randomized load (to exercise min_green termination).
        if (tick // 80) % 2 == 0:
            counts = {lane: 12 for lane in DEFAULT_LANES}
        else:
            counts = {lane: rng.randint(0, 12) for lane in DEFAULT_LANES}

        controller.update({"lane_counts": counts})
        status = controller.get_signal_status()
        _assert_snapshot_invariants(status, DEFAULT_LANES)

        phase = status["phase"]
        now = clock.now
        if phase == "GREEN" and prev_phase != "GREEN":
            green_started_at = now
        elif phase == "YELLOW" and prev_phase == "GREEN":
            assert green_started_at is not None
            duration = now - green_started_at
            observed_durations.append(duration)
            assert duration >= min_green - 1e-9, (
                f"green phase ended early: {duration:.2f}s < min_green={min_green:.2f}s"
            )
            assert duration <= upper_bound + 1e-9, (
                f"green phase exceeded max_green bound: {duration:.2f}s > {upper_bound:.2f}s"
            )
            green_started_at = None

        prev_phase = phase
        clock.advance(dt)

    assert len(observed_durations) >= 20
    # Confirm adaptive extension actually engaged past min_green under heavy load.
    assert max(observed_durations) > min_green + 1.0


def test_low_demand_and_non_adaptive_green_terminate_at_min_green(monkeypatch):
    """Without heavy demand (>=6) or when adaptive=False, green phases end right at min_green."""
    for adaptive, demand_value in ((True, 0), (True, 5), (False, 50)):
        clock = _install_clock(monkeypatch, start=500.0)
        min_green = 7.0
        controller = _make_controller(
            min_green=min_green,
            max_green=30.0,
            yellow=2.0,
            all_red=1.0,
            adaptive=adaptive,
        )

        green_start: float | None = None
        durations: list[float] = []
        prev_phase = "ALL_RED"
        dt = 0.5

        for _ in range(300):
            controller.update({"lane_counts": {lane: demand_value for lane in DEFAULT_LANES}})
            phase = controller.get_signal_status()["phase"]
            if phase == "GREEN" and prev_phase != "GREEN":
                green_start = clock.now
            elif phase == "YELLOW" and prev_phase == "GREEN":
                assert green_start is not None
                durations.append(clock.now - green_start)
                green_start = None
            prev_phase = phase
            clock.advance(dt)

        assert len(durations) >= 10
        for dur in durations:
            assert dur == pytest.approx(min_green, abs=dt), (
                f"expected min_green={min_green}s (adaptive={adaptive}, demand={demand_value}), got {dur}s"
            )


# ---------------------------------------------------------------------------
# 5. Emergency Preemption & Recovery
# ---------------------------------------------------------------------------


def test_emergency_preemption_expiry_clear_and_overlapping_overrides_recover_cleanly(monkeypatch):
    """Emergency overrides grant green, handle overlapping preemptions, and recover to adaptive cycling."""
    clock = _install_clock(monkeypatch)
    controller = _make_controller(min_green=6.0, max_green=20.0, yellow=2.0, all_red=1.0)
    rng = random.Random(31415)

    # Warm up normal adaptive cycling.
    for _ in range(30):
        controller.update({"lane_counts": {lane: rng.randint(1, 10) for lane in DEFAULT_LANES}})
        _assert_snapshot_invariants(controller.get_signal_status(), DEFAULT_LANES)
        clock.advance(0.5)

    # 1. Preempt with ambulance, then preempt again with a different lane before expiry.
    controller.handle_emergency_vehicle("east", "AMBULANCE", duration=12.0)
    assert controller.emergency_active is True
    status = controller.get_signal_status()
    assert status["emergency"] is True
    assert status["emergency_lane"] == "east"
    assert status["green_lane"] == "east"
    assert status["signals"]["east"]["state"] == "GREEN"
    _assert_snapshot_invariants(status, DEFAULT_LANES)

    clock.advance(4.0)
    controller.update({"lane_counts": {"north": 20, "east": 0, "south": 20, "west": 20}})
    assert controller.get_signal_status()["green_lane"] == "east"

    # Overlapping preemption switches directly to west with a fresh deadline.
    controller.force_green("west", duration=8.0, reason="police escort")
    status = controller.get_signal_status()
    assert controller.emergency_active is True
    assert status["emergency_lane"] == "west"
    assert status["green_lane"] == "west"
    assert status["signals"]["west"]["state"] == "GREEN"
    _assert_snapshot_invariants(status, DEFAULT_LANES)

    # Let overlapping preemption expire naturally.
    for _ in range(20):
        clock.advance(0.5)
        controller.update({"lane_counts": {"north": 10, "east": 2, "south": 2, "west": 2}})
        _assert_snapshot_invariants(controller.get_signal_status(), DEFAULT_LANES)

    assert controller.emergency_active is False
    assert controller.get_signal_status()["emergency"] is False

    # 2. Repeated override -> explicit clear -> adaptive recovery cycles.
    for target in DEFAULT_LANES:
        controller.handle_emergency_vehicle(target, "EMERGENCY", duration=15.0)
        assert controller.emergency_active is True
        assert controller.get_signal_status()["green_lane"] == target
        _assert_snapshot_invariants(controller.get_signal_status(), DEFAULT_LANES)

        clock.advance(3.0)
        controller.clear_emergency()
        assert controller.emergency_active is False
        assert controller.get_signal_status()["phase"] == "YELLOW"
        _assert_snapshot_invariants(controller.get_signal_status(), DEFAULT_LANES)

        # Idempotent second clear must not corrupt or strand state.
        controller.clear_emergency()
        assert controller.get_signal_status()["phase"] == "YELLOW"

        # Step through recovery and verify adaptive cycling continues cleanly.
        green_lanes_after_clear: set[str] = set()
        for step in range(80):
            clock.advance(0.5)
            # Rotate highest demand so adaptive scheduler must switch lanes.
            hot = DEFAULT_LANES[(step // 16) % len(DEFAULT_LANES)]
            counts = {lane: (10 if lane == hot else 1) for lane in DEFAULT_LANES}
            controller.update({"lane_counts": counts})
            snap = controller.get_signal_status()
            _assert_snapshot_invariants(snap, DEFAULT_LANES)
            assert snap["emergency"] is False
            if snap["phase"] == "GREEN" and snap["green_lane"] is not None:
                green_lanes_after_clear.add(snap["green_lane"])

        assert len(green_lanes_after_clear) >= 2, (
            f"controller stalled after clearing emergency on {target!r}: {green_lanes_after_clear}"
        )

    # 3. Unknown lane rejection leaves controller state intact.
    before = controller.get_signal_status()
    with pytest.raises(ValueError, match="unknown lane"):
        controller.force_green("diagonal", duration=10.0)
    after = controller.get_signal_status()
    assert after["phase"] == before["phase"]
    assert after["green_lane"] == before["green_lane"]
    _assert_snapshot_invariants(after, DEFAULT_LANES)


# ---------------------------------------------------------------------------
# 6. Thread-Safe Snapshot Consistency
# ---------------------------------------------------------------------------


def test_thread_safe_concurrent_updates_overrides_and_snapshots(monkeypatch):
    """Concurrent update(), overrides, clears, and get_signal_status() never observe torn states."""
    clock = _install_clock(monkeypatch)
    controller = _make_controller(min_green=3.0, max_green=10.0, yellow=1.0, all_red=0.5)
    controller.update({"lane_counts": {lane: 5 for lane in DEFAULT_LANES}})

    stop_event = threading.Event()
    errors: list[BaseException] = []
    snapshots_checked = 0
    count_lock = threading.Lock()

    def writer_loop() -> None:
        rng = random.Random(101)
        try:
            for step in range(800):
                clock.advance(0.25)
                counts = {lane: rng.randint(0, 15) for lane in DEFAULT_LANES}
                controller.update({"lane_counts": counts})
                if step % 60 == 15:
                    controller.handle_emergency_vehicle(
                        DEFAULT_LANES[step % len(DEFAULT_LANES)],
                        "AMBULANCE",
                        duration=3.0,
                    )
                elif step % 60 == 25:
                    controller.clear_emergency()
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)
        finally:
            stop_event.set()

    def reader_loop() -> None:
        nonlocal snapshots_checked
        local_count = 0
        try:
            while not stop_event.is_set() or local_count < 200:
                status = controller.get_signal_status()
                _assert_snapshot_invariants(status, DEFAULT_LANES)
                _ = controller.emergency_active
                local_count += 1
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)
        finally:
            with count_lock:
                snapshots_checked += local_count

    writer = threading.Thread(target=writer_loop, name="signal-writer")
    readers = [threading.Thread(target=reader_loop, name=f"signal-reader-{i}") for i in range(4)]

    writer.start()
    for reader in readers:
        reader.start()

    writer.join(timeout=5.0)
    assert not writer.is_alive(), "writer thread deadlocked"
    for reader in readers:
        reader.join(timeout=5.0)
        assert not reader.is_alive(), f"reader thread {reader.name} deadlocked"

    assert not errors, f"concurrent invariant violations or exceptions: {errors}"
    assert snapshots_checked >= 800


def test_on_change_callback_can_read_status_without_deadlocking(monkeypatch):
    """Events are dispatched outside the internal lock so callbacks can safely inspect status."""
    clock = _install_clock(monkeypatch)
    callback_snapshots: list[dict] = []
    controller: SmartSignalController | None = None

    def on_change(lane: str, previous: str, new: str, reason: str, duration: float | None) -> None:
        assert controller is not None
        snap = controller.get_signal_status()
        _assert_snapshot_invariants(snap, DEFAULT_LANES)
        callback_snapshots.append(snap)

    controller = _make_controller(min_green=4.0, max_green=12.0, yellow=2.0, all_red=1.0, on_change=on_change)

    for _ in range(100):
        controller.update({"lane_counts": {"north": 5, "east": 8, "south": 2, "west": 4}})
        clock.advance(0.5)

    controller.force_green("south", duration=5.0)
    clock.advance(2.0)
    controller.clear_emergency()

    assert len(callback_snapshots) >= 10
