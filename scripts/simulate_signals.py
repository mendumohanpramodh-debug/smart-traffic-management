#!/usr/bin/env python3
"""Deterministic traffic-signal simulation and replay CLI.

Simulates ``signal_control.smart_signal.SmartSignalController`` across
configurable synthetic traffic scenarios without requiring video, OpenCV,
or YOLO model weights.

Examples:
    python3 scripts/simulate_signals.py --scenario uniform --duration 300
    python3 scripts/simulate_signals.py --scenario emergency_spike --json
"""

from __future__ import annotations

import argparse
import json
import math
import random
import sys
from collections import deque
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from signal_control.smart_signal import SmartSignalController  # noqa: E402

SCENARIOS = ("uniform", "rush_hour", "asymmetric", "emergency_spike")
DEFAULT_LANES = "North,South,East,West"
DISCHARGE_RATE_VEH_PER_SEC = 0.6


def parse_lanes(lanes_arg: str) -> list[str]:
    """Parse and validate a comma-separated lane list."""
    if not isinstance(lanes_arg, str) or not lanes_arg.strip():
        raise ValueError("lanes must be a non-empty comma-separated list")
    raw_items = [item.strip() for item in lanes_arg.split(",")]
    lanes = [item for item in raw_items if item]
    if not lanes or len(lanes) != len(raw_items):
        raise ValueError("lanes must not contain empty entries")
    seen: set[str] = set()
    for lane in lanes:
        if lane in seen:
            raise ValueError(f"duplicate lane name: {lane!r}")
        seen.add(lane)
    return lanes


def _sample_poisson(rng: random.Random, lam: float) -> int:
    """Sample from Poisson(lam) deterministically using Knuth's algorithm."""
    if lam <= 0.0:
        return 0
    total = 0
    remaining = lam
    while remaining > 0.0:
        chunk = min(remaining, 20.0)
        remaining -= chunk
        limit = math.exp(-chunk)
        k = 0
        product = 1.0
        while True:
            k += 1
            product *= rng.random()
            if product <= limit:
                break
        total += k - 1
    return total


