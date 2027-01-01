from __future__ import annotations

import json
import math

import pytest

from signal_control.webster_optimizer import (
    PhaseFlowInput,
    WebsterResult,
    compute_webster_timing,
)


def test_textbook_two_phase_webster_cycle_and_delay():
    # L = 2 * 4 = 8 s; y1 = 540/1800 = 0.30, y2 = 360/1800 = 0.20 -> Y = 0.50
    # C_opt = (1.5 * 8 + 5) / (1 - 0.50) = 17 / 0.5 = 34.0 s
    # G_eff = 34 - 8 = 26.0 s -> g1 = 15.6 s, g2 = 10.4 s
    phases = [
        PhaseFlowInput("north_south", arrival_rate_vph=540.0),
        PhaseFlowInput("east_west", arrival_rate_vph=360.0),
    ]
    res = compute_webster_timing(phases)

    assert isinstance(res, WebsterResult)
    assert res.saturated is False
    assert res.total_lost_time_s == pytest.approx(8.0)
    assert res.critical_flow_ratio_y == pytest.approx(0.50)
    assert res.optimal_cycle_s == pytest.approx(34.0)
    assert res.effective_green_total_s == pytest.approx(26.0)
    assert res.phase_greens_s["north_south"] == pytest.approx(15.6)
    assert res.phase_greens_s["east_west"] == pytest.approx(10.4)

    # Verify Webster first-term uniform delay manually
    lam_ns = 15.6 / 34.0
    lam_ew = 10.4 / 34.0
    d_ns = 34.0 * (1.0 - lam_ns) ** 2 / (2.0 * (1.0 - 0.30))
    d_ew = 34.0 * (1.0 - lam_ew) ** 2 / (2.0 * (1.0 - 0.20))
    expected_avg_delay = (540.0 * d_ns + 360.0 * d_ew) / 900.0
    assert res.estimated_avg_delay_s == pytest.approx(expected_avg_delay)


def test_textbook_four_phase_webster_cycle():
    # L = 4 * 4 = 16 s; Y = 0.25 + 0.20 + 0.15 + 0.10 = 0.70
    # C_opt = (1.5 * 16 + 5) / (1 - 0.70) = 29 / 0.30 = 96.666666... s
    phases = [
        PhaseFlowInput("north", arrival_rate_vph=450.0),
        PhaseFlowInput("east", arrival_rate_vph=360.0),
        PhaseFlowInput("south", arrival_rate_vph=270.0),
        PhaseFlowInput("west", arrival_rate_vph=180.0),
    ]
    res = compute_webster_timing(phases)

    expected_cycle = 29.0 / 0.30
    expected_green = expected_cycle - 16.0
    assert res.saturated is False
    assert res.optimal_cycle_s == pytest.approx(expected_cycle)
    assert res.effective_green_total_s == pytest.approx(expected_green)
    assert sum(res.phase_greens_s.values()) == pytest.approx(expected_green)
    assert res.phase_greens_s["north"] == pytest.approx(expected_green * (0.25 / 0.70))
    assert res.phase_greens_s["east"] == pytest.approx(expected_green * (0.20 / 0.70))
    assert res.phase_greens_s["south"] == pytest.approx(expected_green * (0.15 / 0.70))
    assert res.phase_greens_s["west"] == pytest.approx(expected_green * (0.10 / 0.70))


def test_asymmetric_demand_proportional_green_split():
    # Different saturation flows as well as asymmetric arrivals:
    # y_major = 720 / 1800 = 0.40, y_minor = 360 / 1800 = 0.20 -> 2:1 split
    phases = [
        PhaseFlowInput("major", arrival_rate_vph=720.0, saturation_flow_vph=1800.0),
        PhaseFlowInput("minor", arrival_rate_vph=360.0, saturation_flow_vph=1800.0),
    ]
    res = compute_webster_timing(phases)

    assert res.saturated is False
    assert res.phase_greens_s["major"] > res.phase_greens_s["minor"]
    assert res.phase_greens_s["major"] / res.phase_greens_s["minor"] == pytest.approx(2.0)


