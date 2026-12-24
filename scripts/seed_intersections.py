"""Deterministic multi-intersection demo fixture & telemetry seeder CLI.

Generates a realistic, reproducible multi-intersection urban corridor dataset
using only the Python standard library (no PyYAML, OpenCV, or YOLO weights).
Designed for local demos, CI fixtures, and multi-camera load tests.

Examples:
    python scripts/seed_intersections.py --stdout
    python scripts/seed_intersections.py --count 8 --seed 99 --hours 48 --output fixtures.json
    python scripts/seed_intersections.py --hours 0 --output topology_only.json
"""

from __future__ import annotations

import argparse
import json
import math
import os
import random
import sys
import tempfile
from collections.abc import Sequence
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

SCHEMA_VERSION = "1.0.0"
GENERATOR_NAME = "scripts/seed_intersections.py"

DEFAULT_COUNT = 4
DEFAULT_SEED = 42
DEFAULT_HOURS = 24
MAX_COUNT = 10_000
MAX_HOURS = 8_760

# Fixed UTC anchor guarantees byte-for-byte reproducibility across runs.
DEFAULT_ANCHOR_UTC = datetime(2026, 1, 15, 0, 0, 0, tzinfo=timezone.utc)

LANES: tuple[str, ...] = ("north", "east", "south", "west")

_LANE_LABELS: dict[str, str] = {
    "north": "North approach",
    "east": "East approach",
    "south": "South approach",
    "west": "West approach",
}

# Base normalized [x, y] ROI polygons (0.0..1.0) aligned with config/system_config.json.
_BASE_LANE_POLYGONS: dict[str, tuple[tuple[float, float], ...]] = {
    "north": ((0.24, 0.38), (0.52, 0.38), (0.52, 0.68), (0.24, 0.68)),
    "east": ((0.72, 0.40), (0.98, 0.40), (0.98, 0.84), (0.72, 0.84)),
    "south": ((0.38, 0.68), (0.72, 0.68), (0.72, 0.98), (0.38, 0.98)),
    "west": ((0.02, 0.40), (0.24, 0.40), (0.24, 0.76), (0.02, 0.76)),
}

_BASE_STOPLINE_Y: dict[str, float] = {
    "north": 0.62,
    "east": 0.60,
    "south": 0.72,
    "west": 0.58,
}

# Default 4-intersection urban corridor blueprints spanning 2 regions.
_CORRIDOR_BLUEPRINTS: tuple[dict[str, Any], ...] = (
    {
        "id": "downtown-main-1st",
        "name": "Downtown Main St & 1st Ave",
        "region": "downtown-core",
        "corridor": "main-corridor",
        "lat": 37.7749,
        "lon": -122.4194,
        "demand_scale": 1.15,
    },
    {
        "id": "downtown-main-2nd",
        "name": "Downtown Main St & 2nd Ave",
        "region": "downtown-core",
        "corridor": "main-corridor",
        "lat": 37.7764,
        "lon": -122.4168,
        "demand_scale": 1.05,
    },
    {
        "id": "midtown-oak-5th",
        "name": "Midtown Oak Blvd & 5th St",
        "region": "metro-ring",
        "corridor": "oak-airport-corridor",
        "lat": 37.7842,
        "lon": -122.4085,
        "demand_scale": 0.95,
    },
    {
        "id": "airport-ring-east",
        "name": "Airport Ring Rd & East Terminal",
        "region": "metro-ring",
        "corridor": "oak-airport-corridor",
        "lat": 37.6213,
        "lon": -122.3790,
        "demand_scale": 1.25,
    },
)

_EXTRA_REGIONS: tuple[tuple[str, str, float, float], ...] = (
    ("downtown-core", "main-corridor", 37.7780, -122.4140),
    ("metro-ring", "oak-airport-corridor", 37.7050, -122.3950),
    ("harbor-district", "bayfront-arterial", 37.7955, -122.3937),
    ("north-tech-corridor", "innovation-way", 37.8044, -122.2712),
)

