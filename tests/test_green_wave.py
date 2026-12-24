from __future__ import annotations

import json
import math

import pytest

from signal_control.green_wave import (
    CorridorIntersection,
    GreenWavePlan,
    ProgressionBandwidth,
    compute_green_wave_offsets,
    estimate_progression_bandwidth,
)


def _sample_corridor() -> list[CorridorIntersection]:
    return [
        CorridorIntersection("INT-A", 0.0, 30.0, 60.0),
        CorridorIntersection("INT-B", 300.0, 30.0, 60.0),
        CorridorIntersection("INT-C", 600.0, 30.0, 60.0),
    ]


# ---------------------------------------------------------------------------
# CorridorIntersection validation
# ---------------------------------------------------------------------------


def test_corridor_intersection_valid_and_to_dict():
    item = CorridorIntersection("MAIN-1", 250, 25, 60)
    assert item.intersection_id == "MAIN-1"
    assert item.distance_from_origin_m == 250.0
    assert item.green_seconds == 25.0
    assert item.cycle_seconds == 60.0
    assert item.to_dict() == {
        "intersection_id": "MAIN-1",
        "distance_from_origin_m": 250.0,
        "green_seconds": 25.0,
        "cycle_seconds": 60.0,
    }


@pytest.mark.parametrize(
    "kwargs,match",
    [
        ({"intersection_id": "", "distance_from_origin_m": 0, "green_seconds": 20, "cycle_seconds": 60}, "intersection_id"),
        ({"intersection_id": "   ", "distance_from_origin_m": 0, "green_seconds": 20, "cycle_seconds": 60}, "intersection_id"),
        ({"intersection_id": "A", "distance_from_origin_m": -1.0, "green_seconds": 20, "cycle_seconds": 60}, "distance_from_origin_m"),
        ({"intersection_id": "A", "distance_from_origin_m": math.nan, "green_seconds": 20, "cycle_seconds": 60}, "distance_from_origin_m"),
        ({"intersection_id": "A", "distance_from_origin_m": 0, "green_seconds": 20, "cycle_seconds": 0}, "cycle_seconds"),
        ({"intersection_id": "A", "distance_from_origin_m": 0, "green_seconds": 20, "cycle_seconds": -60}, "cycle_seconds"),
        ({"intersection_id": "A", "distance_from_origin_m": 0, "green_seconds": 0, "cycle_seconds": 60}, "green_seconds"),
        ({"intersection_id": "A", "distance_from_origin_m": 0, "green_seconds": -5, "cycle_seconds": 60}, "green_seconds"),
        ({"intersection_id": "A", "distance_from_origin_m": 0, "green_seconds": 61, "cycle_seconds": 60}, "green_seconds"),
        ({"intersection_id": "A", "distance_from_origin_m": True, "green_seconds": 20, "cycle_seconds": 60}, "distance_from_origin_m"),
        ({"intersection_id": "A", "distance_from_origin_m": 0, "green_seconds": math.inf, "cycle_seconds": 60}, "green_seconds"),
    ],
)
def test_corridor_intersection_rejects_invalid_inputs(kwargs, match):
    with pytest.raises(ValueError, match=match):
        CorridorIntersection(**kwargs)


# ---------------------------------------------------------------------------
# Offset computation & speed conversions
# ---------------------------------------------------------------------------


def test_compute_offsets_exact_travel_time_modulo_outbound():
    # 54 km/h == 15 m/s. Distances: 0m (0s), 300m (20s), 600m (40s), 900m (60s % 60 == 0s), 1050m (70s % 60 == 10s)
    corridor = [
        CorridorIntersection("I5", 1050.0, 25.0, 60.0),
        CorridorIntersection("I2", 300.0, 25.0, 60.0),
        CorridorIntersection("I1", 0.0, 25.0, 60.0),
        CorridorIntersection("I4", 900.0, 25.0, 60.0),
        CorridorIntersection("I3", 600.0, 25.0, 60.0),
    ]
    offsets = compute_green_wave_offsets(corridor, progression_speed_kmh=54.0, direction="outbound")
    assert list(offsets.keys()) == ["I1", "I2", "I3", "I4", "I5"]
    assert offsets["I1"] == pytest.approx(0.0)
    assert offsets["I2"] == pytest.approx(20.0)
    assert offsets["I3"] == pytest.approx(40.0)
    assert offsets["I4"] == pytest.approx(0.0)
    assert offsets["I5"] == pytest.approx(10.0)


