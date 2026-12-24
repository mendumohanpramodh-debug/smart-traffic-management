from __future__ import annotations

import json
from dataclasses import dataclass

import pytest

from detection.class_stats import (
    DEFAULT_PCU_WEIGHTS,
    DEFAULT_UNKNOWN_PCU_WEIGHT,
    ClassBreakdownAggregator,
)


def _det(name: str, lane: str | None = None) -> dict:
    payload = {"bbox": [0, 0, 20, 20], "class_id": 2, "name": name, "confidence": 0.9}
    if lane is not None:
        payload["lane"] = lane
    return payload


def test_default_pcu_weights():
    assert DEFAULT_PCU_WEIGHTS == {
        "bicycle": 0.5,
        "motorcycle": 0.5,
        "car": 1.0,
        "bus": 2.5,
        "truck": 3.0,
    }
    agg = ClassBreakdownAggregator()
    assert agg.pcu_weights == DEFAULT_PCU_WEIGHTS
    assert agg.unknown_weight == DEFAULT_UNKNOWN_PCU_WEIGHT


def test_empty_detections_and_empty_rolling_summary():
    agg = ClassBreakdownAggregator(window_size=5)

    frame_summary = agg.summarize_frame([])
    assert frame_summary == {
        "total_vehicles": 0,
        "class_counts": {},
        "total_pcu": 0.0,
        "heavy_vehicle_count": 0,
        "heavy_vehicle_share_pct": 0.0,
        "per_lane": {},
        "lane_pcu": {},
    }
    assert agg.summarize_frame(None) == frame_summary

    rolling = agg.rolling_summary()
    assert rolling == {
        "window_size": 5,
        "frames_recorded": 0,
        "total_vehicles": 0,
        "avg_vehicles_per_frame": 0.0,
        "class_counts": {},
        "avg_class_counts": {},
        "total_pcu": 0.0,
        "avg_pcu": 0.0,
        "peak_pcu": 0.0,
        "heavy_vehicle_count": 0,
        "heavy_vehicle_share_pct": 0.0,
        "per_lane": {},
        "lane_avg_pcu": {},
    }

    # Strictly JSON-serializable with allow_nan=False
    assert json.loads(json.dumps(frame_summary, allow_nan=False)) == frame_summary
    assert json.loads(json.dumps(rolling, allow_nan=False)) == rolling


def test_mixed_vehicle_classes_default_pcu_and_heavy_share():
    agg = ClassBreakdownAggregator()
    detections = [
        _det("bicycle"),
        _det("motorcycle"),
        _det("car"),
        _det("car"),
        _det("bus"),
        _det("truck"),
    ]

    summary = agg.summarize_frame(detections)
    assert summary["total_vehicles"] == 6
    assert summary["class_counts"] == {
        "bicycle": 1,
        "bus": 1,
        "car": 2,
        "motorcycle": 1,
        "truck": 1,
    }
    # 0.5 + 0.5 + 1.0 + 1.0 + 2.5 + 3.0 = 8.5
    assert summary["total_pcu"] == pytest.approx(8.5)
    assert summary["heavy_vehicle_count"] == 2
    assert summary["heavy_vehicle_share_pct"] == pytest.approx(33.33)
    assert summary["per_lane"] == {}
    assert summary["lane_pcu"] == {}


def test_custom_pcu_weights_and_from_config():
    agg = ClassBreakdownAggregator(pcu_weights={"truck": 3.5, "van": 1.5, "CAR": 1.2})
    assert agg.weight_for("truck") == pytest.approx(3.5)
    assert agg.weight_for("van") == pytest.approx(1.5)
    assert agg.weight_for("car") == pytest.approx(1.2)
    # Non-overridden defaults remain intact
    assert agg.weight_for("bus") == pytest.approx(2.5)
    assert agg.weight_for("bicycle") == pytest.approx(0.5)

    summary = agg.summarize_frame([_det("truck"), _det("van"), _det("car")])
    # 3.5 + 1.5 + 1.2 = 6.2
    assert summary["total_pcu"] == pytest.approx(6.2)

    cfg_agg = ClassBreakdownAggregator.from_config(
        {
            "class_stats": {
                "pcu_weights": {"bus": 2.8, "truck": 3.2},
                "window_size": 10,
                "unknown_weight": 0.75,
            }
        }
    )
    assert cfg_agg.window_size == 10
    assert cfg_agg.weight_for("bus") == pytest.approx(2.8)
    assert cfg_agg.weight_for("truck") == pytest.approx(3.2)
    assert cfg_agg.weight_for("tractor") == pytest.approx(0.75)


