from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from pathlib import Path

from core.db import Database
from scripts.db_maintenance import check_integrity, main

SCRIPT_PATH = Path(__file__).resolve().parent.parent / "scripts" / "db_maintenance.py"


def _seed_db(db_path: Path) -> Database:
    """Create a populated WAL-mode SQLite database via core.db.Database."""
    db = Database(db_path)
    db.create_user("admin", "hashed-pw", "admin")
    db.log_violation("RED_LIGHT", lane_id="north", vehicle_class="car", confidence=0.92)
    db.log_signal_event("north", "GREEN", previous_state="RED", reason="adaptive", duration=12.0)
    db.log_lane_metrics({"north": 5, "south": 2}, {"north": "MODERATE", "south": "LIGHT"})
    db.audit("admin", "admin", "login", "ok", "127.0.0.1")
    db.log_upload(
        filename="clip_done.mp4",
        original_name="clip_done.mp4",
        frames=30,
        detections=10,
        violations=1,
        output_path="/tmp/clip_done_out.mp4",
        username="admin",
    )
    return db


def test_check_text_and_json(tmp_path, capsys):
    db_path = tmp_path / "traffic.db"
    _seed_db(db_path)

    # Human-readable output
    rc = main(["--db", str(db_path), "check"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "Integrity:    OK (ok)" in out
    assert "Journal mode: wal" in out
    assert "violations: 1" in out
    assert "lane_metrics: 2" in out

    # JSON output (with --db passed after subcommand)
    rc = main(["check", "--db", str(db_path), "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["integrity_check"] == ["ok"]
    assert payload["journal_mode"] == "wal"
    assert payload["size_bytes"] > 0
    assert payload["total_size_bytes"] >= payload["size_bytes"]
    assert payload["tables"]["violations"] == 1
    assert payload["tables"]["signal_events"] == 1
    assert payload["tables"]["lane_metrics"] == 2
    assert payload["tables"]["uploads"] == 1
    assert payload["tables"]["users"] == 1
    assert payload["tables"]["audit_log"] == 1
    assert payload["total_rows"] == sum(payload["tables"].values())


def test_check_missing_and_corrupt_db(tmp_path, capsys):
    missing = tmp_path / "does_not_exist.db"
    rc = main(["--db", str(missing), "check"])
    assert rc != 0
    assert not missing.exists()  # must not create an empty DB file
    assert "does not exist" in capsys.readouterr().err

    corrupt = tmp_path / "corrupt.db"
    corrupt.write_bytes(b"not a valid sqlite database file at all")
    rc = main(["--db", str(corrupt), "check", "--json"])
    assert rc != 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False


def test_backup_online_wal_and_integrity(tmp_path, capsys):
    db_path = tmp_path / "traffic.db"
    db = _seed_db(db_path)

    # Keep a live WAL connection open with recent uncommitted-checkpoint frames
    # to verify online Connection.backup() captures WAL state cleanly.
    live_conn = sqlite3.connect(str(db_path))
    try:
        live_conn.execute("PRAGMA journal_mode=WAL")
        live_conn.execute(
            "INSERT INTO violations (ts, camera_id, lane_id, type) VALUES (?, ?, ?, ?)",
            ("2026-01-01T00:00:00+00:00", "cam-1", "east", "FOOTPATH"),
        )
        live_conn.commit()

        backup_path = tmp_path / "backups" / "traffic-backup.db"
        rc = main(["--db", str(db_path), "backup", "--output", str(backup_path), "--json"])
        assert rc == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["integrity_ok"] is True
        assert payload["size_bytes"] > 0
        assert backup_path.is_file()
    finally:
        live_conn.close()

    ok, msgs = check_integrity(backup_path)
    assert ok is True
    assert msgs == ["ok"]

    backed_up = Database(backup_path)
    assert len(backed_up.recent_violations()) == 2
    assert len(backed_up.recent_signals()) == 1
    assert backed_up.get_user("admin") is not None
    assert len(db.recent_violations()) == 2


def test_backup_rejects_same_path_and_missing_source(tmp_path, capsys):
    db_path = tmp_path / "traffic.db"
    _seed_db(db_path)

    rc = main(["--db", str(db_path), "backup", "--output", str(db_path)])
    assert rc != 0
    assert "must differ" in capsys.readouterr().err

    rc = main(["--db", str(tmp_path / "missing.db"), "backup", "--output", str(tmp_path / "out.db")])
    assert rc != 0
    assert "does not exist" in capsys.readouterr().err


def test_prune_removes_only_old_telemetry_and_completed_uploads(tmp_path, capsys):
    db_path = tmp_path / "traffic.db"
    db = _seed_db(db_path)

    # Add a second set of rows and backdate the older rows past the retention window.
    old_ts = "2020-01-01T00:00:00+00:00"
    old_v_id = db.log_violation("FOOTPATH", lane_id="west")
    db.log_signal_event("south", "YELLOW", previous_state="GREEN", reason="timer", duration=3.0)
    db.log_lane_metrics({"west": 7}, {"west": "HEAVY"})
    old_completed_upload = db.log_upload(
        filename="old_done.mp4",
        original_name="old_done.mp4",
        frames=50,
        detections=12,
        violations=2,
        output_path="/tmp/old_done_out.mp4",
        username="admin",
    )
    old_incomplete_upload = db.log_upload(
        filename="old_pending.mp4",
        original_name="old_pending.mp4",
        frames=None,
        detections=None,
        violations=None,
        output_path=None,
        username="admin",
    )
    db.audit("admin", "admin", "override", "old audit", "127.0.0.1")

    with db._connect() as conn:
        conn.execute("UPDATE violations SET ts=? WHERE id=?", (old_ts, old_v_id))
        conn.execute("UPDATE signal_events SET ts=? WHERE lane_id='south'", (old_ts,))
        conn.execute("UPDATE lane_metrics SET ts=? WHERE lane_id='west'", (old_ts,))
        conn.execute(
            "UPDATE uploads SET ts=? WHERE id IN (?, ?)",
            (old_ts, old_completed_upload, old_incomplete_upload),
        )
        conn.execute("UPDATE audit_log SET ts=? WHERE action='override'", (old_ts,))

    # Dry-run should report exact counts without deleting anything
    rc = main(["--db", str(db_path), "prune", "--days", "30", "--dry-run", "--json"])
    assert rc == 0
    dry_report = json.loads(capsys.readouterr().out)
    assert dry_report["dry_run"] is True
    assert dry_report["deleted"] == {
        "lane_metrics": 1,
        "violations": 1,
        "signal_events": 1,
        "uploads": 1,
    }
    assert dry_report["total_deleted"] == 4
    assert len(db.recent_violations()) == 2  # untouched

    # Actual prune with --vacuum
    rc = main(["--db", str(db_path), "prune", "--days", "30", "--vacuum", "--json"])
    assert rc == 0
    prune_report = json.loads(capsys.readouterr().out)
    assert prune_report["dry_run"] is False
    assert prune_report["deleted"] == {
        "lane_metrics": 1,
        "violations": 1,
        "signal_events": 1,
        "uploads": 1,
    }
    assert prune_report["total_deleted"] == 4
    assert prune_report["vacuumed"] is True
    assert prune_report["wal_checkpoint"] is not None
    assert prune_report["wal_checkpoint"]["busy"] == 0

    # Recent rows, incomplete uploads, audit_log, and users remain intact
    assert len(db.recent_violations()) == 1
    assert len(db.recent_signals()) == 1
    remaining_uploads = db.recent_uploads()
    assert {u["filename"] for u in remaining_uploads} == {"clip_done.mp4", "old_pending.mp4"}
    assert len(db.recent_audit()) == 2
    assert db.get_user("admin") is not None

    ok, msgs = check_integrity(db_path)
    assert ok is True
    assert msgs == ["ok"]


def test_prune_rejects_negative_days(tmp_path, capsys):
    db_path = tmp_path / "traffic.db"
    _seed_db(db_path)
    rc = main(["--db", str(db_path), "prune", "--days", "-1"])
    assert rc != 0
    assert "--days must be >= 0" in capsys.readouterr().err


def test_restore_safety_guards_and_full_roundtrip(tmp_path, capsys):
    db_path = tmp_path / "traffic.db"
    backup_path = tmp_path / "backup.db"
    db = _seed_db(db_path)

    # Take a clean backup with 1 violation
    assert main(["--db", str(db_path), "backup", "--output", str(backup_path)]) == 0
    capsys.readouterr()

    # Mutate live DB (in WAL mode) so it diverges from the backup
    db.log_violation("FOOTPATH", lane_id="south")
    db.log_violation("RED_LIGHT", lane_id="east")
    assert len(db.recent_violations()) == 3

    # Restore without --yes must fail and leave live DB untouched
    rc = main(["--db", str(db_path), "restore", "--input", str(backup_path)])
    assert rc != 0
    assert "--yes" in capsys.readouterr().err
    assert len(db.recent_violations()) == 3

    # Restore from a corrupt file with --yes must fail and leave live DB untouched
    corrupt_backup = tmp_path / "corrupt_backup.db"
    corrupt_backup.write_bytes(b"corrupted payload")
    rc = main(["--db", str(db_path), "restore", "--input", str(corrupt_backup), "--yes"])
    assert rc != 0
    assert "integrity_check" in capsys.readouterr().err
    assert len(db.recent_violations()) == 3

    # Valid restore with --yes replaces live DB and clears stale WAL frames
    rc = main(["--db", str(db_path), "restore", "--input", str(backup_path), "--yes", "--json"])
    assert rc == 0
    restore_report = json.loads(capsys.readouterr().out)
    assert restore_report["integrity_ok"] is True

    restored = Database(db_path)
    assert len(restored.recent_violations()) == 1
    assert restored.recent_violations()[0]["type"] == "RED_LIGHT"
    assert restored.get_user("admin") is not None

    # Restore onto a brand-new target path (clean host scenario)
    fresh_target = tmp_path / "fresh" / "restored.db"
    rc = main(["--db", str(fresh_target), "restore", "--input", str(backup_path), "--yes"])
    assert rc == 0
    capsys.readouterr()
    assert fresh_target.is_file()
    assert len(Database(fresh_target).recent_violations()) == 1


def test_cli_subprocess_smoke(tmp_path):
    db_path = tmp_path / "cli_smoke.db"
    _seed_db(db_path)

    proc = subprocess.run(
        [sys.executable, str(SCRIPT_PATH), "--db", str(db_path), "check", "--json"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert data["ok"] is True
    assert data["journal_mode"] == "wal"
    assert data["tables"]["violations"] == 1
