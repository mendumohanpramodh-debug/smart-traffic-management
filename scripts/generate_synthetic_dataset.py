#!/usr/bin/env python3
"""Deterministic synthetic traffic dataset generator CLI.

Generates realistic diurnal 24-hour multi-lane traffic patterns (morning 08:00
and evening 17:30 rush-hour peaks, overnight lull, occasional emergency vehicle
events, violation records, and adaptive signal events) using only the Python
standard library.

Usage examples:
    python3 scripts/generate_synthetic_dataset.py --output /tmp/traffic.json
    python3 scripts/generate_synthetic_dataset.py --format csv --output /tmp/traffic_csv/
    python3 scripts/generate_synthetic_dataset.py --format sqlite --output /tmp/traffic.db --seed 7
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import random
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

DEFAULT_SEED = 42
DEFAULT_HOURS = 24
DEFAULT_INTERVAL_MINUTES = 15
DEFAULT_LANES = 4
DEFAULT_FORMAT = "json"
DEFAULT_START_TIME = "2026-01-01T00:00:00Z"
SUPPORTED_FORMATS = ("json", "csv", "sqlite")

TRAFFIC_STATS_FIELDS = (
    "timestamp",
    "lane_id",
    "vehicle_count",
    "avg_speed_kmh",
    "density_level",
    "cars",
    "trucks",
    "motorcycles",
    "buses",
    "emergency_vehicle",
)

VIOLATION_FIELDS = (
    "timestamp",
    "lane_id",
    "violation_type",
    "vehicle_class",
    "confidence",
    "speed_kmh",
)

SIGNAL_EVENT_FIELDS = (
    "timestamp",
    "lane_id",
    "previous_state",
    "new_state",
    "duration_seconds",
    "reason",
)

SQLITE_SCHEMA = """
CREATE TABLE traffic_stats (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp TEXT NOT NULL,
    lane_id TEXT NOT NULL,
    vehicle_count INTEGER NOT NULL,
    avg_speed_kmh REAL NOT NULL,
    density_level TEXT NOT NULL,
    cars INTEGER NOT NULL,
    trucks INTEGER NOT NULL,
    motorcycles INTEGER NOT NULL,
    buses INTEGER NOT NULL,
    emergency_vehicle INTEGER NOT NULL
);
CREATE INDEX idx_traffic_stats_ts ON traffic_stats(timestamp);
CREATE INDEX idx_traffic_stats_lane ON traffic_stats(lane_id);
CREATE INDEX idx_traffic_stats_ts_lane ON traffic_stats(timestamp, lane_id);

CREATE TABLE violations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp TEXT NOT NULL,
    lane_id TEXT NOT NULL,
    violation_type TEXT NOT NULL,
    vehicle_class TEXT NOT NULL,
    confidence REAL NOT NULL,
    speed_kmh REAL NOT NULL
);
CREATE INDEX idx_violations_ts ON violations(timestamp);
CREATE INDEX idx_violations_lane ON violations(lane_id);
CREATE INDEX idx_violations_type ON violations(violation_type);