def test_invalid_configuration_raises_value_error():
    with pytest.raises(ValueError):
        ClassBreakdownAggregator(window_size=0)
    with pytest.raises(ValueError):
        ClassBreakdownAggregator(window_size=True)
    with pytest.raises(ValueError):
        ClassBreakdownAggregator(pcu_weights={"car": -1.0})
    with pytest.raises(ValueError):
        ClassBreakdownAggregator(pcu_weights={"car": float("nan")})
    with pytest.raises(ValueError):
        ClassBreakdownAggregator(pcu_weights={"car": float("inf")})
    with pytest.raises(ValueError):
        ClassBreakdownAggregator(pcu_weights={"car": True})
    with pytest.raises(ValueError):
        ClassBreakdownAggregator(unknown_weight=-0.5)


def test_per_lane_breakdown_positional_sequence():
    agg = ClassBreakdownAggregator()
    detections = [
        _det("car"),
        _det("truck"),
        _det("bicycle"),
        _det("bus"),
        _det("motorcycle"),
    ]
    lanes = ["north", "north", "south", "south", None]

    summary = agg.summarize_frame(detections, lane_assignments=lanes)
    assert summary["total_vehicles"] == 5
    # Overall PCU: 1.0 + 3.0 + 0.5 + 2.5 + 0.5 = 7.5
    assert summary["total_pcu"] == pytest.approx(7.5)
    assert summary["heavy_vehicle_count"] == 2
    assert summary["heavy_vehicle_share_pct"] == pytest.approx(40.0)

    assert summary["per_lane"] == {
        "north": {
            "total_vehicles": 2,
            "class_counts": {"car": 1, "truck": 1},
            "pcu": 4.0,
            "heavy_vehicle_count": 1,
            "heavy_vehicle_share_pct": 50.0,
        },
        "south": {
            "total_vehicles": 2,
            "class_counts": {"bicycle": 1, "bus": 1},
            "pcu": 3.0,
            "heavy_vehicle_count": 1,
            "heavy_vehicle_share_pct": 50.0,
        },
    }
    assert summary["lane_pcu"] == {"north": 4.0, "south": 3.0}


def test_per_lane_breakdown_mapping_and_callable_and_inline_variants():
    agg = ClassBreakdownAggregator()
    detections = [_det("car"), _det("bus"), _det("truck")]

    # Index -> lane mapping
    by_index = agg.summarize_frame(detections, lane_assignments={0: "east", 1: "east", 2: "west"})
    assert by_index["lane_pcu"] == {"east": 3.5, "west": 3.0}
    assert by_index["per_lane"]["west"]["heavy_vehicle_share_pct"] == pytest.approx(100.0)

    # Lane -> indices mapping (including an empty lane)
    by_lane_idx = agg.summarize_frame(detections, lane_assignments={"east": [0, 1], "west": [2], "north": []})
    assert by_lane_idx["lane_pcu"] == {"east": 3.5, "north": 0.0, "west": 3.0}
    assert by_lane_idx["per_lane"]["north"]["total_vehicles"] == 0

    # Lane -> detections mapping (like TrafficDensityDetector's lane_vehicles)
    by_lane_dets = agg.summarize_frame(
        detections,
        lane_assignments={
            "east": [{"class_name": "car"}, {"class_name": "bus"}],
            "west": [{"class_name": "truck"}],
            "north": [],
        },
    )
    assert by_lane_dets["lane_pcu"] == {"east": 3.5, "north": 0.0, "west": 3.0}

    # Inline lane field when lane_assignments is omitted
    inline = agg.summarize_frame([_det("car", lane="south"), _det("truck", lane="south")])
    assert inline["lane_pcu"] == {"south": 4.0}

    # Callable assignment
    via_callable = agg.summarize_frame(detections, lane_assignments=lambda d: "heavy_lane" if d["name"] in ("bus", "truck") else "light_lane")
    assert via_callable["lane_pcu"] == {"heavy_lane": 5.5, "light_lane": 1.0}

    # Mismatched positional sequence raises ValueError
    with pytest.raises(ValueError):
        agg.summarize_frame(detections, lane_assignments=["north"])


def test_heavy_vehicle_share_math_edge_cases():
    agg = ClassBreakdownAggregator()

    # No heavy vehicles -> 0%
    light_only = agg.summarize_frame([_det("car"), _det("bicycle"), _det("motorcycle")])
    assert light_only["heavy_vehicle_count"] == 0
    assert light_only["heavy_vehicle_share_pct"] == 0.0

    # All heavy vehicles -> 100%
    heavy_only = agg.summarize_frame([_det("bus"), _det("truck")])
    assert heavy_only["heavy_vehicle_count"] == 2
    assert heavy_only["heavy_vehicle_share_pct"] == 100.0

    # 1 of 3 -> 33.33%
    one_third = agg.summarize_frame([_det("car"), _det("car"), _det("bus")])
    assert one_third["heavy_vehicle_count"] == 1
    assert one_third["heavy_vehicle_share_pct"] == pytest.approx(33.33)