def test_zero_demand_equal_split_at_min_cycle():
    phases = [
        PhaseFlowInput("north_south", arrival_rate_vph=0.0),
        PhaseFlowInput("east_west", arrival_rate_vph=0.0),
    ]
    res = compute_webster_timing(phases, min_cycle_s=30.0)

    assert res.saturated is False
    assert res.critical_flow_ratio_y == pytest.approx(0.0)
    assert res.optimal_cycle_s == pytest.approx(30.0)
    assert res.effective_green_total_s == pytest.approx(22.0)
    assert res.phase_greens_s["north_south"] == pytest.approx(11.0)
    assert res.phase_greens_s["east_west"] == pytest.approx(11.0)
    assert math.isfinite(res.estimated_avg_delay_s)
    assert res.estimated_avg_delay_s >= 0.0


@pytest.mark.parametrize(
    "arrivals,expected_y",
    [
        ((810.0, 810.0), 0.90),  # exactly at max_critical_y
        ((900.0, 900.0), 1.00),  # Y == 1.0 (would divide by zero if unguarded)
        ((1260.0, 1080.0), 1.30),  # Y > 1.0 (would yield negative cycle if unguarded)
    ],
)
def test_oversaturated_clamping_without_zero_division(arrivals, expected_y):
    phases = [
        PhaseFlowInput("p1", arrival_rate_vph=arrivals[0], max_green_s=90.0),
        PhaseFlowInput("p2", arrival_rate_vph=arrivals[1], max_green_s=90.0),
    ]
    res = compute_webster_timing(phases, max_cycle_s=150.0, max_critical_y=0.90)

    assert res.saturated is True
    assert res.critical_flow_ratio_y == pytest.approx(expected_y)
    assert res.optimal_cycle_s == pytest.approx(150.0)
    assert res.effective_green_total_s == pytest.approx(142.0)
    assert all(math.isfinite(g) and g > 0.0 for g in res.phase_greens_s.values())
    assert math.isfinite(res.estimated_avg_delay_s)
    assert res.estimated_avg_delay_s > 0.0


def test_per_phase_min_green_clamping_redistributes_budget():
    # Phase A has heavy demand, Phase B has tiny demand whose unconstrained share < min_green_s
    # L = 8, y_A = 0.54, y_B = 0.06 -> Y = 0.60 -> C = 17/0.4 = 42.5, G = 34.5
    # Unconstrained: A = 31.05, B = 3.45 (< min_green_s=8.0)
    # Bounded: B = 8.0, A = 26.5
    phases = [
        PhaseFlowInput("heavy", arrival_rate_vph=972.0, min_green_s=8.0, max_green_s=60.0),
        PhaseFlowInput("light", arrival_rate_vph=108.0, min_green_s=8.0, max_green_s=60.0),
    ]
    res = compute_webster_timing(phases)

    assert res.optimal_cycle_s == pytest.approx(42.5)
    assert res.effective_green_total_s == pytest.approx(34.5)
    assert res.phase_greens_s["light"] == pytest.approx(8.0)
    assert res.phase_greens_s["heavy"] == pytest.approx(26.5)


def test_per_phase_max_green_clamping_redistributes_surplus():
    # L = 12, Y = 0.50 + 0.15 + 0.10 = 0.75 -> C = (18 + 5) / 0.25 = 92.0, G = 80.0
    # Unconstrained: A = 53.33 (> max 35), B = 16.0, C = 10.67
    # Lock A = 35 -> remaining 45 split 15:10 -> B = 27.0, C = 18.0
    phases = [
        PhaseFlowInput("A", arrival_rate_vph=900.0, min_green_s=8.0, max_green_s=35.0),
        PhaseFlowInput("B", arrival_rate_vph=270.0, min_green_s=8.0, max_green_s=60.0),
        PhaseFlowInput("C", arrival_rate_vph=180.0, min_green_s=8.0, max_green_s=60.0),
    ]
    res = compute_webster_timing(phases)

    assert res.optimal_cycle_s == pytest.approx(92.0)
    assert res.effective_green_total_s == pytest.approx(80.0)
    assert res.phase_greens_s["A"] == pytest.approx(35.0)
    assert res.phase_greens_s["B"] == pytest.approx(27.0)
    assert res.phase_greens_s["C"] == pytest.approx(18.0)