CREATE TABLE signal_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp TEXT NOT NULL,
    lane_id TEXT NOT NULL,
    previous_state TEXT NOT NULL,
    new_state TEXT NOT NULL,
    duration_seconds REAL NOT NULL,
    reason TEXT NOT NULL
);
CREATE INDEX idx_signal_events_ts ON signal_events(timestamp);
CREATE INDEX idx_signal_events_lane ON signal_events(lane_id);
CREATE INDEX idx_signal_events_reason ON signal_events(reason);
"""


def _parse_start_time(value: str | datetime) -> datetime:
    """Parse an ISO-8601 timestamp string or datetime into a UTC datetime."""
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            raise ValueError("start_time must be a non-empty ISO-8601 timestamp")
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
        except ValueError as exc:
            raise ValueError(f"invalid ISO-8601 start_time: {value!r}") from exc
    else:
        raise ValueError(f"start_time must be a string or datetime, got {type(value).__name__}")

    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _format_utc(dt: datetime) -> str:
    """Format a UTC datetime as an ISO-8601 Z string."""
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _diurnal_intensity(hour_of_day: float) -> float:
    """Return a smooth diurnal demand factor in ~[0.10, 1.05] for a 24h clock.

    Models:
    - Overnight lull around 01:00-04:30 (~0.10 - 0.16)
    - Morning rush peak centered at 08:00 (~0.92)
    - Midday plateau around 12:30 (~0.56)
    - Evening rush peak centered at 17:30 (~1.00)
    """
    baseline = 0.11
    morning_peak = 0.78 * math.exp(-0.5 * ((hour_of_day - 8.0) / 1.55) ** 2)
    midday_bump = 0.40 * math.exp(-0.5 * ((hour_of_day - 12.5) / 2.20) ** 2)
    evening_peak = 0.88 * math.exp(-0.5 * ((hour_of_day - 17.5) / 1.75) ** 2)
    late_evening = 0.18 * math.exp(-0.5 * ((hour_of_day - 21.0) / 1.60) ** 2)
    return baseline + morning_peak + midday_bump + evening_peak + late_evening


def _density_level(vehicle_count: int) -> str:
    """Classify per-interval vehicle count into a traffic density band."""
    if vehicle_count < 12:
        return "low"
    if vehicle_count < 28:
        return "moderate"
    if vehicle_count < 48:
        return "high"
    return "congested"


def _lane_multiplier(lane_index: int) -> float:
    """Deterministic per-lane demand multiplier across lane_1..lane_N."""
    pattern = (1.12, 0.96, 1.05, 0.87)
    return pattern[lane_index % len(pattern)]


def generate_dataset(
    *,
    seed: int = DEFAULT_SEED,
    hours: int = DEFAULT_HOURS,
    interval_minutes: int = DEFAULT_INTERVAL_MINUTES,
    lanes: int = DEFAULT_LANES,
    start_time: str | datetime = DEFAULT_START_TIME,
) -> dict[str, Any]:
    """Generate a deterministic synthetic traffic dataset.

    Returns a dictionary containing:
      - ``metadata``: generation parameters and record counts
      - ``traffic_stats``: per-interval, per-lane flow and composition metrics
      - ``violations``: simulated traffic violation events
      - ``signal_events``: adaptive phase transitions and emergency preemptions
    """
    if isinstance(hours, bool) or not isinstance(hours, int) or hours <= 0:
        raise ValueError("hours must be a positive integer")
    if (
        isinstance(interval_minutes, bool)
        or not isinstance(interval_minutes, int)
        or interval_minutes <= 0
    ):
        raise ValueError("interval_minutes must be a positive integer")
    if isinstance(lanes, bool) or not isinstance(lanes, int) or lanes < 1:
        raise ValueError("lanes must be an integer >= 1")
    if isinstance(seed, bool) or not isinstance(seed, int):
        raise ValueError("seed must be an integer")

    start_dt = _parse_start_time(start_time)
    rng = random.Random(seed)

    total_minutes = hours * 60
    num_intervals = max(1, total_minutes // interval_minutes)
    lane_ids = [f"lane_{idx + 1}" for idx in range(lanes)]

    traffic_stats: list[dict[str, Any]] = []
    violations: list[dict[str, Any]] = []
    signal_events: list[dict[str, Any]] = []

    lane_states: dict[str, str] = {
        lane_id: ("GREEN" if idx == 0 else "RED")
        for idx, lane_id in enumerate(lane_ids)
    }
    active_green_lane = lane_ids[0]
    scale_factor = interval_minutes / 15.0

    for step in range(num_intervals):
        current_dt = start_dt + timedelta(minutes=step * interval_minutes)
        ts_str = _format_utc(current_dt)
        hour_of_day = current_dt.hour + current_dt.minute / 60.0
        diurnal = _diurnal_intensity(hour_of_day)

        step_counts: dict[str, int] = {}
        emergency_lane: str | None = None

        for lane_idx, lane_id in enumerate(lane_ids):
            lane_factor = _lane_multiplier(lane_idx)
            expected_vehicles = 58.0 * diurnal * lane_factor * scale_factor
            noise = rng.gauss(0.0, max(1.0, expected_vehicles * 0.08))
            vehicle_count = max(1, int(round(expected_vehicles + noise)))
            step_counts[lane_id] = vehicle_count

            # Split vehicle_count into realistic vehicle classes summing to vehicle_count
            truck_ratio = rng.uniform(0.06, 0.14)
            moto_ratio = rng.uniform(0.05, 0.13)
            bus_ratio = rng.uniform(0.02, 0.06)

            trucks = int(round(vehicle_count * truck_ratio))
            motorcycles = int(round(vehicle_count * moto_ratio))
            buses = int(round(vehicle_count * bus_ratio))
            non_cars = trucks + motorcycles + buses
            if non_cars > vehicle_count:
                scale_down = vehicle_count / non_cars
                trucks = int(trucks * scale_down)
                motorcycles = int(motorcycles * scale_down)
                buses = int(buses * scale_down)
            cars = vehicle_count - (trucks + motorcycles + buses)

            # Average speed drops as congestion rises
            congestion = min(1.0, vehicle_count / max(1.0, 65.0 * scale_factor))
            avg_speed = round(
                max(12.0, min(68.0, 56.0 - 34.0 * congestion + rng.gauss(0.0, 2.2))),
                2,
            )

            # Occasional emergency vehicle event (~1.5% chance per lane-interval, max 1 per step)
            has_emergency = False
            if emergency_lane is None and rng.random() < 0.015:
                has_emergency = True
                emergency_lane = lane_id

            density = _density_level(int(round(vehicle_count / max(scale_factor, 0.25))))

            traffic_stats.append(
                {
                    "timestamp": ts_str,
                    "lane_id": lane_id,
                    "vehicle_count": vehicle_count,
                    "avg_speed_kmh": avg_speed,
                    "density_level": density,
                    "cars": cars,
                    "trucks": trucks,
                    "motorcycles": motorcycles,
                    "buses": buses,
                    "emergency_vehicle": has_emergency,
                }
            )

            # Generate realistic violations (~2-4% rate scaled by volume)
            violation_prob = min(0.35, 0.015 + 0.004 * vehicle_count)
            if rng.random() < violation_prob:
                num_violations = 1 + (1 if vehicle_count >= 40 and rng.random() < 0.30 else 0)
                for v_idx in range(num_violations):
                    v_offset_sec = rng.randint(0, max(1, interval_minutes * 60 - 1))
                    v_ts = _format_utc(current_dt + timedelta(seconds=v_offset_sec))
                    v_type = rng.choices(
                        ("red_light", "footpath", "speeding"),
                        weights=(0.55, 0.25, 0.20),
                        k=1,
                    )[0]
                    v_class = rng.choices(
                        ("car", "motorcycle", "truck", "bus"),
                        weights=(0.64, 0.22, 0.10, 0.04),
                        k=1,
                    )[0]
                    confidence = round(rng.uniform(0.72, 0.99), 3)
                    v_speed = round(
                        avg_speed + (rng.uniform(12.0, 28.0) if v_type == "speeding" else rng.uniform(-5.0, 8.0)),
                        2,
                    )
                    violations.append(
                        {
                            "timestamp": v_ts,
                            "lane_id": lane_id,
                            "violation_type": v_type,
                            "vehicle_class": v_class,
                            "confidence": confidence,
                            "speed_kmh": max(5.0, v_speed),
                        }
                    )

        # Signal phase selection: emergency preemption takes priority over demand-based selection
        if emergency_lane is not None:
            target_lane = emergency_lane
            reason = "emergency_preemption"
            green_duration = float(rng.randint(25, 45))
        else:
            target_lane = max(lane_ids, key=lambda lid: (step_counts[lid], -lane_ids.index(lid)))
            reason = "adaptive_demand"
            green_duration = float(min(45, max(10, 12 + int(step_counts[target_lane] * 0.5))))

        if target_lane != active_green_lane or emergency_lane is not None:
            if active_green_lane != target_lane:
                # Transition previous green lane: GREEN -> YELLOW -> ALL_RED -> RED
                signal_events.append(
                    {
                        "timestamp": ts_str,
                        "lane_id": active_green_lane,
                        "previous_state": lane_states[active_green_lane],
                        "new_state": "YELLOW",
                        "duration_seconds": 3.0,
                        "reason": reason,
                    }
                )
                all_red_ts = _format_utc(current_dt + timedelta(seconds=3))
                signal_events.append(
                    {
                        "timestamp": all_red_ts,
                        "lane_id": active_green_lane,
                        "previous_state": "YELLOW",
                        "new_state": "ALL_RED",
                        "duration_seconds": 1.0,
                        "reason": reason,
                    }
                )
                lane_states[active_green_lane] = "RED"
                green_ts = _format_utc(current_dt + timedelta(seconds=4))
            else:
                green_ts = ts_str

            prev_target_state = lane_states[target_lane]
            signal_events.append(
                {
                    "timestamp": green_ts,
                    "lane_id": target_lane,
                    "previous_state": prev_target_state,
                    "new_state": "GREEN",
                    "duration_seconds": green_duration,
                    "reason": reason,
                }
            )
            lane_states[target_lane] = "GREEN"
            active_green_lane = target_lane

    end_dt = start_dt + timedelta(minutes=num_intervals * interval_minutes)
    metadata = {
        "seed": seed,
        "hours": hours,
        "interval_minutes": interval_minutes,
        "lanes": lanes,
        "lane_ids": lane_ids,
        "start_time": _format_utc(start_dt),
        "end_time": _format_utc(end_dt),
        "intervals": num_intervals,
        "record_counts": {
            "traffic_stats": len(traffic_stats),
            "violations": len(violations),
            "signal_events": len(signal_events),
        },
    }

    return {
        "metadata": metadata,
        "traffic_stats": traffic_stats,
        "violations": violations,
        "signal_events": signal_events,
    }


def _write_csv_table(path: Path, fieldnames: tuple[str, ...], rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames, lineterminator="\n")
        writer.writeheader()
        for row in rows:
            writer.writerow({field: row[field] for field in fieldnames})


def _write_sqlite(dataset: dict[str, Any], output_path: Path) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    if output_path.exists():
        if output_path.is_dir():
            raise IsADirectoryError(f"SQLite output path is a directory: {output_path}")
        output_path.unlink()

    conn = sqlite3.connect(output_path)
    try:
        conn.executescript(SQLITE_SCHEMA)
        with conn:
            conn.executemany(
                """
                INSERT INTO traffic_stats (
                    timestamp, lane_id, vehicle_count, avg_speed_kmh, density_level,
                    cars, trucks, motorcycles, buses, emergency_vehicle
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        r["timestamp"],
                        r["lane_id"],
                        r["vehicle_count"],
                        r["avg_speed_kmh"],
                        r["density_level"],
                        r["cars"],
                        r["trucks"],
                        r["motorcycles"],
                        r["buses"],
                        1 if r["emergency_vehicle"] else 0,
                    )
                    for r in dataset["traffic_stats"]
                ],
            )
            conn.executemany(
                """
                INSERT INTO violations (
                    timestamp, lane_id, violation_type, vehicle_class, confidence, speed_kmh
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        r["timestamp"],
                        r["lane_id"],
                        r["violation_type"],
                        r["vehicle_class"],
                        r["confidence"],
                        r["speed_kmh"],
                    )
                    for r in dataset["violations"]
                ],
            )
            conn.executemany(
                """
                INSERT INTO signal_events (
                    timestamp, lane_id, previous_state, new_state, duration_seconds, reason
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        r["timestamp"],
                        r["lane_id"],
                        r["previous_state"],
                        r["new_state"],
                        r["duration_seconds"],
                        r["reason"],
                    )
                    for r in dataset["signal_events"]
                ],
            )
    finally:
        conn.close()


