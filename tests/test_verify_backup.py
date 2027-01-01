"""Tests for scripts/verify_backup.py and systemd backup unit/timer files."""

from __future__ import annotations

import configparser
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

from core.db import Database
from scripts import verify_backup

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SCRIPT_PATH = PROJECT_ROOT / "scripts" / "verify_backup.py"
SERVICE_UNIT_PATH = PROJECT_ROOT / "deploy" / "systemd" / "smart-traffic-backup.service"
TIMER_UNIT_PATH = PROJECT_ROOT / "deploy" / "systemd" / "smart-traffic-backup.timer"


def _seed_database(db_path: Path) -> Database:
    """Create a WAL-mode traffic database with realistic rows across tables."""
    db = Database(db_path)
    db.create_user("admin", "pbkdf2:sha256:dummy", "admin")
    db.log_violation(
        "red_light",
        lane_id="south",
        vehicle_class="car",
        confidence=0.92,
        bbox=[10, 20, 100, 120],
        details={"speed": 42},
    )
    db.log_violation(
        "footpath",
        lane_id="north",
        vehicle_class="motorcycle",
        confidence=0.81,
    )
    db.log_signal_event(
        "south",
        "GREEN",
        previous_state="RED",
        reason="adaptive",
        duration=15.0,
    )
    db.log_lane_metrics({"north": 4, "south": 7}, {"north": "LOW", "south": "MEDIUM"})
    db.audit("admin", "admin", "login", detail="ok", ip="127.0.0.1")
    return db


def _run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT_PATH), *args],
        capture_output=True,
        text=True,
        check=False,
    )


def test_online_backup_integrity_row_counts_and_sha256(tmp_path: Path) -> None:
    db_path = tmp_path / "traffic.db"
    backup_dir = tmp_path / "backups"
    db = _seed_database(db_path)
    try:
        proc = _run_cli(
            "--db",
            str(db_path),
            "--output-dir",
            str(backup_dir),
            "--json",
        )
        assert proc.returncode == 0, proc.stderr
        payload = json.loads(proc.stdout)

        assert payload["ok"] is True
        assert payload["mode"] == "backup"
        assert payload["integrity_ok"] is True
        assert payload["integrity_messages"] == ["ok"]
        assert payload["row_counts_match"] is True
        assert payload["row_count_mismatches"] == {}
        assert payload["table_counts"]["violations"] == 2
        assert payload["table_counts"]["signal_events"] == 1
        assert payload["table_counts"]["lane_metrics"] == 2
        assert payload["table_counts"]["users"] == 1
        assert payload["table_counts"]["audit_log"] == 1

        backup_path = Path(payload["backup_path"])
        sidecar_path = Path(payload["sidecar_path"])
        assert backup_path.is_file()
        assert sidecar_path.is_file()
        assert sidecar_path == Path(f"{backup_path}.sha256")

        expected_digest = hashlib.sha256(backup_path.read_bytes()).hexdigest()
        assert payload["sha256"] == expected_digest
        sidecar_text = sidecar_path.read_text(encoding="utf-8").strip()
        assert sidecar_text == f"{expected_digest}  {backup_path.name}"

        # Re-verify the created backup via --verify-existing (including source row counts).
        verify_proc = _run_cli(
            "--verify-existing",
            str(backup_path),
            "--db",
            str(db_path),
            "--json",
        )
        assert verify_proc.returncode == 0, verify_proc.stderr
        verify_payload = json.loads(verify_proc.stdout)
        assert verify_payload["ok"] is True
        assert verify_payload["mode"] == "verify_existing"
        assert verify_payload["integrity_ok"] is True
        assert verify_payload["sidecar_present"] is True
        assert verify_payload["checksum_ok"] is True
        assert verify_payload["row_counts_match"] is True
    finally:
        db.close()