def test_unknown_class_fallback_and_input_formats():
    @dataclass
    class FakeDet:
        name: str

    agg = ClassBreakdownAggregator(unknown_weight=1.25)
    detections = [
        _det("auto_rickshaw"),
        {"class_name": "  CAR  "},
        {"class": "e_scooter"},
        {"bbox": [0, 0, 10, 10]},  # missing class name -> "unknown"
        FakeDet(name="Truck"),
        "bicycle",
    ]

    summary = agg.summarize_frame(detections)
    assert summary["total_vehicles"] == 6
    assert summary["class_counts"] == {
        "auto_rickshaw": 1,
        "bicycle": 1,
        "car": 1,
        "e_scooter": 1,
        "truck": 1,
        "unknown": 1,
    }
    # 1.25 (auto_rickshaw) + 1.0 (car) + 1.25 (e_scooter) + 1.25 (unknown) + 3.0 (truck) + 0.5 (bicycle) = 8.25
    assert summary["total_pcu"] == pytest.approx(8.25)
    assert summary["heavy_vehicle_count"] == 1

    # Default unknown fallback is 1.0
    default_agg = ClassBreakdownAggregator()
    assert default_agg.summarize_frame([_det("hovercraft")])["total_pcu"] == pytest.approx(1.0)


def test_rolling_window_eviction_and_reset():
    agg = ClassBreakdownAggregator(window_size=3)

    # Frame 1: 1 truck (3.0 PCU) in north -> will be evicted after frame 4
    agg.record_frame([_det("truck")], lane_assignments=["north"])
    # Frame 2: 2 cars (2.0 PCU) in north
    agg.record_frame([_det("car"), _det("car")], lane_assignments=["north", "north"])
    # Frame 3: 1 bus (2.5 PCU) in south
    agg.record_frame([_det("bus")], lane_assignments=["south"])

    before_eviction = agg.rolling_summary()
    assert before_eviction["frames_recorded"] == 3
    assert before_eviction["total_vehicles"] == 4
    assert before_eviction["total_pcu"] == pytest.approx(7.5)
    assert before_eviction["avg_pcu"] == pytest.approx(2.5)
    assert before_eviction["peak_pcu"] == pytest.approx(3.0)
    assert before_eviction["heavy_vehicle_count"] == 2
    assert before_eviction["heavy_vehicle_share_pct"] == pytest.approx(50.0)
    assert before_eviction["class_counts"] == {"bus": 1, "car": 2, "truck": 1}

    # Frame 4: 2 bicycles (1.0 PCU) in south -> evicts Frame 1 (the truck)
    agg.record_frame([_det("bicycle"), _det("bicycle")], lane_assignments=["south", "south"])

    after_eviction = agg.rolling_summary()
    assert after_eviction["window_size"] == 3
    assert after_eviction["frames_recorded"] == 3
    assert after_eviction["total_vehicles"] == 5
    assert after_eviction["class_counts"] == {"bicycle": 2, "bus": 1, "car": 2}
    assert "truck" not in after_eviction["class_counts"]
    # Remaining PCUs: 2.0 (frame 2) + 2.5 (frame 3) + 1.0 (frame 4) = 5.5
    assert after_eviction["total_pcu"] == pytest.approx(5.5)
    assert after_eviction["avg_pcu"] == pytest.approx(round(5.5 / 3, 4))
    assert after_eviction["peak_pcu"] == pytest.approx(2.5)
    assert after_eviction["heavy_vehicle_count"] == 1
    assert after_eviction["heavy_vehicle_share_pct"] == pytest.approx(20.0)

    assert after_eviction["per_lane"]["north"] == {
        "total_vehicles": 2,
        "avg_vehicles_per_frame": round(2 / 3, 4),
        "class_counts": {"car": 2},
        "total_pcu": 2.0,
        "avg_pcu": round(2.0 / 3, 4),
        "peak_pcu": 2.0,
        "heavy_vehicle_count": 0,
        "heavy_vehicle_share_pct": 0.0,
    }
    assert after_eviction["per_lane"]["south"] == {
        "total_vehicles": 3,
        "avg_vehicles_per_frame": 1.0,
        "class_counts": {"bicycle": 2, "bus": 1},
        "total_pcu": 3.5,
        "avg_pcu": round(3.5 / 3, 4),
        "peak_pcu": 2.5,
        "heavy_vehicle_count": 1,
        "heavy_vehicle_share_pct": 33.33,
    }
    assert after_eviction["lane_avg_pcu"] == {
        "north": round(2.0 / 3, 4),
        "south": round(3.5 / 3, 4),
    }

    # Strict JSON round-trip check
    serialized = json.dumps(after_eviction, allow_nan=False)
    assert json.loads(serialized) == after_eviction

    # Reset clears rolling state
    agg.reset()
    assert agg.rolling_summary()["frames_recorded"] == 0
    assert agg.rolling_summary()["total_vehicles"] == 0
