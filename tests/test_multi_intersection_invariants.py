"""Standalone multi-intersection concurrency, isolation, and scale invariant tests.

Self-contained against ``main``'s ``SmartSignalController`` and ``Database``
without requiring ``cv2``, ``PyYAML``, or YOLO weights.
"""

from __future__ import annotations

import gc
import sqlite3
import threading
import time
import tracemalloc
from dataclasses import dataclass
from pathlib import Path

from core.db import Database
from signal_control.smart_signal import SmartSignalController


@dataclass(frozen=True)
class _SiteSpec:
    site_id: str
    lanes: tuple[str, ...]
    min_green: float
    max_green: float
    yellow: float
    all_red: float
    adaptive: bool
    emergency_tick: int | None = None
    emergency_lane_idx: int = 0
    emergency_duration: float = 12.0
    emergency_clear_tick: int | None = None
    emergency_vehicle: str = "AMBULANCE"


def _build_site_specs() -> list[_SiteSpec]:
    """Return 8 heterogeneous intersection specifications for isolation testing."""
    lane_counts = (2, 3, 4, 5, 6, 7, 4, 3)
    specs: list[_SiteSpec] = []
    for idx, count in enumerate(lane_counts):
        site_id = f"site_{idx}"
        lanes = tuple(f"{site_id}:lane_{lane_idx}" for lane_idx in range(count))
        emergency_tick = None
        emergency_lane_idx = 0
        emergency_duration = 12.0
        emergency_clear_tick = None
        emergency_vehicle = "AMBULANCE"

        if idx == 0:
            emergency_tick = 20
            emergency_lane_idx = 1
            emergency_duration = 10.0
            emergency_vehicle = "AMBULANCE"
        elif idx == 2:
            emergency_tick = 35
            emergency_lane_idx = count - 1
            emergency_duration = 20.0
            emergency_clear_tick = 43
            emergency_vehicle = "FIRE_TRUCK"
        elif idx == 5:
            emergency_tick = 50
            emergency_lane_idx = 3
            emergency_duration = 12.0
            emergency_vehicle = "POLICE"

        specs.append(
            _SiteSpec(
                site_id=site_id,
                lanes=lanes,
                min_green=float(4 + (idx % 4)),
                max_green=float(12 + (idx % 3) * 4),
                yellow=2.0,
                all_red=1.0,
                adaptive=(idx != 7),
                emergency_tick=emergency_tick,
                emergency_lane_idx=emergency_lane_idx,
                emergency_duration=emergency_duration,
                emergency_clear_tick=emergency_clear_tick,
                emergency_vehicle=emergency_vehicle,
            )
        )
    return specs


def _make_controller(spec: _SiteSpec, on_change=None) -> SmartSignalController:
    config = {
        "lanes": list(spec.lanes),
        "signal": {
            "min_green": spec.min_green,
            "max_green": spec.max_green,
            "yellow": spec.yellow,
            "all_red": spec.all_red,
            "adaptive": spec.adaptive,
        },
    }
    return SmartSignalController(config=config, on_change=on_change)