def test_compute_offsets_relative_to_nonzero_master_and_inbound():
    # 36 km/h == 10 m/s.
    corridor = [
        CorridorIntersection("A", 100.0, 30.0, 60.0),
        CorridorIntersection("B", 350.0, 30.0, 60.0),
        CorridorIntersection("C", 800.0, 30.0, 60.0),
    ]
    out_offsets = compute_green_wave_offsets(corridor, 36.0, direction="outbound")
    assert out_offsets["A"] == pytest.approx(0.0)
    assert out_offsets["B"] == pytest.approx(25.0)
    assert out_offsets["C"] == pytest.approx(10.0)  # (700 / 10) % 60 = 10

    in_offsets = compute_green_wave_offsets(corridor, 36.0, direction="inbound")
    assert list(in_offsets.keys()) == ["C", "B", "A"]
    assert in_offsets["C"] == pytest.approx(0.0)
    assert in_offsets["B"] == pytest.approx(45.0)  # (450 / 10) % 60 = 45
    assert in_offsets["A"] == pytest.approx(10.0)  # (700 / 10) % 60 = 10


@pytest.mark.parametrize(
    "speed_kmh,expected_offset",
    [
        (36.0, 30.0),  # 10 m/s -> 300 / 10 = 30s
        (54.0, 20.0),  # 15 m/s -> 300 / 15 = 20s
        (72.0, 15.0),  # 20 m/s -> 300 / 20 = 15s
    ],
)
def test_progression_speed_kmh_to_mps_conversions(speed_kmh, expected_offset):
    corridor = [
        CorridorIntersection("A", 0.0, 30.0, 60.0),
        CorridorIntersection("B", 300.0, 30.0, 60.0),
    ]
    offsets = compute_green_wave_offsets(corridor, speed_kmh)
    assert offsets["A"] == pytest.approx(0.0)
    assert offsets["B"] == pytest.approx(expected_offset)


# ---------------------------------------------------------------------------
# Bandwidth estimation
# ---------------------------------------------------------------------------


def test_bandwidth_synchronized_vs_unsynchronized_offsets():
    corridor = _sample_corridor()  # 0m, 300m, 600m; green=30s, cycle=60s
    speed_kmh = 54.0  # 15 m/s -> travel times 0s, 20s, 40s

    sync_offsets = compute_green_wave_offsets(corridor, speed_kmh, direction="outbound")
    sync_bw = estimate_progression_bandwidth(corridor, sync_offsets, speed_kmh)
    assert isinstance(sync_bw, ProgressionBandwidth)
    assert sync_bw.outbound_bandwidth_s == pytest.approx(30.0)
    assert sync_bw.inbound_bandwidth_s == pytest.approx(0.0)
    assert sync_bw.efficiency == pytest.approx(0.25)
    assert 0.0 <= sync_bw.efficiency <= 1.0

    # Adversarial offsets shifted by half a cycle at the middle intersection destroy outbound band.
    unsync_offsets = {"INT-A": 0.0, "INT-B": 50.0, "INT-C": 40.0}
    unsync_bw = estimate_progression_bandwidth(corridor, unsync_offsets, speed_kmh)
    assert unsync_bw.outbound_bandwidth_s == pytest.approx(0.0)
    assert unsync_bw.efficiency < sync_bw.efficiency


def test_bandwidth_half_cycle_spacing_gives_full_two_way_green_wave():
    # 54 km/h = 15 m/s; 450m spacing = 30s = half of 60s cycle -> symmetric two-way wave.
    corridor = [
        CorridorIntersection("A", 0.0, 30.0, 60.0),
        CorridorIntersection("B", 450.0, 30.0, 60.0),
        CorridorIntersection("C", 900.0, 30.0, 60.0),
    ]
    offsets = compute_green_wave_offsets(corridor, 54.0, direction="outbound")
    assert offsets == {"A": 0.0, "B": 30.0, "C": 0.0}

    bw = estimate_progression_bandwidth(corridor, offsets, 54.0)
    assert bw.outbound_bandwidth_s == pytest.approx(30.0)
    assert bw.inbound_bandwidth_s == pytest.approx(30.0)
    assert bw.efficiency == pytest.approx(0.5)