def test_corrupted_backup_detected_nonzero_exit(tmp_path: Path) -> None:
    db_path = tmp_path / "traffic.db"
    backup_dir = tmp_path / "backups"
    db = _seed_database(db_path)
    try:
        proc = _run_cli("--db", str(db_path), "--output-dir", str(backup_dir), "--json")
        assert proc.returncode == 0
        backup_path = Path(json.loads(proc.stdout)["backup_path"])
    finally:
        db.close()

    # Corrupt the SQLite file contents directly and remove the sidecar so integrity_check is tested.
    verify_backup.sidecar_path_for(backup_path).unlink()
    backup_path.write_bytes(b"NOT A VALID SQLITE DATABASE" * 128)

    corrupt_proc = _run_cli("--verify-existing", str(backup_path), "--json")
    assert corrupt_proc.returncode != 0
    payload = json.loads(corrupt_proc.stdout)
    assert payload["ok"] is False
    assert payload["integrity_ok"] is False
    assert payload["errors"]


def test_corrupted_sqlite_page_detected_nonzero_exit(tmp_path: Path) -> None:
    db_path = tmp_path / "traffic.db"
    backup_dir = tmp_path / "backups"
    db = _seed_database(db_path)
    try:
        proc = _run_cli("--db", str(db_path), "--output-dir", str(backup_dir), "--json")
        assert proc.returncode == 0
        backup_path = Path(json.loads(proc.stdout)["backup_path"])
    finally:
        db.close()

    # Keep the valid SQLite header intact but corrupt B-tree page payload bytes.
    data = bytearray(backup_path.read_bytes())
    assert len(data) > 4096
    for idx in range(4096, min(len(data), 4608)):
        data[idx] ^= 0xFF
    backup_path.write_bytes(bytes(data))
    verify_backup.sidecar_path_for(backup_path).unlink()

    corrupt_proc = _run_cli("--verify-existing", str(backup_path), "--json")
    assert corrupt_proc.returncode != 0
    payload = json.loads(corrupt_proc.stdout)
    assert payload["ok"] is False
    assert payload["integrity_ok"] is False


def test_sha256_sidecar_mismatch_detected_nonzero_exit(tmp_path: Path) -> None:
    db_path = tmp_path / "traffic.db"
    backup_dir = tmp_path / "backups"
    db = _seed_database(db_path)
    try:
        proc = _run_cli("--db", str(db_path), "--output-dir", str(backup_dir), "--json")
        assert proc.returncode == 0
        payload = json.loads(proc.stdout)
        backup_path = Path(payload["backup_path"])
        sidecar_path = Path(payload["sidecar_path"])
    finally:
        db.close()

    # Tamper with the .sha256 sidecar while keeping the SQLite file valid.
    sidecar_path.write_text(f"{'0' * 64}  {backup_path.name}\n", encoding="utf-8")

    verify_proc = _run_cli("--verify-existing", str(backup_path), "--json")
    assert verify_proc.returncode != 0
    verify_payload = json.loads(verify_proc.stdout)
    assert verify_payload["ok"] is False
    assert verify_payload["integrity_ok"] is True
    assert verify_payload["checksum_ok"] is False
    assert any("SHA-256 mismatch" in err for err in verify_payload["errors"])


def test_row_count_mismatch_detected_nonzero_exit(tmp_path: Path) -> None:
    db_path = tmp_path / "traffic.db"
    backup_dir = tmp_path / "backups"
    db = _seed_database(db_path)
    try:
        proc = _run_cli("--db", str(db_path), "--output-dir", str(backup_dir), "--json")
        assert proc.returncode == 0
        backup_path = Path(json.loads(proc.stdout)["backup_path"])

        # Add an extra row to the source DB after the backup so row counts diverge.
        db.log_violation("red_light", lane_id="east", vehicle_class="truck", confidence=0.95)
    finally:
        db.close()

    verify_proc = _run_cli(
        "--verify-existing",
        str(backup_path),
        "--db",
        str(db_path),
        "--json",
    )
    assert verify_proc.returncode != 0
    verify_payload = json.loads(verify_proc.stdout)
    assert verify_payload["ok"] is False
    assert verify_payload["row_counts_match"] is False
    assert verify_payload["row_count_mismatches"]["violations"] == {"source": 3, "backup": 2}