def test_infeasible_max_green_caps_every_phase():
    # 2 phases with default max_green_s=60 -> max total green = 120 < 150 - 8 = 142
    phases = [
        PhaseFlowInput("p1", arrival_rate_vph=900.0, max_green_s=60.0),
        PhaseFlowInput("p2", arrival_rate_vph=900.0, max_green_s=60.0),
    ]
    res = compute_webster_timing(phases, max_cycle_s=150.0)

    assert res.saturated is True
    assert res.optimal_cycle_s == pytest.approx(150.0)
    assert res.phase_greens_s["p1"] == pytest.approx(60.0)
    assert res.phase_greens_s["p2"] == pytest.approx(60.0)
    assert res.effective_green_total_s == pytest.approx(120.0)


def test_invalid_phase_inputs_rejected():
    with pytest.raises(ValueError, match="phase_id"):
        PhaseFlowInput("", arrival_rate_vph=100.0)

    with pytest.raises(ValueError, match="arrival_rate_vph"):
        PhaseFlowInput("n", arrival_rate_vph=-1.0)

    with pytest.raises(ValueError, match="arrival_rate_vph"):
        PhaseFlowInput("n", arrival_rate_vph=float("nan"))

    with pytest.raises(ValueError, match="saturation_flow_vph"):
        PhaseFlowInput("n", arrival_rate_vph=100.0, saturation_flow_vph=0.0)

    with pytest.raises(ValueError, match="min_green_s"):
        PhaseFlowInput("n", arrival_rate_vph=100.0, min_green_s=-5.0)

    with pytest.raises(ValueError, match="max_green_s"):
        PhaseFlowInput("n", arrival_rate_vph=100.0, min_green_s=20.0, max_green_s=10.0)


def test_invalid_optimizer_arguments_rejected():
    valid = [PhaseFlowInput("p1", arrival_rate_vph=300.0)]

    with pytest.raises(ValueError, match="at least one"):
        compute_webster_timing([])

    with pytest.raises(ValueError, match="Duplicate phase_id"):
        compute_webster_timing(
            [
                PhaseFlowInput("dup", arrival_rate_vph=300.0),
                PhaseFlowInput("dup", arrival_rate_vph=200.0),
            ]
        )

    with pytest.raises(ValueError, match="lost_time_per_phase_s"):
        compute_webster_timing(valid, lost_time_per_phase_s=-1.0)

    with pytest.raises(ValueError, match="min_cycle_s"):
        compute_webster_timing(valid, min_cycle_s=0.0)

    with pytest.raises(ValueError, match="max_cycle_s"):
        compute_webster_timing(valid, min_cycle_s=60.0, max_cycle_s=30.0)

    with pytest.raises(ValueError, match="max_critical_y"):
        compute_webster_timing(valid, max_critical_y=1.0)

    with pytest.raises(ValueError, match="max_critical_y"):
        compute_webster_timing(valid, max_critical_y=0.0)

    with pytest.raises(ValueError, match="total_lost_time_s"):
        compute_webster_timing(valid, lost_time_per_phase_s=40.0, max_cycle_s=40.0)


def test_to_dict_and_json_serialization():
    phases = [
        PhaseFlowInput("north", arrival_rate_vph=540.0),
        PhaseFlowInput("east", arrival_rate_vph=360.0),
    ]
    res = compute_webster_timing(phases)
    payload = res.to_dict()

    assert set(payload.keys()) == {
        "optimal_cycle_s",
        "effective_green_total_s",
        "total_lost_time_s",
        "critical_flow_ratio_y",
        "saturated",
        "phase_greens_s",
        "estimated_avg_delay_s",
    }

    encoded = json.dumps(payload)
    decoded = json.loads(encoded)
    assert decoded["optimal_cycle_s"] == pytest.approx(res.optimal_cycle_s)
    assert decoded["saturated"] is False
    assert decoded["phase_greens_s"] == res.phase_greens_s

    # Mutating returned dict must not mutate WebsterResult
    payload["phase_greens_s"]["north"] = 999.0
    assert res.phase_greens_s["north"] != 999.0