def _asymmetric_demand(spec: _SiteSpec, tick: int) -> dict[str, int]:
    """Deterministic asymmetric vehicle counts per lane for a given site and tick."""
    site_num = int(spec.site_id.split("_")[1])
    counts: dict[str, int] = {}
    for lane_idx, lane in enumerate(spec.lanes):
        # Rotate heavy-demand focus while preserving clear asymmetry across lanes.
        phase_shift = (tick // 15 + site_num) % len(spec.lanes)
        if lane_idx == phase_shift:
            counts[lane] = 8 + ((tick + site_num) % 5)
        elif (lane_idx + 1) % len(spec.lanes) == phase_shift:
            counts[lane] = 2 + (tick % 3)
        else:
            counts[lane] = 0 if (tick + lane_idx) % 2 == 0 else 1
    return counts


def _assert_signal_invariants(status: dict, expected_lanes: tuple[str, ...], site_id: str, tick: int) -> None:
    """Assert strict single-intersection mutual-exclusion and state invariants."""
    signals = status["signals"]
    assert tuple(signals.keys()) == expected_lanes, (
        f"{site_id} tick {tick}: lane set mismatch {tuple(signals.keys())} != {expected_lanes}"
    )

    green_lanes = [lane for lane, info in signals.items() if info["state"] == "GREEN"]
    yellow_lanes = [lane for lane, info in signals.items() if info["state"] == "YELLOW"]
    non_red_lanes = [lane for lane, info in signals.items() if info["state"] != "RED"]

    # Fundamental safety invariant: at most one lane may be non-RED at any instant.
    assert len(non_red_lanes) <= 1, (
        f"{site_id} tick {tick}: mutual-exclusion violation, non-RED lanes={non_red_lanes}"
    )

    for lane, info in signals.items():
        assert info["state"] in ("RED", "YELLOW", "GREEN"), (
            f"{site_id} tick {tick}: invalid state {info['state']!r} on {lane}"
        )
        assert info["remaining"] >= 0.0, (
            f"{site_id} tick {tick}: negative remaining {info['remaining']} on {lane}"
        )

    phase = status["phase"]
    if phase == "GREEN":
        assert len(green_lanes) == 1, f"{site_id} tick {tick}: GREEN phase with green_lanes={green_lanes}"
        assert len(yellow_lanes) == 0, f"{site_id} tick {tick}: GREEN phase with yellow_lanes={yellow_lanes}"
        assert status["green_lane"] == green_lanes[0]
    elif phase == "YELLOW":
        assert len(yellow_lanes) == 1, f"{site_id} tick {tick}: YELLOW phase with yellow_lanes={yellow_lanes}"
        assert len(green_lanes) == 0, f"{site_id} tick {tick}: YELLOW phase with green_lanes={green_lanes}"
        assert status["green_lane"] == yellow_lanes[0]
    elif phase == "ALL_RED":
        assert len(non_red_lanes) == 0, f"{site_id} tick {tick}: ALL_RED phase with non_red={non_red_lanes}"
    else:  # pragma: no cover - defensive guard
        raise AssertionError(f"{site_id} tick {tick}: unexpected phase {phase!r}")


def _run_site_simulation(
    spec: _SiteSpec,
    ticks: int,
    *,
    barrier: threading.Barrier | None = None,
    record_trace: bool = False,
) -> tuple[list[tuple[str, str, str, str, float | None]], list[tuple[str, str | None, bool, str | None]]]:
    events: list[tuple[str, str, str, str, float | None]] = []
    trace: list[tuple[str, str | None, bool, str | None]] = []

    def on_change(lane: str, previous: str, new: str, reason: str, duration: float | None) -> None:
        events.append((lane, previous, new, reason, duration))

    controller = _make_controller(spec, on_change=on_change)
    if barrier is not None:
        barrier.wait()

    base_time = 1000.0
    saw_emergency = False
    saw_post_emergency_recovery = False

    for tick in range(ticks):
        now = base_time + float(tick)
        demand = _asymmetric_demand(spec, tick)

        if spec.emergency_tick is not None and tick == spec.emergency_tick:
            target_lane = spec.lanes[spec.emergency_lane_idx]
            controller.handle_emergency_vehicle(
                target_lane,
                vehicle_type=spec.emergency_vehicle,
                duration=spec.emergency_duration,
                now=now,
            )
        elif spec.emergency_clear_tick is not None and tick == spec.emergency_clear_tick:
            controller.clear_emergency(now=now)
        else:
            controller.update({"lane_counts": demand}, now=now)

        status = controller.get_signal_status(now=now)
        _assert_signal_invariants(status, spec.lanes, spec.site_id, tick)

        if spec.emergency_tick is None:
            assert status["emergency"] is False, (
                f"{spec.site_id} tick {tick}: unexpected emergency state on non-preempted site"
            )
            assert status["emergency_lane"] is None
        else:
            target_lane = spec.lanes[spec.emergency_lane_idx]
            if status["emergency"]:
                saw_emergency = True
                assert status["emergency_lane"] == target_lane
                assert status["green_lane"] == target_lane
                assert status["phase"] == "GREEN"
            elif saw_emergency and status["phase"] == "GREEN":
                saw_post_emergency_recovery = True

        if record_trace:
            trace.append((status["phase"], status["green_lane"], status["emergency"], status["emergency_lane"]))

    # Verify all emitted callback events strictly belong to this intersection.
    expected_lane_set = set(spec.lanes)
    for lane, _prev, _new, reason, _duration in events:
        assert lane in expected_lane_set, f"{spec.site_id}: foreign lane {lane!r} in callback events"
        if spec.emergency_tick is None:
            assert "emergency" not in reason.lower(), (
                f"{spec.site_id}: unexpected emergency callback reason {reason!r}"
            )

    if spec.emergency_tick is not None:
        assert saw_emergency, f"{spec.site_id}: emergency preemption never activated"
        assert saw_post_emergency_recovery, f"{spec.site_id}: did not recover to normal GREEN after emergency"

    assert controller._pending_events == []
    return events, trace


def test_n_intersection_concurrent_signal_isolation() -> None:
    """8 concurrent SmartSignalController instances must remain isolated with zero mutual-exclusion violations."""
    specs = _build_site_specs()
    assert len(specs) == 8

    barrier = threading.Barrier(len(specs))
    errors: list[BaseException] = []
    event_counts: dict[str, int] = {}
    results_lock = threading.Lock()

    def worker(spec: _SiteSpec) -> None:
        try:
            events, _ = _run_site_simulation(spec, ticks=120, barrier=barrier)
            with results_lock:
                event_counts[spec.site_id] = len(events)
        except BaseException as exc:  # pragma: no cover
            with results_lock:
                errors.append(exc)

    threads = [threading.Thread(target=worker, args=(spec,), name=f"worker-{spec.site_id}") for spec in specs]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=15.0)
        assert not thread.is_alive(), f"{thread.name} timed out"

    assert errors == [], f"concurrent isolation errors: {errors}"
    assert len(event_counts) == 8
    assert all(count > 0 for count in event_counts.values()), f"expected transitions on all sites: {event_counts}"