def test_bandwidth_bottleneck_and_full_green_efficiency_bounds():
    # Bottleneck green of 18s limits synchronized bandwidth to 18s.
    corridor = [
        CorridorIntersection("A", 0.0, 35.0, 60.0),
        CorridorIntersection("B", 300.0, 18.0, 60.0),
        CorridorIntersection("C", 600.0, 40.0, 60.0),
    ]
    offsets = compute_green_wave_offsets(corridor, 54.0)
    bw = estimate_progression_bandwidth(corridor, offsets, 54.0)
    assert bw.outbound_bandwidth_s == pytest.approx(18.0)

    # All-green corridor reaches maximum efficiency of 1.0.
    all_green = [
        CorridorIntersection("A", 0.0, 60.0, 60.0),
        CorridorIntersection("B", 300.0, 60.0, 60.0),
    ]
    full_bw = estimate_progression_bandwidth(all_green, {"A": 0.0, "B": 20.0}, 54.0)
    assert full_bw.outbound_bandwidth_s == pytest.approx(60.0)
    assert full_bw.inbound_bandwidth_s == pytest.approx(60.0)
    assert full_bw.efficiency == pytest.approx(1.0)


# ---------------------------------------------------------------------------
# GreenWavePlan: phase_at() wrap-around & to_dict()
# ---------------------------------------------------------------------------


def test_green_wave_plan_phase_at_wrap_around_and_boundaries():
    # 36 km/h == 10 m/s; B at 500m -> offset = 50s, green = 20s, cycle = 60s
    # Green window for B wraps across cycle boundary: [50, 60) U [0, 10)
    corridor = [
        CorridorIntersection("A", 0.0, 20.0, 60.0),
        CorridorIntersection("B", 500.0, 20.0, 60.0),
    ]
    plan = GreenWavePlan.from_corridor(corridor, progression_speed_kmh=36.0, direction="outbound")
    assert plan.master_intersection_id == "A"
    assert plan.offsets["B"] == pytest.approx(50.0)

    # Non-wrapping intersection A: green in [0, 20), red in [20, 60)
    assert plan.phase_at("A", 0.0) == "GREEN"
    assert plan.phase_at("A", 19.9) == "GREEN"
    assert plan.phase_at("A", 20.0) == "RED"
    assert plan.phase_at("A", 59.9) == "RED"
    assert plan.is_green_at("A", 5.0) is True
    assert plan.is_green_at("A", 25.0) is False

    # Wrapping intersection B: green in [50, 60) U [0, 10), red in [10, 50)
    for t in (50.0, 55.0, 59.99, 0.0, 5.0, 9.99, 60.0, 65.0, 110.0, -10.0, -5.0):
        assert plan.phase_at("B", t) == "GREEN", f"expected GREEN at t={t}"
    for t in (10.0, 25.0, 49.99, 70.0, 109.99, -10.01, -50.0):
        assert plan.phase_at("B", t) == "RED", f"expected RED at t={t}"


def test_green_wave_plan_to_dict_is_json_serializable():
    plan = GreenWavePlan.from_corridor(_sample_corridor(), progression_speed_kmh=54.0)
    summary = plan.to_dict()
    encoded = json.dumps(summary)
    decoded = json.loads(encoded)

    assert decoded["direction"] == "outbound"
    assert decoded["progression_speed_kmh"] == pytest.approx(54.0)
    assert decoded["progression_speed_mps"] == pytest.approx(15.0)
    assert decoded["cycle_seconds"] == pytest.approx(60.0)
    assert decoded["master_intersection_id"] == "INT-A"
    assert decoded["offsets"] == {"INT-A": 0.0, "INT-B": 20.0, "INT-C": 40.0}
    assert decoded["bandwidth"]["outbound_bandwidth_s"] == pytest.approx(30.0)
    assert len(decoded["intersections"]) == 3
    assert decoded["intersections"][1]["offset_seconds"] == pytest.approx(20.0)


