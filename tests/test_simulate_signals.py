from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from scripts.simulate_signals import (
    SCENARIOS,
    format_json,
    format_table,
    main,
    parse_lanes,
    run_simulation,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT_PATH = REPO_ROOT / "scripts" / "simulate_signals.py"


@pytest.mark.parametrize("scenario", SCENARIOS)
def test_all_scenarios_run_and_preserve_invariants(scenario: str):
    report = run_simulation(scenario=scenario, duration=180.0, step=1.0, seed=42)

    assert report["scenario"] == scenario
    assert report["duration_seconds"] == 180.0
    assert report["step_seconds"] == 1.0
    assert report["seed"] == 42
    assert report["lanes"] == ["North", "South", "East", "West"]

    summary = report["summary"]
    assert summary["simultaneous_green_violations"] == 0
    assert summary["total_arrivals"] > 0
    assert summary["total_served"] > 0
    assert summary["total_switches"] > 0
    assert 0.0 <= summary["throughput_ratio"] <= 1.0

    total_arrivals = 0
    total_served = 0
    total_green = 0.0
    for lane in report["lanes"]:
        metrics = report["per_lane"][lane]
        assert set(metrics.keys()) == {
            "arrivals",
            "served",
            "max_queue",
            "final_queue",
            "green_seconds",
            "avg_wait_seconds",
        }
        assert metrics["arrivals"] >= 0
        assert metrics["served"] >= 0
        assert metrics["max_queue"] >= metrics["final_queue"] >= 0
        assert metrics["served"] + metrics["final_queue"] == metrics["arrivals"]
        assert metrics["green_seconds"] >= 0.0
        assert metrics["avg_wait_seconds"] >= 0.0
        total_arrivals += metrics["arrivals"]
        total_served += metrics["served"]
        total_green += metrics["green_seconds"]

    assert total_arrivals == summary["total_arrivals"]
    assert total_served == summary["total_served"]
    assert total_green > 0.0
    assert total_green <= report["duration_seconds"] + 1e-6


def test_emergency_spike_triggers_preemptions():
    report = run_simulation(scenario="emergency_spike", duration=180.0, step=1.0, seed=7)
    assert report["summary"]["emergency_preemptions"] >= 1
    assert report["summary"]["simultaneous_green_violations"] == 0

    uniform_report = run_simulation(scenario="uniform", duration=180.0, step=1.0, seed=7)
    assert uniform_report["summary"]["emergency_preemptions"] == 0


def test_asymmetric_scenario_favors_heavy_lane():
    report = run_simulation(scenario="asymmetric", duration=300.0, step=1.0, seed=42)
    north = report["per_lane"]["North"]
    east = report["per_lane"]["East"]
    west = report["per_lane"]["West"]

    assert north["arrivals"] > east["arrivals"]
    assert north["arrivals"] > west["arrivals"]
    assert north["green_seconds"] > east["green_seconds"]
    assert north["green_seconds"] > west["green_seconds"]


def test_rush_hour_has_higher_demand_than_uniform():
    uniform = run_simulation(scenario="uniform", duration=300.0, step=1.0, seed=42)
    rush = run_simulation(scenario="rush_hour", duration=300.0, step=1.0, seed=42)
    assert rush["summary"]["total_arrivals"] > uniform["summary"]["total_arrivals"]


@pytest.mark.parametrize("scenario", SCENARIOS)
def test_deterministic_reproducibility_with_same_seed(scenario: str):
    run_a = run_simulation(scenario=scenario, duration=120.0, step=1.0, seed=123)
    run_b = run_simulation(scenario=scenario, duration=120.0, step=1.0, seed=123)
    assert run_a == run_b
    assert format_json(run_a) == format_json(run_b)
    assert format_table(run_a) == format_table(run_b)


def test_different_seeds_produce_different_results():
    run_a = run_simulation(scenario="uniform", duration=200.0, step=1.0, seed=1)
    run_b = run_simulation(scenario="uniform", duration=200.0, step=1.0, seed=999)
    assert run_a["per_lane"] != run_b["per_lane"]


@pytest.mark.parametrize("step", [0.5, 1.0, 2.5, 5.0])
def test_zero_simultaneous_green_violations_across_steps_and_custom_lanes(step: float):
    for scenario in SCENARIOS:
        report = run_simulation(
            scenario=scenario,
            duration=100.0,
            step=step,
            seed=42,
            lanes=["L1", "L2", "L3"],
        )
        assert report["summary"]["simultaneous_green_violations"] == 0
        assert report["lanes"] == ["L1", "L2", "L3"]


def test_cli_json_output(capsys: pytest.CaptureFixture[str]):
    exit_code = main(
        [
            "--scenario",
            "asymmetric",
            "--duration",
            "60",
            "--step",
            "1.0",
            "--seed",
            "11",
            "--lanes",
            "A,B,C",
            "--json",
        ]
    )
    assert exit_code == 0
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["scenario"] == "asymmetric"
    assert payload["lanes"] == ["A", "B", "C"]
    assert payload["seed"] == 11
    assert payload["summary"]["simultaneous_green_violations"] == 0
    assert set(payload["per_lane"].keys()) == {"A", "B", "C"}


def test_cli_text_output(capsys: pytest.CaptureFixture[str]):
    exit_code = main(["--scenario", "uniform", "--duration", "60", "--seed", "42"])
    assert exit_code == 0
    captured = capsys.readouterr()
    assert "Traffic Signal Simulation Report" in captured.out
    assert "Scenario: uniform" in captured.out
    assert "North" in captured.out
    assert "Simultaneous Green Violations: 0 (PASS)" in captured.out
    assert "Throughput Ratio:" in captured.out
    assert "Total Switches:" in captured.out


def test_cli_subprocess_reproducible_json():
    cmd = [
        sys.executable,
        str(SCRIPT_PATH),
        "--scenario",
        "emergency_spike",
        "--duration",
        "90",
        "--step",
        "1.0",
        "--seed",
        "77",
        "--json",
    ]
    res1 = subprocess.run(cmd, capture_output=True, text=True, check=True)
    res2 = subprocess.run(cmd, capture_output=True, text=True, check=True)
    assert res1.stdout == res2.stdout
    data = json.loads(res1.stdout)
    assert data["summary"]["simultaneous_green_violations"] == 0
    assert data["summary"]["emergency_preemptions"] >= 1


@pytest.mark.parametrize(
    "bad_argv",
    [
        ["--scenario", "invalid_scenario"],
        ["--duration", "0"],
        ["--duration", "-10"],
        ["--duration", "nan"],
        ["--duration", "inf"],
        ["--step", "0"],
        ["--step", "-0.5"],
        ["--step", "nan"],
        ["--lanes", ""],
        ["--lanes", "North, ,South"],
        ["--lanes", "North,North"],
    ],
)
def test_cli_invalid_arguments_exit_nonzero(bad_argv: list[str], capsys: pytest.CaptureFixture[str]):
    with pytest.raises(SystemExit) as exc_info:
        main(bad_argv)
    assert exc_info.value.code != 0
    captured = capsys.readouterr()
    assert captured.err.strip() != ""


def test_parse_lanes_validation():
    assert parse_lanes(" North , South , East ") == ["North", "South", "East"]
    with pytest.raises(ValueError, match="non-empty"):
        parse_lanes("   ")
    with pytest.raises(ValueError, match="empty entries"):
        parse_lanes("North,,South")
    with pytest.raises(ValueError, match="duplicate"):
        parse_lanes("North,South,North")


def test_run_simulation_direct_validation():
    with pytest.raises(ValueError, match="unknown scenario"):
        run_simulation(scenario="bogus")
    with pytest.raises(ValueError, match="duration"):
        run_simulation(duration=0)
    with pytest.raises(ValueError, match="step"):
        run_simulation(step=-1.0)
    with pytest.raises(ValueError, match="at least one lane"):
        run_simulation(lanes=[])
    with pytest.raises(ValueError, match="duplicate"):
        run_simulation(lanes=["North", "North"])