def test_concurrent_multi_intersection_matches_isolated_sequential_baseline() -> None:
    """Concurrent multi-intersection traces must match isolated sequential execution bit-for-bit."""
    specs = _build_site_specs()
    ticks = 100

    sequential_traces: dict[str, list[tuple[str, str | None, bool, str | None]]] = {}
    sequential_events: dict[str, list[tuple[str, str, str, str, float | None]]] = {}
    for spec in specs:
        events, trace = _run_site_simulation(spec, ticks=ticks, record_trace=True)
        sequential_events[spec.site_id] = events
        sequential_traces[spec.site_id] = trace

    barrier = threading.Barrier(len(specs))
    concurrent_traces: dict[str, list[tuple[str, str | None, bool, str | None]]] = {}
    concurrent_events: dict[str, list[tuple[str, str, str, str, float | None]]] = {}
    errors: list[BaseException] = []
    results_lock = threading.Lock()

    def worker(spec: _SiteSpec) -> None:
        try:
            events, trace = _run_site_simulation(spec, ticks=ticks, barrier=barrier, record_trace=True)
            with results_lock:
                concurrent_events[spec.site_id] = events
                concurrent_traces[spec.site_id] = trace
        except BaseException as exc:  # pragma: no cover
            with results_lock:
                errors.append(exc)

    threads = [threading.Thread(target=worker, args=(spec,)) for spec in specs]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=15.0)
        assert not thread.is_alive()

    assert errors == [], f"concurrent baseline parity errors: {errors}"
    for spec in specs:
        assert concurrent_traces[spec.site_id] == sequential_traces[spec.site_id], (
            f"{spec.site_id}: concurrent trace diverged from isolated sequential baseline"
        )
        assert concurrent_events[spec.site_id] == sequential_events[spec.site_id], (
            f"{spec.site_id}: concurrent events diverged from isolated sequential baseline"
        )