_RESOLUTIONS: tuple[tuple[int, int], ...] = (
    (1280, 720),
    (1920, 1080),
)


def _validate_int(name: str, value: Any, *, min_value: int | None = None, max_value: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an integer, got {type(value).__name__}")
    if min_value is not None and value < min_value:
        raise ValueError(f"{name} must be >= {min_value}, got {value}")
    if max_value is not None and value > max_value:
        raise ValueError(f"{name} must be <= {max_value}, got {value}")
    return value


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def _iso_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _density_level(vehicle_count: int) -> str:
    if vehicle_count < 15:
        return "very_low"
    if vehicle_count < 35:
        return "low"
    if vehicle_count < 65:
        return "medium"
    if vehicle_count < 95:
        return "high"
    return "very_high"


def _diurnal_multiplier(hour_of_day: int) -> float:
    """Realistic bimodal urban traffic curve (AM peak ~8:00, PM peak ~17:00)."""
    am_peak = math.exp(-((hour_of_day - 8.0) ** 2) / 6.5)
    pm_peak = 1.15 * math.exp(-((hour_of_day - 17.0) ** 2) / 8.0)
    midday = 0.45 * math.exp(-((hour_of_day - 12.5) ** 2) / 14.0)
    return 0.18 + 0.72 * am_peak + 0.78 * pm_peak + midday


def _blueprint_for_index(index: int) -> dict[str, Any]:
    if index < len(_CORRIDOR_BLUEPRINTS):
        return dict(_CORRIDOR_BLUEPRINTS[index])

    extra_idx = index - len(_CORRIDOR_BLUEPRINTS)
    region, corridor, base_lat, base_lon = _EXTRA_REGIONS[extra_idx % len(_EXTRA_REGIONS)]
    seq = index + 1
    step = (extra_idx // len(_EXTRA_REGIONS)) + 1
    lat = _clamp(base_lat + 0.0045 * step, -89.9, 89.9)
    lon = _clamp(base_lon + 0.0052 * step, -179.9, 179.9)
    return {
        "id": f"{region}-node-{seq:03d}",
        "name": f"{region.replace('-', ' ').title()} Corridor Node {seq}",
        "region": region,
        "corridor": corridor,
        "lat": lat,
        "lon": lon,
        "demand_scale": 0.85 + 0.1 * (extra_idx % 5),
    }


def _build_lanes(rng: random.Random) -> dict[str, dict[str, Any]]:
    lanes: dict[str, dict[str, Any]] = {}
    for lane in LANES:
        dx = rng.uniform(-0.015, 0.015)
        dy = rng.uniform(-0.015, 0.015)
        polygon = [
            [round(_clamp(x + dx, 0.0, 1.0), 4), round(_clamp(y + dy, 0.0, 1.0), 4)]
            for x, y in _BASE_LANE_POLYGONS[lane]
        ]
        stopline_y = round(_clamp(_BASE_STOPLINE_Y[lane] + rng.uniform(-0.03, 0.03), 0.1, 0.95), 4)
        lanes[lane] = {
            "name": _LANE_LABELS[lane],
            "region": polygon,
            "stopline_y": stopline_y,
        }
    return lanes


def _build_camera(intersection_id: str, rng: random.Random) -> dict[str, Any]:
    width, height = rng.choice(_RESOLUTIONS)
    return {
        "camera_id": f"cam-{intersection_id}",
        "source": f"synthetic://corridor/{intersection_id}/stream0",
        "protocol": "synthetic",
        "resolution": [width, height],
        "fps": rng.choice((25, 30)),
        "detection_interval": rng.choice((1, 2)),
        "loop_video": True,
        "redacted": True,
    }


def _build_signal(rng: random.Random) -> dict[str, Any]:
    min_green = rng.randint(8, 12)
    max_green = rng.randint(40, 60)
    return {
        "min_green": min_green,
        "max_green": max_green,
        "yellow": rng.choice((3, 4)),
        "all_red": rng.choice((1, 2)),
        "adaptive": True,
        "offset_seconds": rng.randint(0, 45),
    }


def _build_telemetry(
    rng: random.Random,
    *,
    hours: int,
    demand_scale: float,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    lane_weights = {lane: rng.uniform(0.8, 1.25) for lane in LANES}
    series: list[dict[str, Any]] = []

    total_vehicles = 0
    total_red_light = 0
    total_footpath = 0
    peak_hour: str | None = None
    peak_hour_vehicles = 0

    for hour_index in range(hours):
        ts_dt = DEFAULT_ANCHOR_UTC + timedelta(hours=hour_index)
        ts = _iso_utc(ts_dt)
        diurnal = _diurnal_multiplier(ts_dt.hour)

        lane_metrics: dict[str, dict[str, Any]] = {}
        hour_vehicles = 0

        for lane in LANES:
            expected = 42.0 * demand_scale * lane_weights[lane] * diurnal
            jitter = rng.uniform(0.82, 1.18)
            vehicle_count = max(0, int(round(expected * jitter)))
            occupancy_pct = round(_clamp((vehicle_count / 120.0) * 100.0, 0.0, 100.0), 2)
            avg_speed_kmh = round(_clamp(56.0 - 0.34 * occupancy_pct + rng.uniform(-2.5, 2.5), 8.0, 65.0), 2)
            queue_length = max(0, int(round((occupancy_pct / 100.0) * 18.0 + rng.uniform(-1.0, 2.0))))

            lane_metrics[lane] = {
                "vehicle_count": vehicle_count,
                "avg_speed_kmh": avg_speed_kmh,
                "queue_length": queue_length,
                "occupancy_pct": occupancy_pct,
                "density_level": _density_level(vehicle_count),
            }
            hour_vehicles += vehicle_count

        red_light = int(round(hour_vehicles * rng.uniform(0.004, 0.018)))
        footpath = int(round(hour_vehicles * rng.uniform(0.001, 0.009)))
        violations_total = red_light + footpath

        series.append(
            {
                "hour_index": hour_index,
                "timestamp": ts,
                "lanes": lane_metrics,
                "total_vehicles": hour_vehicles,
                "violations": {
                    "red_light": red_light,
                    "footpath": footpath,
                    "total": violations_total,
                },
            }
        )

        total_vehicles += hour_vehicles
        total_red_light += red_light
        total_footpath += footpath
        if peak_hour is None or hour_vehicles > peak_hour_vehicles:
            peak_hour = ts
            peak_hour_vehicles = hour_vehicles

    summary = {
        "hours": hours,
        "total_vehicles": total_vehicles,
        "peak_hour": peak_hour,
        "peak_hour_vehicles": peak_hour_vehicles,
        "violations": {
            "red_light": total_red_light,
            "footpath": total_footpath,
            "total": total_red_light + total_footpath,
        },
    }
    return series, summary


def generate_intersection_fixtures(
    *,
    count: int = DEFAULT_COUNT,
    seed: int = DEFAULT_SEED,
    hours: int = DEFAULT_HOURS,
) -> dict[str, Any]:
    """Generate a deterministic multi-intersection corridor fixture dataset.

    Args:
        count: Number of intersections to generate (1..10000).
        seed: Integer seed for ``random.Random``.
        hours: Number of hourly telemetry records per intersection (0..8760).

    Returns:
        A JSON-serializable dictionary containing corridor metadata, intersection
        definitions (coordinates, 4 lanes with normalized ROI polygons, synthetic
        camera configs, signal timing), hourly telemetry, and rollup summaries.
    """
    count = _validate_int("count", count, min_value=1, max_value=MAX_COUNT)
    seed = _validate_int("seed", seed)
    hours = _validate_int("hours", hours, min_value=0, max_value=MAX_HOURS)

    rng = random.Random(seed)

    intersections: list[dict[str, Any]] = []
    regions_set: set[str] = set()
    corridor_vehicles = 0
    corridor_red_light = 0
    corridor_footpath = 0

    for idx in range(count):
        bp = _blueprint_for_index(idx)
        lat = round(_clamp(bp["lat"] + rng.uniform(-0.0008, 0.0008), -90.0, 90.0), 6)
        lon = round(_clamp(bp["lon"] + rng.uniform(-0.0008, 0.0008), -180.0, 180.0), 6)

        telemetry, summary = _build_telemetry(
            rng,
            hours=hours,
            demand_scale=float(bp["demand_scale"]),
        )

        intersection = {
            "id": bp["id"],
            "name": bp["name"],
            "region": bp["region"],
            "corridor": bp["corridor"],
            "timezone": "UTC",
            "coordinates": {
                "lat": lat,
                "lon": lon,
            },
            "camera": _build_camera(bp["id"], rng),
            "lanes": _build_lanes(rng),
            "signal": _build_signal(rng),
            "telemetry": telemetry,
            "summary": summary,
        }
        intersections.append(intersection)
        regions_set.add(bp["region"])

        corridor_vehicles += summary["total_vehicles"]
        corridor_red_light += summary["violations"]["red_light"]
        corridor_footpath += summary["violations"]["footpath"]

    return {
        "schema_version": SCHEMA_VERSION,
        "generator": GENERATOR_NAME,
        "seed": seed,
        "count": count,
        "hours": hours,
        "anchor_utc": _iso_utc(DEFAULT_ANCHOR_UTC),
        "regions": sorted(regions_set),
        "intersections": intersections,
        "summary": {
            "total_intersections": count,
            "total_lanes": count * len(LANES),
            "total_telemetry_points": count * hours,
            "total_vehicles": corridor_vehicles,
            "total_violations": corridor_red_light + corridor_footpath,
            "violations_by_type": {
                "red_light": corridor_red_light,
                "footpath": corridor_footpath,
            },
        },
    }


def write_fixtures_json(output_path: str | os.PathLike[str], data: dict[str, Any]) -> Path:
    """Atomically write fixture data as formatted UTF-8 JSON to ``output_path``.

    Serializes the payload before touching disk, writes to a sibling temporary
    file with ``fsync``, and replaces the destination via ``os.replace``.
    """
    dest = Path(output_path)
    if dest.exists() and dest.is_dir():
        raise IsADirectoryError(f"output path is a directory: {dest}")

    payload = json.dumps(data, indent=2) + "\n"
    dest.parent.mkdir(parents=True, exist_ok=True)

    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=dest.parent,
            prefix=f".{dest.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, dest)
    except Exception:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
        raise

    return dest


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="seed_intersections",
        description="Generate deterministic multi-intersection corridor fixtures and hourly telemetry as JSON.",
    )
    parser.add_argument(
        "--count",
        type=int,
        default=DEFAULT_COUNT,
        help=f"Number of intersections to generate (default: {DEFAULT_COUNT}, min: 1).",
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=DEFAULT_SEED,
        help=f"Deterministic RNG seed (default: {DEFAULT_SEED}).",
    )
    parser.add_argument(
        "--hours",
        type=int,
        default=DEFAULT_HOURS,
        help=f"Hourly telemetry points per intersection (default: {DEFAULT_HOURS}, 0 to omit).",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Destination path for atomic JSON export.",
    )
    parser.add_argument(
        "--stdout",
        action="store_true",
        help="Write generated JSON to stdout (default when --output is not given).",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        fixtures = generate_intersection_fixtures(
            count=args.count,
            seed=args.seed,
            hours=args.hours,
        )
    except ValueError as exc:
        parser.error(str(exc))

    if args.output is not None:
        write_fixtures_json(args.output, fixtures)

    if args.stdout or args.output is None:
        sys.stdout.write(json.dumps(fixtures, indent=2) + "\n")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
