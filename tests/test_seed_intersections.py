"""Deterministic unit and CLI tests for scripts/seed_intersections.py."""

from __future__ import annotations

import ast
import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import seed_intersections  # noqa: E402
from scripts.seed_intersections import (  # noqa: E402
    LANES,
    generate_intersection_fixtures,
    main,
    write_fixtures_json,
)

SCRIPT_PATH = ROOT / "scripts" / "seed_intersections.py"


def _polygon_area(points: list[list[float]]) -> float:
    """Compute unsigned polygon area via the shoelace formula."""
    n = len(points)
    area = 0.0
    for i in range(n):
        x1, y1 = points[i]
        x2, y2 = points[(i + 1) % n]
        area += x1 * y2 - x2 * y1
    return abs(area) / 2.0


def test_stdlib_only_imports():
    tree = ast.parse(SCRIPT_PATH.read_text(encoding="utf-8"))
    stdlib = sys.stdlib_module_names
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".")[0]
                assert top in stdlib, f"Non-stdlib import found: {alias.name}"
        elif isinstance(node, ast.ImportFrom) and node.module:
            top = node.module.split(".")[0]
            assert top in stdlib, f"Non-stdlib import found: {node.module}"


def test_exact_reproducibility_for_identical_seeds():
    first = generate_intersection_fixtures(count=4, seed=42, hours=24)
    second = generate_intersection_fixtures(count=4, seed=42, hours=24)
    assert first == second
    assert json.dumps(first, indent=2) == json.dumps(second, indent=2)


def test_divergence_for_different_seeds():
    a = generate_intersection_fixtures(count=4, seed=42, hours=24)
    b = generate_intersection_fixtures(count=4, seed=43, hours=24)

    assert a["seed"] == 42
    assert b["seed"] == 43
    assert a != b
    assert a["intersections"][0]["coordinates"] != b["intersections"][0]["coordinates"]
    assert a["intersections"][0]["lanes"] != b["intersections"][0]["lanes"]
    assert a["intersections"][0]["telemetry"] != b["intersections"][0]["telemetry"]


def test_default_schema_completeness():
    data = generate_intersection_fixtures()

    assert data["schema_version"] == "1.0.0"
    assert data["count"] == 4
    assert data["seed"] == 42
    assert data["hours"] == 24
    assert len(data["regions"]) == 2
    assert len(data["intersections"]) == 4

    ids = [item["id"] for item in data["intersections"]]
    assert len(ids) == len(set(ids))
    assert ids == [
        "downtown-main-1st",
        "downtown-main-2nd",
        "midtown-oak-5th",
        "airport-ring-east",
    ]

    corridor_vehicles = 0
    corridor_red_light = 0
    corridor_footpath = 0

    for item in data["intersections"]:
        coords = item["coordinates"]
        assert -90.0 <= coords["lat"] <= 90.0
        assert -180.0 <= coords["lon"] <= 180.0

        cam = item["camera"]
        assert cam["protocol"] == "synthetic"
        assert cam["source"].startswith("synthetic://")
        assert "@" not in cam["source"]
        assert "password" not in cam
        assert len(cam["resolution"]) == 2
        assert cam["resolution"][0] > 0 and cam["resolution"][1] > 0
        assert cam["fps"] > 0

        lanes = item["lanes"]
        assert tuple(lanes.keys()) == LANES
        for lane_name in LANES:
            lane = lanes[lane_name]
            region = lane["region"]
            assert len(region) >= 3
            for x, y in region:
                assert 0.0 <= x <= 1.0
                assert 0.0 <= y <= 1.0
            assert _polygon_area(region) > 0.0
            assert 0.0 < lane["stopline_y"] < 1.0

        sig = item["signal"]
        assert 1 <= sig["min_green"] <= sig["max_green"]
        assert sig["yellow"] >= 1
        assert sig["all_red"] >= 0

        telemetry = item["telemetry"]
        assert len(telemetry) == 24
        timestamps = [entry["timestamp"] for entry in telemetry]
        assert timestamps == sorted(timestamps)
        assert len(set(timestamps)) == 24

        sum_vehicles = 0
        sum_red_light = 0
        sum_footpath = 0
        for idx, entry in enumerate(telemetry):
            assert entry["hour_index"] == idx
            assert tuple(entry["lanes"].keys()) == LANES
            hour_total = sum(entry["lanes"][ln]["vehicle_count"] for ln in LANES)
            assert entry["total_vehicles"] == hour_total
            for ln in LANES:
                metrics = entry["lanes"][ln]
                assert metrics["vehicle_count"] >= 0
                assert metrics["avg_speed_kmh"] > 0
                assert metrics["queue_length"] >= 0
                assert 0.0 <= metrics["occupancy_pct"] <= 100.0
                assert metrics["density_level"] in {"very_low", "low", "medium", "high", "very_high"}
            viol = entry["violations"]
            assert viol["red_light"] >= 0
            assert viol["footpath"] >= 0
            assert viol["total"] == viol["red_light"] + viol["footpath"]
            sum_vehicles += hour_total
            sum_red_light += viol["red_light"]
            sum_footpath += viol["footpath"]

        assert item["summary"]["hours"] == 24
        assert item["summary"]["total_vehicles"] == sum_vehicles
        assert item["summary"]["peak_hour"] in timestamps
        assert item["summary"]["violations"]["red_light"] == sum_red_light
        assert item["summary"]["violations"]["footpath"] == sum_footpath
        assert item["summary"]["violations"]["total"] == sum_red_light + sum_footpath

        corridor_vehicles += sum_vehicles
        corridor_red_light += sum_red_light
        corridor_footpath += sum_footpath

    assert data["summary"]["total_intersections"] == 4
    assert data["summary"]["total_lanes"] == 16
    assert data["summary"]["total_telemetry_points"] == 96
    assert data["summary"]["total_vehicles"] == corridor_vehicles
    assert data["summary"]["total_violations"] == corridor_red_light + corridor_footpath
    assert data["summary"]["violations_by_type"] == {
        "red_light": corridor_red_light,
        "footpath": corridor_footpath,
    }


