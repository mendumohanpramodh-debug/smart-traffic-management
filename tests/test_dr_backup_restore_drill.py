"""Self-contained pytest suite for scripts/dr_backup_restore_drill.py."""

from __future__ import annotations

from dataclasses import FrozenInstanceError
import hashlib
import json
from pathlib import Path
import sqlite3
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.dr_backup_restore_drill import (  # noqa: E402
    DrillReport,
    DrillStep,
    main,
    run_dr_drill,
)

SCRIPT_PATH = ROOT / "scripts" / "dr_backup_restore_drill.py"


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _create_populated_wal_db(db_path: Path) -> dict[str, int]:
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(
            """
            CREATE TABLE violations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                lane TEXT NOT NULL,
                kind TEXT NOT NULL
            );
            CREATE TABLE signal_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                lane TEXT NOT NULL,
                state TEXT NOT NULL
            );
            CREATE TABLE empty_table (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                note TEXT
            );
            """
        )
        conn.executemany(
            "INSERT INTO violations (lane, kind) VALUES (?, ?)",
            [("north", "red_light"), ("south", "footpath"), ("east", "red_light")],
        )
        conn.executemany(
            "INSERT INTO signal_events (lane, state) VALUES (?, ?)",
            [("north", "GREEN"), ("north", "YELLOW")],
        )
        conn.commit()
    finally:
        conn.close()
    return {"empty_table": 0, "signal_events": 2, "violations": 3}


def test_synthetic_dr_drill_end_to_end() -> None:
    report = run_dr_drill()

    assert isinstance(report, DrillReport)
    assert report.passed is True
    assert report.source_db == "synthetic"
    assert report.rto_ms >= 0.0
    assert report.row_counts_before
    assert report.row_counts_after == report.row_counts_before
    assert [step.name for step in report.steps] == [
        "prepare_live_db",
        "pre_backup_verify",
        "online_backup",
        "simulate_corruption",
        "restore_and_verify",
    ]
    assert all(step.passed for step in report.steps)
    assert all(step.duration_ms >= 0.0 for step in report.steps)


def test_populated_db_drill_leaves_source_untouched(tmp_path: Path) -> None:
    source_db = tmp_path / "traffic.db"
    expected_counts = _create_populated_wal_db(source_db)
    work_dir = tmp_path / "isolated_work"

    before_sha = _sha256(source_db)
    before_stat = source_db.stat()

    report = run_dr_drill(source_db=source_db, work_dir=work_dir)

    assert report.passed is True
    assert report.source_db == str(source_db)
    assert report.row_counts_before == expected_counts
    assert report.row_counts_after == expected_counts
    assert report.rto_ms >= 0.0

    # Original source_db must be completely untouched.
    assert _sha256(source_db) == before_sha
    assert source_db.stat().st_mtime_ns == before_stat.st_mtime_ns
    assert source_db.stat().st_size == before_stat.st_size

    # Isolated work artifacts exist inside work_dir.
    assert (work_dir / "live.db").exists()
    assert (work_dir / "backup.db").exists()
    assert (work_dir / "restored.db").exists()


def test_missing_source_db_fails_cleanly(tmp_path: Path) -> None:
    missing_db = tmp_path / "does_not_exist.db"
    report = run_dr_drill(source_db=missing_db)

    assert report.passed is False
    assert report.source_db == str(missing_db)
    assert len(report.steps) == 1
    assert report.steps[0].name == "prepare_live_db"
    assert report.steps[0].passed is False

    exit_code = main(["--db", str(missing_db), "--json"])
    assert exit_code == 1


def test_cli_json_output_schema(tmp_path: Path) -> None:
    source_db = tmp_path / "cli_source.db"
    expected_counts = _create_populated_wal_db(source_db)

    proc = subprocess.run(
        [sys.executable, str(SCRIPT_PATH), "--db", str(source_db), "--json"],
        capture_output=True,
        text=True,
        check=False,
    )

    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)

    assert set(payload.keys()) == {
        "passed",
        "source_db",
        "rto_ms",
        "row_counts_before",
        "row_counts_after",
        "steps",
    }
    assert payload["passed"] is True
    assert payload["source_db"] == str(source_db)
    assert isinstance(payload["rto_ms"], (int, float))
    assert payload["rto_ms"] >= 0.0
    assert payload["row_counts_before"] == expected_counts
    assert payload["row_counts_after"] == expected_counts
    assert isinstance(payload["steps"], list)
    assert len(payload["steps"]) == 5

    for step in payload["steps"]:
        assert set(step.keys()) == {"name", "passed", "duration_ms", "detail"}
        assert isinstance(step["name"], str)
        assert step["passed"] is True
        assert isinstance(step["duration_ms"], (int, float))
        assert isinstance(step["detail"], str)


def test_cli_help_exits_zero() -> None:
    proc = subprocess.run(
        [sys.executable, str(SCRIPT_PATH), "--help"],
        capture_output=True,
        text=True,
        check=False,
    )

    assert proc.returncode == 0
    assert "--db" in proc.stdout
    assert "--json" in proc.stdout


def test_drill_step_is_frozen_and_serializable() -> None:
    step = DrillStep(name="online_backup", passed=True, duration_ms=1.25, detail="ok")
    with pytest.raises(FrozenInstanceError):
        step.passed = False  # type: ignore[misc]

    assert step.to_dict() == {
        "name": "online_backup",
        "passed": True,
        "duration_ms": 1.25,
        "detail": "ok",
    }
