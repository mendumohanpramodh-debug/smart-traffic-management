"""Self-contained tests for scripts/generate_synthetic_dataset.py.

Uses only stdlib + pytest (zero cv2, PyYAML, or YOLO weights).
"""

from __future__ import annotations

import csv
import json
import random
import sqlite3
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.generate_synthetic_dataset import (  # noqa: E402
    DEFAULT_START_TIME,
    SIGNAL_EVENT_FIELDS,
    TRAFFIC_STATS_FIELDS,
    VIOLATION_FIELDS,
    generate_dataset,
    main,
    write_dataset,
)

SCRIPT_PATH = ROOT / "scripts" / "generate_synthetic_dataset.py"


def _mean_vehicle_count_in_hours(
    traffic_stats: list[dict], start_hour: float, end_hour: float
) -> float:
    counts = []
    for row in traffic_stats:
        dt = datetime.fromisoformat(row["timestamp"].replace("Z", "+00:00"))
        hour = dt.hour + dt.minute / 60.0
        if start_hour <= hour < end_hour:
            counts.append(row["vehicle_count"])
    assert counts, f"No traffic_stats rows found in [{start_hour}, {end_hour})"
    return sum(counts) / len(counts)


class TestDeterminism:
    def test_identical_seed_produces_byte_identical_json(self, tmp_path: Path) -> None:
        out_a = tmp_path / "run_a.json"
        out_b = tmp_path / "run_b.json"

        write_dataset(generate_dataset(seed=123, hours=24, interval_minutes=15, lanes=4), out_a, "json")
        write_dataset(generate_dataset(seed=123, hours=24, interval_minutes=15, lanes=4), out_b, "json")

        assert out_a.read_bytes() == out_b.read_bytes()

    def test_identical_seed_produces_byte_identical_csv_file_and_dir(self, tmp_path: Path) -> None:
        file_a = tmp_path / "a.csv"
        file_b = tmp_path / "b.csv"
        write_dataset(generate_dataset(seed=99), file_a, "csv")
        write_dataset(generate_dataset(seed=99), file_b, "csv")
        assert file_a.read_bytes() == file_b.read_bytes()

        dir_a = tmp_path / "csv_a"
        dir_b = tmp_path / "csv_b"
        write_dataset(generate_dataset(seed=99), dir_a, "csv")
        write_dataset(generate_dataset(seed=99), dir_b, "csv")
        for filename in ("traffic_stats.csv", "violations.csv", "signal_events.csv"):
            assert (dir_a / filename).read_bytes() == (dir_b / filename).read_bytes()

    def test_different_seeds_produce_different_datasets(self) -> None:
        ds_a = generate_dataset(seed=1)
        ds_b = generate_dataset(seed=2)
        assert ds_a["traffic_stats"] != ds_b["traffic_stats"]

    def test_does_not_mutate_global_random_state(self) -> None:
        random.seed(777)
        before_state = random.getstate()
        generate_dataset(seed=42, hours=6)
        assert random.getstate() == before_state