def _arrival_rates(
    scenario: str,
    lanes: list[str],
    t: float,
    duration: float,
) -> dict[str, float]:
    """Return per-lane arrival rates (vehicles/second) at simulation time ``t``."""
    progress = min(1.0, max(0.0, t / duration)) if duration > 0 else 0.0

    if scenario == "uniform":
        return {lane: 0.10 for lane in lanes}

    if scenario == "rush_hour":
        # Smooth bell-shaped surge peaking mid-simulation.
        surge = math.sin(math.pi * progress) ** 2
        rates: dict[str, float] = {}
        for idx, lane in enumerate(lanes):
            corridor_factor = 1.25 if idx < max(1, len(lanes) // 2) else 1.0
            rates[lane] = (0.08 + 0.16 * surge) * corridor_factor
        return rates

    if scenario == "asymmetric":
        rates = {}
        for idx, lane in enumerate(lanes):
            if idx == 0:
                rates[lane] = 0.32
            elif idx == 1:
                rates[lane] = 0.14
            else:
                rates[lane] = 0.04
        return rates

    if scenario == "emergency_spike":
        return {lane: 0.10 for lane in lanes}

    raise ValueError(f"unknown scenario: {scenario!r}")


def _build_emergency_schedule(duration: float, step: float) -> list[tuple[float, float]]:
    """Build deterministic (trigger_time, preemption_duration) pairs for emergency_spike."""
    if duration < step:
        return [(0.0, min(10.0, max(1.0, duration)))]
    preempt_dur = min(15.0, max(5.0, round(duration * 0.08, 1)))
    if duration >= 60.0:
        return [
            (round(duration * 0.25, 6), preempt_dur),
            (round(duration * 0.65, 6), preempt_dur),
        ]
    return [(round(duration * 0.30, 6), min(preempt_dur, max(1.0, duration * 0.25)))]


def run_simulation(
    scenario: str = "uniform",
    duration: float = 300.0,
    step: float = 1.0,
    seed: int = 42,
    lanes: list[str] | None = None,
    discharge_rate: float = DISCHARGE_RATE_VEH_PER_SEC,
) -> dict[str, Any]:
    """Run a deterministic traffic-signal simulation and return a structured report."""
    if scenario not in SCENARIOS:
        raise ValueError(f"unknown scenario {scenario!r}; expected one of {', '.join(SCENARIOS)}")
    if not isinstance(duration, (int, float)) or not math.isfinite(duration) or duration <= 0:
        raise ValueError("duration must be a positive finite number")
    if not isinstance(step, (int, float)) or not math.isfinite(step) or step <= 0:
        raise ValueError("step must be a positive finite number")
    if not isinstance(discharge_rate, (int, float)) or not math.isfinite(discharge_rate) or discharge_rate <= 0:
        raise ValueError("discharge_rate must be a positive finite number")

    lane_list = list(lanes) if lanes is not None else parse_lanes(DEFAULT_LANES)
    if not lane_list:
        raise ValueError("lanes must contain at least one lane")
    if len(set(lane_list)) != len(lane_list):
        raise ValueError("lanes must not contain duplicate names")

    rng = random.Random(seed)

    total_switches = 0
    last_green_lane: str | None = None

    def _on_signal_change(
        lane: str,
        previous: str,
        new: str,
        reason: str,
        change_duration: float | None,
    ) -> None:
        nonlocal total_switches, last_green_lane
        if new == "GREEN" and previous != "GREEN":
            if last_green_lane is not None and lane != last_green_lane:
                total_switches += 1
            last_green_lane = lane

    controller = SmartSignalController(
        config={
            "lanes": lane_list,
            "signal": {
                "min_green": 8,
                "max_green": 45,
                "yellow": 3,
                "all_red": 1,
                "adaptive": True,
            },
        },
        on_change=_on_signal_change,
    )

    queues: dict[str, deque[float]] = {lane: deque() for lane in lane_list}
    arrivals: dict[str, int] = {lane: 0 for lane in lane_list}
    served: dict[str, int] = {lane: 0 for lane in lane_list}
    max_queue: dict[str, int] = {lane: 0 for lane in lane_list}
    green_seconds: dict[str, float] = {lane: 0.0 for lane in lane_list}
    served_wait_seconds: dict[str, float] = {lane: 0.0 for lane in lane_list}
    discharge_budget: dict[str, float] = {lane: 0.0 for lane in lane_list}

    simultaneous_green_violations = 0
    emergency_preemptions = 0

    emergency_schedule = (
        _build_emergency_schedule(float(duration), float(step))
        if scenario == "emergency_spike"
        else []
    )
    next_emergency_idx = 0

    def _check_safety(now_t: float) -> None:
        nonlocal simultaneous_green_violations
        status = controller.get_signal_status(now=now_t)
        green_count = sum(
            1 for info in status["signals"].values() if info["state"] == "GREEN"
        )
        if green_count > 1:
            simultaneous_green_violations += 1

    t = 0.0
    eps = 1e-9
    while t < duration - eps:
        dt = min(float(step), float(duration) - t)

        # 1. Sample stochastic arrivals for this interval.
        rates = _arrival_rates(scenario, lane_list, t, float(duration))
        for lane in lane_list:
            new_vehicles = _sample_poisson(rng, rates[lane] * dt)
            if new_vehicles:
                arrivals[lane] += new_vehicles
                for _ in range(new_vehicles):
                    queues[lane].append(t)
            if len(queues[lane]) > max_queue[lane]:
                max_queue[lane] = len(queues[lane])

        # 2. Update adaptive signal controller with current queue counts.
        lane_counts = {lane: len(queues[lane]) for lane in lane_list}
        controller.update({"lane_counts": lane_counts}, now=t)
        _check_safety(t)

        # 3. Trigger scheduled emergency preemption(s) in emergency_spike.
        while (
            next_emergency_idx < len(emergency_schedule)
            and t + eps >= emergency_schedule[next_emergency_idx][0]
        ):
            _, preempt_dur = emergency_schedule[next_emergency_idx]
            next_emergency_idx += 1

            non_green = [lane for lane in lane_list if lane != controller.green_lane]
            target_lane = rng.choice(non_green) if non_green else lane_list[0]

            # Add an accompanying burst of vehicles on the emergency approach.
            burst = 3
            arrivals[target_lane] += burst
            for _ in range(burst):
                queues[target_lane].append(t)
            if len(queues[target_lane]) > max_queue[target_lane]:
                max_queue[target_lane] = len(queues[target_lane])

            controller.handle_emergency_vehicle(
                target_lane,
                vehicle_type="AMBULANCE",
                duration=preempt_dur,
                now=t,
            )
            emergency_preemptions += 1
            _check_safety(t)

        # 4. Discharge vehicles from the currently GREEN lane.
        status = controller.get_signal_status(now=t)
        signals = status["signals"]
        for lane in lane_list:
            if signals[lane]["state"] == "GREEN":
                green_seconds[lane] += dt
                discharge_budget[lane] += discharge_rate * dt
                can_serve = int(discharge_budget[lane])
                to_serve = min(len(queues[lane]), can_serve)
                if to_serve > 0:
                    discharge_budget[lane] -= to_serve
                    departure_t = t + dt
                    for _ in range(to_serve):
                        arrival_t = queues[lane].popleft()
                        served_wait_seconds[lane] += max(0.0, departure_t - arrival_t)
                    served[lane] += to_serve
                if not queues[lane]:
                    discharge_budget[lane] = 0.0
            else:
                discharge_budget[lane] = 0.0

        t += dt

    per_lane: dict[str, dict[str, Any]] = {}
    for lane in lane_list:
        remaining_wait = sum(max(0.0, float(duration) - arr_t) for arr_t in queues[lane])
        total_wait = served_wait_seconds[lane] + remaining_wait
        avg_wait = total_wait / arrivals[lane] if arrivals[lane] > 0 else 0.0
        per_lane[lane] = {
            "arrivals": arrivals[lane],
            "served": served[lane],
            "max_queue": max_queue[lane],
            "final_queue": len(queues[lane]),
            "green_seconds": round(green_seconds[lane], 2),
            "avg_wait_seconds": round(avg_wait, 2),
        }

    total_arrivals = sum(arrivals.values())
    total_served = sum(served.values())
    throughput_ratio = (total_served / total_arrivals) if total_arrivals > 0 else 1.0

    return {
        "scenario": scenario,
        "duration_seconds": float(duration),
        "step_seconds": float(step),
        "seed": int(seed),
        "lanes": lane_list,
        "summary": {
            "total_arrivals": total_arrivals,
            "total_served": total_served,
            "total_switches": total_switches,
            "throughput_ratio": round(throughput_ratio, 4),
            "emergency_preemptions": emergency_preemptions,
            "simultaneous_green_violations": simultaneous_green_violations,
        },
        "per_lane": per_lane,
    }


def format_json(report: dict[str, Any]) -> str:
    """Format a simulation report as deterministic pretty-printed JSON."""
    return json.dumps(report, indent=2)


def format_table(report: dict[str, Any]) -> str:
    """Format a simulation report as a clear human-readable ASCII table."""
    lanes = report["lanes"]
    per_lane = report["per_lane"]
    summary = report["summary"]

    lane_width = max(len("Lane"), *(len(lane) for lane in lanes))
    header = (
        f"{'Lane':<{lane_width}}  "
        f"{'Arrivals':>8}  "
        f"{'Served':>8}  "
        f"{'MaxQ':>6}  "
        f"{'FinalQ':>6}  "
        f"{'Green(s)':>9}  "
        f"{'AvgWait(s)':>10}"
    )
    divider = "-" * len(header)

    lines = [
        f"Traffic Signal Simulation Report",
        f"Scenario: {report['scenario']} | Duration: {report['duration_seconds']:.1f}s "
        f"| Step: {report['step_seconds']:.2f}s | Seed: {report['seed']}",
        divider,
        header,
        divider,
    ]

    for lane in lanes:
        metrics = per_lane[lane]
        lines.append(
            f"{lane:<{lane_width}}  "
            f"{metrics['arrivals']:>8d}  "
            f"{metrics['served']:>8d}  "
            f"{metrics['max_queue']:>6d}  "
            f"{metrics['final_queue']:>6d}  "
            f"{metrics['green_seconds']:>9.2f}  "
            f"{metrics['avg_wait_seconds']:>10.2f}"
        )

    safety_status = "PASS" if summary["simultaneous_green_violations"] == 0 else "FAIL"
    lines.extend(
        [
            divider,
            f"Total Arrivals: {summary['total_arrivals']}  "
            f"Total Served: {summary['total_served']}  "
            f"Throughput Ratio: {summary['throughput_ratio']:.4f}",
            f"Total Switches: {summary['total_switches']}  "
            f"Emergency Preemptions: {summary['emergency_preemptions']}",
            f"Simultaneous Green Violations: {summary['simultaneous_green_violations']} ({safety_status})",
        ]
    )
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Deterministic traffic-signal simulation and replay CLI."
    )
    parser.add_argument(
        "--scenario",
        choices=SCENARIOS,
        default="uniform",
        help="Synthetic traffic scenario to simulate (default: uniform).",
    )
    parser.add_argument(
        "--duration",
        type=float,
        default=300.0,
        help="Total simulation duration in seconds (default: 300).",
    )
    parser.add_argument(
        "--step",
        type=float,
        default=1.0,
        help="Simulation timestep in seconds (default: 1.0).",
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=42,
        help="Random seed for deterministic replay (default: 42).",
    )
    parser.add_argument(
        "--lanes",
        type=str,
        default=DEFAULT_LANES,
        help=f"Comma-separated lane names (default: {DEFAULT_LANES}).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit structured JSON report instead of a human-readable table.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        lanes = parse_lanes(args.lanes)
        report = run_simulation(
            scenario=args.scenario,
            duration=args.duration,
            step=args.step,
            seed=args.seed,
            lanes=lanes,
        )
    except ValueError as exc:
        parser.error(str(exc))

    if args.as_json:
        print(format_json(report))
    else:
        print(format_table(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
