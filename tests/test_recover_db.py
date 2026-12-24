from __future__ import annotations

import json
import re
import sqlite3
import subprocess
import sys
from pathlib import Path

from core.db import Database

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "recover_db.py"


def _run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        capture_output=True,
        text=True,
        check=False,
    )


def _create_populated_traffic_db(path: Path) -> dict[str, int]:
    """Create a realistic WAL-mode smart-traffic database with rows across tables."""
    db = Database(path)
    try:
        db.create_user("admin", "hash-admin", "admin")
        db.create_user("operator", "hash-op", "operator")
        db.log_violation("RED_LIGHT", lane_id="north", vehicle_class="car", confidence=0.92)
        db.log_violation("FOOTPATH", lane_id="south", vehicle_class="motorcycle", confidence=0.87)
        db.log_violation("RED_LIGHT", lane_id="east", vehicle_class="truck", confidence=0.81)
        db.log_signal_event("north", "GREEN", previous_state="RED", reason="adaptive", duration=12.0)
        db.log_signal_event("north", "YELLOW", previous_state="GREEN", reason="timer", duration=3.0)
        db.log_lane_metrics({"north": 5, "south": 2}, {"north": "MODERATE", "south": "LIGHT"})
        db.audit("admin", "admin", "login", "ok", "127.0.0.1")
        db.log_upload(
            filename="clip.mp4",
            original_name="clip.mp4",
            frames=24,
            detections=7,
            violations=1,
            output_path="/tmp/clip_out.mp4",
            username="admin",
        )
    finally:
        db.close()

    return {
        "audit_log": 1,
        "lane_metrics": 2,
        "sessions": 0,
        "signal_events": 2,
        "uploads": 1,
        "users": 2,
        "violations": 3,
    }


def test_healthy_db_check_only_mode(tmp_path: Path):
    db_path = tmp_path / "healthy.db"
    _create_populated_traffic_db(db_path)

    result = _run_cli(str(db_path), "--check-only")
    assert result.returncode == 0, result.stderr
    assert "PRAGMA quick_check:     ok" in result.stdout
    assert "PRAGMA integrity_check: ok" in result.stdout
    assert "Status:   OK" in result.stdout


def test_healthy_db_check_only_json_output(tmp_path: Path):
    db_path = tmp_path / "healthy.db"
    _create_populated_traffic_db(db_path)

    result = _run_cli(str(db_path), "--check-only", "--json")
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["mode"] == "check-only"
    assert payload["database"] == str(db_path)
    assert payload["quick_check"] == ["ok"]
    assert payload["quick_check_ok"] is True
    assert payload["integrity_check"] == ["ok"]
    assert payload["integrity_check_ok"] is True
    assert payload["ok"] is True


def test_full_dump_and_rebuild_preserves_all_rows_and_wal_mode(tmp_path: Path):
    source_db = tmp_path / "source.db"
    recovered_db = tmp_path / "recovered.db"
    expected_counts = _create_populated_traffic_db(source_db)

    result = _run_cli(str(source_db), "--output", str(recovered_db), "--json")
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)

    assert payload["ok"] is True
    assert payload["mode"] == "output"
    assert payload["output"] == str(recovered_db)
    assert payload["recovered_integrity_check"] == ["ok"]
    assert payload["recovered_integrity_check_ok"] is True
    assert payload["recovered_journal_mode"] == "wal"
    assert payload["table_counts"] == expected_counts
    assert payload["total_rows"] == sum(expected_counts.values())
    assert recovered_db.exists()

    # Independently verify recovered SQLite file integrity, WAL mode, and row contents.
    conn = sqlite3.connect(str(recovered_db))
    try:
        assert conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        users = conn.execute("SELECT username, role FROM users ORDER BY username").fetchall()
        assert users == [("admin", "admin"), ("operator", "operator")]
        violations = conn.execute(
            "SELECT type, lane_id FROM violations ORDER BY id"
        ).fetchall()
        assert violations == [
            ("RED_LIGHT", "north"),
            ("FOOTPATH", "south"),
            ("RED_LIGHT", "east"),
        ]
    finally:
        conn.close()


def test_in_place_recovery_creates_forensic_backup_and_swaps(tmp_path: Path):
    db_path = tmp_path / "traffic.db"
    expected_counts = _create_populated_traffic_db(db_path)
    original_bytes = db_path.read_bytes()

    result = _run_cli(str(db_path), "--in-place", "--json")
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)

    assert payload["ok"] is True
    assert payload["mode"] == "in-place"
    assert payload["output"] == str(db_path)
    assert payload["recovered_integrity_check"] == ["ok"]
    assert payload["recovered_journal_mode"] == "wal"
    assert payload["table_counts"] == expected_counts

    backup_str = payload["backup"]
    assert backup_str is not None
    backup_path = Path(backup_str)
    assert backup_path.exists()
    assert re.fullmatch(
        r"traffic\.db\.corrupt\.\d{8}T\d{6}(\d{6})?Z\.bak",
        backup_path.name,
    )
    assert backup_path.read_bytes() == original_bytes

    # Verify the swapped-in database is healthy, WAL-mode, and has all rows.
    conn = sqlite3.connect(str(db_path))
    try:
        assert conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        assert conn.execute("SELECT COUNT(*) FROM violations").fetchone()[0] == 3
        assert conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 2
    finally:
        conn.close()


def test_wal_checkpoint_option(tmp_path: Path):
    db_path = tmp_path / "wal_test.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, name TEXT)")
    conn.execute("INSERT INTO items (name) VALUES ('alpha'), ('beta')")
    conn.commit()
    conn.close()

    result = _run_cli(str(db_path), "--check-only", "--wal-checkpoint", "--json")
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["ok"] is True
    assert isinstance(payload["wal_checkpoint"], dict)
    assert set(payload["wal_checkpoint"].keys()) == {"busy", "log", "checkpointed"}
    assert payload["wal_checkpoint"]["busy"] == 0


def test_corrupt_non_sqlite_file_returns_clear_error(tmp_path: Path):
    corrupt_path = tmp_path / "corrupt.db"
    corrupt_path.write_bytes(b"THIS IS NOT A VALID SQLITE DATABASE FILE" * 16)
    output_path = tmp_path / "should_not_exist.db"

    # Text mode check-only
    res_check = _run_cli(str(corrupt_path), "--check-only")
    assert res_check.returncode != 0
    assert "not a valid SQLite 3 database" in res_check.stderr

    # JSON mode recovery
    res_recover = _run_cli(str(corrupt_path), "--output", str(output_path), "--json")
    assert res_recover.returncode != 0
    payload = json.loads(res_recover.stdout)
    assert payload["ok"] is False
    assert "error" in payload
    assert "not a valid SQLite 3 database" in payload["error"]
    assert not output_path.exists()


def test_missing_file_returns_error(tmp_path: Path):
    missing = tmp_path / "does_not_exist.db"
    result = _run_cli(str(missing), "--check-only", "--json")
    assert result.returncode != 0
    payload = json.loads(result.stdout)
    assert payload["ok"] is False
    assert "does not exist" in payload["error"]


def test_mutually_exclusive_flags_rejected(tmp_path: Path):
    db_path = tmp_path / "traffic.db"
    _create_populated_traffic_db(db_path)

    res1 = _run_cli(str(db_path), "--check-only", "--in-place")
    assert res1.returncode != 0

    res2 = _run_cli(str(db_path), "--in-place", "--output", str(tmp_path / "out.db"))
    assert res2.returncode != 0