class TestDiurnalTrafficModel:
    def test_rush_hour_peaks_exceed_overnight_lull(self) -> None:
        dataset = generate_dataset(seed=42, hours=24, interval_minutes=15, lanes=4)
        stats = dataset["traffic_stats"]

        overnight_avg = _mean_vehicle_count_in_hours(stats, 1.0, 4.0)
        morning_peak_avg = _mean_vehicle_count_in_hours(stats, 7.0, 9.0)
        evening_peak_avg = _mean_vehicle_count_in_hours(stats, 16.5, 18.5)

        assert morning_peak_avg > overnight_avg * 3.0
        assert evening_peak_avg > overnight_avg * 3.0

    def test_lane_coverage_and_vehicle_composition_invariants(self) -> None:
        dataset = generate_dataset(seed=42, hours=12, interval_minutes=30, lanes=5)
        stats = dataset["traffic_stats"]

        expected_lanes = {f"lane_{i}" for i in range(1, 6)}
        assert {row["lane_id"] for row in stats} == expected_lanes
        assert len(stats) == (12 * 60 // 30) * 5

        for row in stats:
            assert row["vehicle_count"] >= 1
            assert (
                row["cars"] + row["trucks"] + row["motorcycles"] + row["buses"]
                == row["vehicle_count"]
            )
            assert row["density_level"] in {"low", "moderate", "high", "congested"}
            assert row["avg_speed_kmh"] > 0

    def test_emergency_events_and_violations_validity(self) -> None:
        dataset = generate_dataset(seed=42, hours=48, interval_minutes=15, lanes=4)
        stats = dataset["traffic_stats"]
        violations = dataset["violations"]
        signal_events = dataset["signal_events"]

        emergency_rows = [r for r in stats if r["emergency_vehicle"]]
        preemption_events = [e for e in signal_events if e["reason"] == "emergency_preemption"]
        assert len(emergency_rows) > 0
        assert len(preemption_events) >= len(emergency_rows)

        assert len(violations) > 0
        for v in violations:
            assert v["lane_id"] in {"lane_1", "lane_2", "lane_3", "lane_4"}
            assert v["violation_type"] in {"red_light", "footpath", "speeding"}
            assert v["vehicle_class"] in {"car", "motorcycle", "truck", "bus"}
            assert 0.0 < v["confidence"] <= 1.0
            assert v["speed_kmh"] > 0

    def test_custom_start_time_as_datetime_and_iso(self) -> None:
        dt = datetime(2026, 6, 15, 6, 0, 0, tzinfo=timezone.utc)
        ds_dt = generate_dataset(seed=10, hours=2, interval_minutes=30, start_time=dt)
        ds_str = generate_dataset(
            seed=10, hours=2, interval_minutes=30, start_time="2026-06-15T06:00:00Z"
        )
        assert ds_dt == ds_str
        assert ds_dt["metadata"]["start_time"] == "2026-06-15T06:00:00Z"
        assert ds_dt["traffic_stats"][0]["timestamp"] == "2026-06-15T06:00:00Z"


class TestOutputFormats:
    def test_json_output_structure_and_counts(self, tmp_path: Path) -> None:
        dataset = generate_dataset(seed=42, hours=24, interval_minutes=15, lanes=4)
        out_file = tmp_path / "nested" / "dataset.json"
        written = write_dataset(dataset, out_file, "json")

        assert written == out_file
        loaded = json.loads(out_file.read_text(encoding="utf-8"))
        assert set(loaded.keys()) == {"metadata", "traffic_stats", "violations", "signal_events"}
        assert loaded["metadata"]["seed"] == 42
        assert loaded["metadata"]["start_time"] == DEFAULT_START_TIME
        assert loaded["metadata"]["record_counts"] == {
            "traffic_stats": len(loaded["traffic_stats"]),
            "violations": len(loaded["violations"]),
            "signal_events": len(loaded["signal_events"]),
        }

    def test_csv_single_file_and_directory_modes(self, tmp_path: Path) -> None:
        dataset = generate_dataset(seed=42, hours=6, interval_minutes=15, lanes=4)

        csv_file = tmp_path / "stats.csv"
        write_dataset(dataset, csv_file, "csv")
        assert csv_file.is_file()
        with csv_file.open("r", encoding="utf-8", newline="") as handle:
            reader = csv.DictReader(handle)
            assert tuple(reader.fieldnames or ()) == TRAFFIC_STATS_FIELDS
            rows = list(reader)
            assert len(rows) == len(dataset["traffic_stats"])

        csv_dir = tmp_path / "export_dir"
        write_dataset(dataset, csv_dir, "csv")
        assert csv_dir.is_dir()

        expected_files = {
            "traffic_stats.csv": (TRAFFIC_STATS_FIELDS, len(dataset["traffic_stats"])),
            "violations.csv": (VIOLATION_FIELDS, len(dataset["violations"])),
            "signal_events.csv": (SIGNAL_EVENT_FIELDS, len(dataset["signal_events"])),
        }
        for filename, (fields, expected_count) in expected_files.items():
            path = csv_dir / filename
            assert path.is_file()
            with path.open("r", encoding="utf-8", newline="") as handle:
                reader = csv.DictReader(handle)
                assert tuple(reader.fieldnames or ()) == fields
                assert len(list(reader)) == expected_count

    def test_sqlite_output_schema_indexes_and_rows(self, tmp_path: Path) -> None:
        dataset = generate_dataset(seed=42, hours=12, interval_minutes=15, lanes=4)
        db_path = tmp_path / "traffic.db"
        write_dataset(dataset, db_path, "sqlite")
        assert db_path.is_file()

        conn = sqlite3.connect(db_path)
        try:
            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                ).fetchall()
            }
            assert tables == {"traffic_stats", "violations", "signal_events"}

            indexes = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='index' AND name NOT LIKE 'sqlite_%'"
                ).fetchall()
            }
            assert "idx_traffic_stats_ts" in indexes
            assert "idx_violations_ts" in indexes
            assert "idx_signal_events_ts" in indexes

            for table in ("traffic_stats", "violations", "signal_events"):
                count = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                assert count == len(dataset[table])
        finally:
            conn.close()

    def test_write_dataset_rejects_unknown_format(self, tmp_path: Path) -> None:
        dataset = generate_dataset(seed=1, hours=1)
        with pytest.raises(ValueError, match="unsupported format"):
            write_dataset(dataset, tmp_path / "out.xml", "xml")


class TestCLI:
    def test_cli_help_exits_zero(self) -> None:
        result = subprocess.run(
            [sys.executable, str(SCRIPT_PATH), "--help"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0
        for flag in (
            "--seed",
            "--hours",
            "--interval-minutes",
            "--lanes",
            "--format",
            "--output",
            "--start-time",
        ):
            assert flag in result.stdout

    @pytest.mark.parametrize("fmt,filename", [("json", "out.json"), ("csv", "out.csv"), ("sqlite", "out.db")])
    def test_cli_main_generates_each_format(self, tmp_path: Path, fmt: str, filename: str) -> None:
        out_path = tmp_path / filename
        exit_code = main(
            [
                "--seed",
                "7",
                "--hours",
                "4",
                "--interval-minutes",
                "15",
                "--lanes",
                "4",
                "--format",
                fmt,
                "--output",
                str(out_path),
            ]
        )
        assert exit_code == 0
        assert out_path.exists()

    @pytest.mark.parametrize(
        "bad_args",
        [
            [],  # missing required --output
            ["--output", "/tmp/x.json", "--format", "parquet"],
            ["--output", "/tmp/x.json", "--hours", "0"],
            ["--output", "/tmp/x.json", "--hours", "-2"],
            ["--output", "/tmp/x.json", "--interval-minutes", "0"],
            ["--output", "/tmp/x.json", "--lanes", "0"],
        ],
    )
    def test_cli_invalid_arguments_fail_cleanly(self, bad_args: list[str]) -> None:
        with pytest.raises(SystemExit) as exc_info:
            main(bad_args)
        assert exc_info.value.code != 0

    def test_cli_invalid_start_time_returns_nonzero(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        code = main(["--output", str(tmp_path / "x.json"), "--start-time", "not-a-timestamp"])
        captured = capsys.readouterr()
        assert code == 2
        assert "invalid ISO-8601 start_time" in captured.err