def test_multi_intersection_sqlite_wal_telemetry_concurrency(tmp_path: Path) -> None:
    """Concurrent multi-site writers and readers on WAL-mode Database must conserve exact row counts with zero lock errors."""
    db_path = tmp_path / "multi_intersection.db"
    db = Database(db_path)
    try:
        with db._connect() as conn:
            journal_mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        assert str(journal_mode).lower() == "wal"

        num_sites = 8
        num_readers = 4
        lanes_per_site = 3
        iterations_per_site = 25
        violation_types = ("RED_LIGHT", "FOOTPATH", "NO_HELMET")

        barrier = threading.Barrier(num_sites + num_readers)
        writers_done = threading.Event()
        errors: list[BaseException] = []
        errors_lock = threading.Lock()
        reader_samples = {"summary": 0, "violations": 0, "signals": 0}
        samples_lock = threading.Lock()

        def site_writer(site_idx: int) -> None:
            site_tag = f"site_{site_idx}"
            lanes = [f"{site_tag}:lane_{j}" for j in range(lanes_per_site)]
            try:
                barrier.wait()
                for step in range(iterations_per_site):
                    counts = {lane: site_idx + j + 1 for j, lane in enumerate(lanes)}
                    levels = {lane: "MEDIUM" if count >= 5 else "LIGHT" for lane, count in counts.items()}
                    db.log_lane_metrics(counts, levels)

                    active_lane = lanes[step % lanes_per_site]
                    db.log_signal_event(
                        active_lane,
                        "GREEN" if step % 2 == 0 else "YELLOW",
                        previous_state="RED" if step % 2 == 0 else "GREEN",
                        reason=f"{site_tag}-adaptive",
                        duration=8.0,
                    )

                    vtype = violation_types[(site_idx + step) % len(violation_types)]
                    row_id = db.log_violation(
                        vtype,
                        lane_id=active_lane,
                        vehicle_class="car",
                        confidence=0.9,
                        bbox=[10, 20, 60, 80],
                        details={"site": site_tag, "step": step},
                        camera_id=f"{site_tag}-cam-1",
                    )
                    assert row_id > 0
            except BaseException as exc:  # pragma: no cover
                with errors_lock:
                    errors.append(exc)

        def telemetry_reader() -> None:
            local_summary = 0
            local_violations = 0
            local_signals = 0
            try:
                barrier.wait()
                while not writers_done.is_set() or local_summary < 5:
                    snap = db.summary(hours=24)
                    assert snap["window_hours"] == 24
                    assert snap["violations"] >= 0
                    assert snap["signal_changes"] >= 0
                    assert isinstance(snap["violations_by_type"], dict)
                    assert isinstance(snap["average_lane_counts"], dict)
                    local_summary += 1

                    recent_v = db.recent_violations(limit=25)
                    assert isinstance(recent_v, list)
                    assert len(recent_v) <= 25
                    local_violations += 1

                    recent_s = db.recent_signals(limit=25)
                    assert isinstance(recent_s, list)
                    assert len(recent_s) <= 25
                    local_signals += 1
            except BaseException as exc:  # pragma: no cover
                with errors_lock:
                    errors.append(exc)
            finally:
                with samples_lock:
                    reader_samples["summary"] += local_summary
                    reader_samples["violations"] += local_violations
                    reader_samples["signals"] += local_signals

        writer_threads = [
            threading.Thread(target=site_writer, args=(idx,), name=f"db-writer-{idx}") for idx in range(num_sites)
        ]
        reader_threads = [
            threading.Thread(target=telemetry_reader, name=f"db-reader-{idx}") for idx in range(num_readers)
        ]

        for thread in writer_threads + reader_threads:
            thread.start()
        for thread in writer_threads:
            thread.join(timeout=30.0)
            assert not thread.is_alive(), f"{thread.name} timed out"
        writers_done.set()
        for thread in reader_threads:
            thread.join(timeout=30.0)
            assert not thread.is_alive(), f"{thread.name} timed out"

        assert errors == [], f"concurrent SQLite errors (expected zero OperationalError/locks): {errors}"
        assert not any(isinstance(exc, sqlite3.OperationalError) for exc in errors)
        assert reader_samples["summary"] >= num_readers * 5
        assert reader_samples["violations"] >= num_readers * 5

        expected_violations = num_sites * iterations_per_site
        expected_signals = num_sites * iterations_per_site
        expected_metrics = num_sites * iterations_per_site * lanes_per_site

        with db._connect() as conn:
            actual_violations = conn.execute("SELECT COUNT(*) FROM violations").fetchone()[0]
            actual_signals = conn.execute("SELECT COUNT(*) FROM signal_events").fetchone()[0]
            actual_metrics = conn.execute("SELECT COUNT(*) FROM lane_metrics").fetchone()[0]

            per_camera = dict(
                conn.execute("SELECT camera_id, COUNT(*) FROM violations GROUP BY camera_id").fetchall()
            )
            per_lane_metrics = dict(
                conn.execute("SELECT lane_id, COUNT(*) FROM lane_metrics GROUP BY lane_id").fetchall()
            )

        assert actual_violations == expected_violations
        assert actual_signals == expected_signals
        assert actual_metrics == expected_metrics

        for site_idx in range(num_sites):
            assert per_camera[f"site_{site_idx}-cam-1"] == iterations_per_site
            for lane_idx in range(lanes_per_site):
                assert per_lane_metrics[f"site_{site_idx}:lane_{lane_idx}"] == iterations_per_site

        final_summary = db.summary(hours=24)
        assert final_summary["violations"] == expected_violations
        assert final_summary["signal_changes"] == expected_signals
        assert sum(final_summary["violations_by_type"].values()) == expected_violations
        assert len(final_summary["average_lane_counts"]) == num_sites * lanes_per_site
        for site_idx in range(num_sites):
            for lane_idx in range(lanes_per_site):
                lane_key = f"site_{site_idx}:lane_{lane_idx}"
                assert final_summary["average_lane_counts"][lane_key] == float(site_idx + lane_idx + 1)

        recent_all = db.recent_violations(limit=expected_violations + 10)
        assert len(recent_all) == expected_violations
        assert len({row["id"] for row in recent_all}) == expected_violations
        assert db.violation_count(hours=24) == expected_violations
    finally:
        db.close()