def write_dataset(dataset: dict[str, Any], output_path: str | Path, fmt: str) -> Path:
    """Write a generated dataset to disk in json, csv, or sqlite format.

    For ``csv`` format:
      - If ``output_path`` is an existing directory, ends with a path separator,
        or has no file extension, writes ``traffic_stats.csv``,
        ``violations.csv``, and ``signal_events.csv`` into that directory.
      - Otherwise writes ``traffic_stats`` directly to ``output_path``.
    """
    fmt_normalized = fmt.lower().strip()
    if fmt_normalized not in SUPPORTED_FORMATS:
        raise ValueError(f"unsupported format {fmt!r}; expected one of {SUPPORTED_FORMATS}")

    raw_str = str(output_path)
    path = Path(output_path)

    if fmt_normalized == "json":
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(dataset, indent=2) + "\n"
        path.write_text(payload, encoding="utf-8")
        return path

    if fmt_normalized == "csv":
        is_dir_target = (
            path.is_dir()
            or raw_str.endswith(("/", "\\"))
            or path.suffix == ""
        )
        if is_dir_target:
            path.mkdir(parents=True, exist_ok=True)
            _write_csv_table(path / "traffic_stats.csv", TRAFFIC_STATS_FIELDS, dataset["traffic_stats"])
            _write_csv_table(path / "violations.csv", VIOLATION_FIELDS, dataset["violations"])
            _write_csv_table(path / "signal_events.csv", SIGNAL_EVENT_FIELDS, dataset["signal_events"])
            return path
        _write_csv_table(path, TRAFFIC_STATS_FIELDS, dataset["traffic_stats"])
        return path

    _write_sqlite(dataset, path)
    return path


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser."""
    parser = argparse.ArgumentParser(
        prog="generate_synthetic_dataset.py",
        description=(
            "Generate deterministic synthetic multi-lane traffic datasets "
            "(traffic_stats, violations, signal_events) in JSON, CSV, or SQLite format."
        ),
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=DEFAULT_SEED,
        help=f"Random seed for deterministic generation (default: {DEFAULT_SEED}).",
    )
    parser.add_argument(
        "--hours",
        type=int,
        default=DEFAULT_HOURS,
        help=f"Total duration to simulate in hours, must be > 0 (default: {DEFAULT_HOURS}).",
    )
    parser.add_argument(
        "--interval-minutes",
        type=int,
        default=DEFAULT_INTERVAL_MINUTES,
        help=(
            "Sampling interval in minutes, must be > 0 "
            f"(default: {DEFAULT_INTERVAL_MINUTES})."
        ),
    )
    parser.add_argument(
        "--lanes",
        type=int,
        default=DEFAULT_LANES,
        help=f"Number of lanes to simulate (lane_1..lane_N), must be >= 1 (default: {DEFAULT_LANES}).",
    )
    parser.add_argument(
        "--format",
        dest="fmt",
        choices=SUPPORTED_FORMATS,
        default=DEFAULT_FORMAT,
        help=f"Output format: json, csv, or sqlite (default: {DEFAULT_FORMAT}).",
    )
    parser.add_argument(
        "--output",
        required=True,
        help="Destination file path (or directory path for multi-table CSV output).",
    )
    parser.add_argument(
        "--start-time",
        default=DEFAULT_START_TIME,
        help=f"Start timestamp in ISO-8601 UTC format (default: {DEFAULT_START_TIME}).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entry point returning process exit code."""
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.hours <= 0:
        parser.error("--hours must be a positive integer")
    if args.interval_minutes <= 0:
        parser.error("--interval-minutes must be a positive integer")
    if args.lanes < 1:
        parser.error("--lanes must be an integer >= 1")

    try:
        dataset = generate_dataset(
            seed=args.seed,
            hours=args.hours,
            interval_minutes=args.interval_minutes,
            lanes=args.lanes,
            start_time=args.start_time,
        )
        out_path = write_dataset(dataset, args.output, args.fmt)
    except (ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    counts = dataset["metadata"]["record_counts"]
    print(
        f"Generated {args.fmt} dataset at {out_path} "
        f"(traffic_stats={counts['traffic_stats']}, "
        f"violations={counts['violations']}, "
        f"signal_events={counts['signal_events']})"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