def test_scaled_count_and_zero_hours():
    data = generate_intersection_fixtures(count=12, seed=7, hours=0)

    assert data["count"] == 12
    assert data["hours"] == 0
    assert len(data["intersections"]) == 12
    ids = [item["id"] for item in data["intersections"]]
    assert len(set(ids)) == 12
    assert data["summary"]["total_telemetry_points"] == 0
    assert data["summary"]["total_vehicles"] == 0
    assert data["summary"]["total_violations"] == 0

    for item in data["intersections"]:
        assert -90.0 <= item["coordinates"]["lat"] <= 90.0
        assert -180.0 <= item["coordinates"]["lon"] <= 180.0
        assert item["telemetry"] == []
        assert item["summary"]["peak_hour"] is None
        assert item["summary"]["peak_hour_vehicles"] == 0


def test_write_fixtures_json_atomic_write_and_cleanup(tmp_path):
    target = tmp_path / "nested" / "corridor.json"
    data_v1 = generate_intersection_fixtures(count=2, seed=10, hours=3)
    written = write_fixtures_json(target, data_v1)

    assert written == target
    assert target.exists()
    assert json.loads(target.read_text(encoding="utf-8")) == data_v1
    assert list(target.parent.glob("*.tmp")) == []

    # Overwrite atomically with new data
    data_v2 = generate_intersection_fixtures(count=3, seed=11, hours=2)
    write_fixtures_json(target, data_v2)
    assert json.loads(target.read_text(encoding="utf-8")) == data_v2
    assert list(target.parent.glob("*.tmp")) == []

    # Serialization failure must not corrupt existing file or leave temp files
    with pytest.raises(TypeError):
        write_fixtures_json(target, {"bad": object()})
    assert json.loads(target.read_text(encoding="utf-8")) == data_v2
    assert list(target.parent.glob("*.tmp")) == []


def test_write_fixtures_json_rejects_directory(tmp_path):
    with pytest.raises(IsADirectoryError):
        write_fixtures_json(tmp_path, {"ok": True})


@pytest.mark.parametrize(
    ("kwargs",),
    [
        ({"count": 0},),
        ({"count": -3},),
        ({"count": True},),
        ({"count": "4"},),
        ({"count": seed_intersections.MAX_COUNT + 1},),
        ({"seed": False},),
        ({"seed": "42"},),
        ({"hours": -1},),
        ({"hours": True},),
        ({"hours": seed_intersections.MAX_HOURS + 1},),
    ],
)
def test_generate_rejects_invalid_arguments(kwargs):
    with pytest.raises(ValueError):
        generate_intersection_fixtures(**kwargs)


def test_cli_stdout_and_output_reproducibility(tmp_path, capsys):
    out_file = tmp_path / "out" / "fixtures.json"
    rc = main(["--count", "4", "--seed", "123", "--hours", "6", "--output", str(out_file), "--stdout"])
    assert rc == 0

    captured = capsys.readouterr()
    from_stdout = json.loads(captured.out)
    from_file = json.loads(out_file.read_text(encoding="utf-8"))
    expected = generate_intersection_fixtures(count=4, seed=123, hours=6)

    assert from_stdout == expected
    assert from_file == expected


def test_cli_subprocess_reproducible():
    cmd = [sys.executable, str(SCRIPT_PATH), "--count", "4", "--seed", "42", "--hours", "4", "--stdout"]
    first = subprocess.run(cmd, check=True, capture_output=True, text=True)
    second = subprocess.run(cmd, check=True, capture_output=True, text=True)

    assert first.stdout == second.stdout
    parsed = json.loads(first.stdout)
    assert parsed["count"] == 4
    assert parsed["seed"] == 42
    assert parsed["hours"] == 4


@pytest.mark.parametrize(
    "bad_args",
    [
        ["--count", "0"],
        ["--count", "-2"],
        ["--hours", "-1"],
        ["--seed", "not-an-int"],
        ["--unknown-flag"],
    ],
)
def test_cli_rejects_invalid_arguments(bad_args):
    proc = subprocess.run(
        [sys.executable, str(SCRIPT_PATH), *bad_args],
        capture_output=True,
        text=True,
    )
    assert proc.returncode != 0
    assert proc.stderr.strip() != ""