def test_deterministic_scaling_benchmark_10_intersections_x_500_ticks() -> None:
    """10 intersections x 500 ticks must complete rapidly without lock contention or memory growth."""
    num_intersections = 10
    ticks_per_intersection = 500

    controllers = [
        SmartSignalController(
            config={
                "lanes": [f"ix_{i}:north", f"ix_{i}:east", f"ix_{i}:south", f"ix_{i}:west"],
                "signal": {
                    "min_green": 5,
                    "max_green": 15,
                    "yellow": 2,
                    "all_red": 1,
                    "adaptive": True,
                },
            }
        )
        for i in range(num_intersections)
    ]

    def run_pass(start_time: float, *, collect_latencies: bool = False) -> tuple[float, list[float]]:
        barrier = threading.Barrier(num_intersections)
        errors: list[BaseException] = []
        errors_lock = threading.Lock()
        per_site_latencies: list[list[float]] = [[] for _ in range(num_intersections)]

        def worker(idx: int) -> None:
            ctrl = controllers[idx]
            lanes = tuple(ctrl.lanes)
            site_id = f"ix_{idx}"
            samples = per_site_latencies[idx]
            try:
                barrier.wait()
                for tick in range(ticks_per_intersection):
                    now = start_time + float(tick)
                    focus = (tick // 10 + idx) % len(lanes)
                    demand = {
                        lane: (9 if j == focus else (2 if j == (focus + 1) % len(lanes) else 0))
                        for j, lane in enumerate(lanes)
                    }
                    t0 = time.perf_counter() if collect_latencies else 0.0
                    if tick == 100 and idx % 3 == 0:
                        ctrl.handle_emergency_vehicle(lanes[focus], "AMBULANCE", duration=8.0, now=now)
                    else:
                        ctrl.update({"lane_counts": demand}, now=now)
                    status = ctrl.get_signal_status(now=now)
                    if collect_latencies:
                        samples.append((time.perf_counter() - t0) * 1000.0)
                    _assert_signal_invariants(status, lanes, site_id, tick)
            except BaseException as exc:  # pragma: no cover
                with errors_lock:
                    errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(num_intersections)]
        t_start = time.perf_counter()
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=15.0)
            assert not thread.is_alive(), "scaling benchmark worker timed out"
        elapsed_s = time.perf_counter() - t_start
        assert errors == [], f"scaling benchmark errors: {errors}"
        all_latencies = [ms for site_samples in per_site_latencies for ms in site_samples]
        return elapsed_s, all_latencies

    # Timing and lock-contention pass without tracemalloc's global allocation hook.
    bench_elapsed, all_latencies = run_pass(start_time=0.0, collect_latencies=True)
    assert bench_elapsed < 5.0, f"10 intersections x 500 ticks took {bench_elapsed:.3f}s (expected < 5.0s)"
    all_latencies.sort()
    p95_ms = all_latencies[int(0.95 * (len(all_latencies) - 1))]
    assert p95_ms < 25.0, f"p95 per-tick latency too high under 10-thread concurrency: {p95_ms:.2f} ms"

    # Steady-state memory growth pass after warm-up.
    was_tracing = tracemalloc.is_tracing()
    if not was_tracing:
        tracemalloc.start()
    try:
        gc.collect()
        mem_before, _ = tracemalloc.get_traced_memory()

        mem_pass_elapsed, _ = run_pass(start_time=10_000.0, collect_latencies=False)

        gc.collect()
        mem_after, _ = tracemalloc.get_traced_memory()
    finally:
        if not was_tracing:
            tracemalloc.stop()

    mem_growth_bytes = mem_after - mem_before
    assert mem_pass_elapsed < 5.0, f"traced 10x500 ticks took {mem_pass_elapsed:.3f}s (expected < 5.0s)"
    assert mem_growth_bytes < 1_048_576, (
        f"unexpected steady-state memory growth across 5,000 ticks: {mem_growth_bytes} bytes"
    )
    assert all(ctrl._pending_events == [] for ctrl in controllers)