def test_missing_source_db_returns_nonzero(tmp_path: Path) -> None:
    proc = _run_cli(
        "--db",
        str(tmp_path / "does-not-exist.db"),
        "--output-dir",
        str(tmp_path / "backups"),
        "--json",
    )
    assert proc.returncode != 0
    payload = json.loads(proc.stdout)
    assert payload["ok"] is False
    assert any("not found" in err.lower() for err in payload["errors"])


def test_backup_rotation_keeps_newest_two(tmp_path: Path) -> None:
    db_path = tmp_path / "traffic.db"
    backup_dir = tmp_path / "backups"
    db = _seed_database(db_path)
    created: list[Path] = []
    try:
        for i in range(4):
            proc = _run_cli(
                "--db",
                str(db_path),
                "--output-dir",
                str(backup_dir),
                "--keep",
                "2",
                "--json",
            )
            assert proc.returncode == 0, proc.stderr
            payload = json.loads(proc.stdout)
            backup_path = Path(payload["backup_path"])
            # Set strictly increasing mtimes to guarantee deterministic ordering across filesystems.
            ts = 1_700_000_000 + i * 60
            os.utime(backup_path, (ts, ts))
            created.append(backup_path)
    finally:
        db.close()

    remaining_dbs = sorted(backup_dir.glob("traffic-*.db"))
    remaining_sidecars = sorted(backup_dir.glob("traffic-*.db.sha256"))
    assert len(remaining_dbs) == 2
    assert len(remaining_sidecars) == 2

    expected_kept = sorted(created[-2:])
    assert remaining_dbs == expected_kept
    assert remaining_sidecars == [Path(f"{p}.sha256") for p in expected_kept]

    for old in created[:2]:
        assert not old.exists()
        assert not verify_backup.sidecar_path_for(old).exists()


def _parse_systemd_unit(path: Path) -> configparser.ConfigParser:
    parser = configparser.ConfigParser(interpolation=None)
    parser.optionxform = str  # preserve systemd key casing
    parser.read(path, encoding="utf-8")
    return parser


def test_systemd_service_unit_validation() -> None:
    assert SERVICE_UNIT_PATH.is_file()
    unit = _parse_systemd_unit(SERVICE_UNIT_PATH)

    assert unit.has_section("Unit")
    assert unit.has_section("Service")

    service = unit["Service"]
    assert service["Type"] == "oneshot"
    assert service["User"] == "traffic"
    assert service["Group"] == "traffic"
    assert "scripts/verify_backup.py" in service["ExecStart"]

    # Production hardening checks
    assert service["NoNewPrivileges"] == "true"
    assert service["PrivateTmp"] == "true"
    assert service["PrivateDevices"] == "true"
    assert service["PrivateNetwork"] == "true"
    assert service["ProtectSystem"] == "strict"
    assert service["ProtectHome"] == "true"
    assert service["ProtectKernelTunables"] == "true"
    assert service["ProtectKernelModules"] == "true"
    assert service["ProtectControlGroups"] == "true"
    assert service["RestrictSUIDSGID"] == "true"
    assert service["LockPersonality"] == "true"
    assert "ReadWritePaths" in service


def test_systemd_timer_unit_validation() -> None:
    assert TIMER_UNIT_PATH.is_file()
    unit = _parse_systemd_unit(TIMER_UNIT_PATH)

    assert unit.has_section("Unit")
    assert unit.has_section("Timer")
    assert unit.has_section("Install")

    timer = unit["Timer"]
    assert timer["OnCalendar"] == "daily"
    assert timer["RandomizedDelaySec"] == "15m"
    assert timer["Persistent"] == "true"
    assert timer["Unit"] == "smart-traffic-backup.service"

    install = unit["Install"]
    assert install["WantedBy"] == "timers.target"