# ---------------------------------------------------------------------------
# Invalid input rejection
# ---------------------------------------------------------------------------


def test_invalid_inputs_rejected():
    corridor = _sample_corridor()

    with pytest.raises(ValueError, match="must not be empty"):
        compute_green_wave_offsets([], 50.0)

    with pytest.raises(ValueError, match="progression_speed_kmh"):
        compute_green_wave_offsets(corridor, 0.0)

    with pytest.raises(ValueError, match="progression_speed_kmh"):
        compute_green_wave_offsets(corridor, -40.0)

    with pytest.raises(ValueError, match="progression_speed_kmh"):
        compute_green_wave_offsets(corridor, math.nan)

    with pytest.raises(ValueError, match="direction"):
        compute_green_wave_offsets(corridor, 50.0, direction="sideways")

    mismatched_cycle = [
        CorridorIntersection("A", 0.0, 30.0, 60.0),
        CorridorIntersection("B", 300.0, 30.0, 90.0),
    ]
    with pytest.raises(ValueError, match="common cycle_seconds"):
        compute_green_wave_offsets(mismatched_cycle, 50.0)

    duplicate_ids = [
        CorridorIntersection("A", 0.0, 30.0, 60.0),
        CorridorIntersection("A", 300.0, 30.0, 60.0),
    ]
    with pytest.raises(ValueError, match="duplicate intersection_id"):
        compute_green_wave_offsets(duplicate_ids, 50.0)

    with pytest.raises(ValueError, match="missing offset"):
        estimate_progression_bandwidth(corridor, {"INT-A": 0.0}, 54.0)

    with pytest.raises(ValueError, match="finite number"):
        estimate_progression_bandwidth(
            corridor, {"INT-A": 0.0, "INT-B": math.inf, "INT-C": 40.0}, 54.0
        )

    plan = GreenWavePlan.from_corridor(corridor, 54.0)
    with pytest.raises(ValueError, match="unknown intersection_id"):
        plan.phase_at("NON-EXISTENT", 10.0)

    with pytest.raises(ValueError, match="cycle_time_s"):
        plan.phase_at("INT-A", math.nan)


def test_bandwidth_wrap_around_and_single_intersection():
    # Single intersection has full green bandwidth in both directions.
    solo = [CorridorIntersection("SOLO", 120.0, 24.0, 60.0)]
    solo_plan = GreenWavePlan.from_corridor(solo, 45.0)
    assert solo_plan.offsets == {"SOLO": 0.0}
    assert solo_plan.bandwidth.outbound_bandwidth_s == pytest.approx(24.0)
    assert solo_plan.bandwidth.inbound_bandwidth_s == pytest.approx(24.0)
    assert solo_plan.bandwidth.efficiency == pytest.approx(0.4)

    # Shifted synchronized offsets whose green band wraps across the 0/60 boundary.
    corridor = [
        CorridorIntersection("A", 0.0, 20.0, 60.0),
        CorridorIntersection("B", 300.0, 20.0, 60.0),
    ]
    # 54 km/h = 15 m/s -> 20s travel time. Offset A=50, B=10 -> band is [50, 60) U [0, 10) = 20s.
    bw = estimate_progression_bandwidth(corridor, {"A": 50.0, "B": 10.0}, 54.0)
    assert bw.outbound_bandwidth_s == pytest.approx(20.0)


def test_green_wave_plan_direct_validation():
    corridor = _sample_corridor()
    offsets = compute_green_wave_offsets(corridor, 54.0)
    bw = estimate_progression_bandwidth(corridor, offsets, 54.0)

    with pytest.raises(ValueError, match="master_intersection_id"):
        GreenWavePlan(
            intersections=tuple(corridor),
            progression_speed_kmh=54.0,
            direction="outbound",
            cycle_seconds=60.0,
            master_intersection_id="UNKNOWN",
            offsets=offsets,
            bandwidth=bw,
        )

    with pytest.raises(ValueError, match="cycle_seconds"):
        GreenWavePlan(
            intersections=tuple(corridor),
            progression_speed_kmh=54.0,
            direction="outbound",
            cycle_seconds=90.0,
            master_intersection_id="INT-A",
            offsets=offsets,
            bandwidth=bw,
        )

