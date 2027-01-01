from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from core.db import Database, _hash_session_id
from core.gdpr_export import erase_user_data, export_user_data, main as gdpr_cli_main

PROJECT_ROOT = Path(__file__).resolve().parent.parent
PRIVACY_DOC = PROJECT_ROOT / "docs" / "PRIVACY_AND_COMPLIANCE.md"


def _seed_sample_db(tmp_path: Path) -> tuple[Path, Database, dict[str, str]]:
    db_path = tmp_path / "traffic.db"
    db = Database(db_path)

    alice_hash = "pbkdf2:sha256:600000$alicesalt$9f86d081884c7d659a2feaa0c55ad015"
    bob_hash = "pbkdf2:sha256:600000$bobsalt$4b227777d4dd1fc61c6f884f48641d02"
    db.create_user("alice", alice_hash, "operator")
    db.create_user("bob", bob_hash, "viewer")

    alice_active_sid = db.create_session("alice", ttl=3600)
    alice_revoked_sid = db.create_session("alice", ttl=3600)
    db.revoke_session(alice_revoked_sid)
    alice_expired_sid = db.create_session("alice", ttl=-60)
    bob_active_sid = db.create_session("bob", ttl=3600)

    db.audit("alice", "operator", "login", "", "10.0.0.15")
    db.audit("alice", "operator", "signal_override", "north:GREEN:30s", "10.0.0.15")
    db.audit("bob", "viewer", "login", "", "10.0.0.22")

    db.log_upload(
        filename="alice_clip.mp4",
        original_name="intersection_morning.mp4",
        frames=120,
        detections=45,
        violations=2,
        output_path="/tmp/alice_out.mp4",
        username="alice",
    )
    db.log_upload(
        filename="bob_clip.mp4",
        original_name="south_lane.mp4",
        frames=60,
        detections=12,
        violations=0,
        output_path="/tmp/bob_out.mp4",
        username="bob",
    )

    # Traffic safety telemetry (must remain intact after user erasure).
    db.log_violation(
        "RED_LIGHT",
        lane_id="north",
        vehicle_class="car",
        confidence=0.92,
        bbox=[10, 20, 100, 120],
        details={"track_id": 11},
        snapshot="data/violations/snap_1.jpg",
    )
    db.log_signal_event(
        "north",
        "GREEN",
        previous_state="RED",
        reason="manual_override",
        duration=30.0,
    )
    db.log_lane_metrics({"north": 7, "south": 3}, {"north": "MEDIUM", "south": "LIGHT"})

    secrets_map = {
        "alice_hash": alice_hash,
        "bob_hash": bob_hash,
        "alice_active_sid": alice_active_sid,
        "alice_revoked_sid": alice_revoked_sid,
        "alice_expired_sid": alice_expired_sid,
        "bob_active_sid": bob_active_sid,
    }
    return db_path, db, secrets_map


def _snapshot_all_tables(db_path: Path) -> dict[str, list[tuple]]:
    conn = sqlite3.connect(db_path)
    try:
        tables = (
            "users",
            "sessions",
            "audit_log",
            "uploads",
            "violations",
            "signal_events",
            "lane_metrics",
        )
        return {
            table: conn.execute(f"SELECT * FROM {table}").fetchall()
            for table in tables
        }
    finally:
        conn.close()


def test_export_user_data_completeness_and_strict_secret_exclusion(tmp_path: Path) -> None:
    db_path, db, secret_values = _seed_sample_db(tmp_path)
    try:
        bundle = export_user_data(db_path, "alice")
    finally:
        db.close()

    # Must be strictly JSON-serializable.
    serialized = json.dumps(bundle)

    assert bundle["found"] is True
    assert bundle["username"] == "alice"
    assert bundle["regulation"] == "GDPR Article 15 / Article 20"
    assert bundle["user"]["username"] == "alice"
    assert bundle["user"]["role"] == "operator"
    assert bundle["user"]["active"] is True
    assert bundle["user"]["created_at"]

    # Session counts and timestamps.
    sessions = bundle["sessions"]
    assert sessions["total"] == 3
    assert sessions["active"] == 1
    assert sessions["revoked"] == 1
    assert sessions["expired"] == 1
    assert len(sessions["records"]) == 3
    statuses = {r["status"] for r in sessions["records"]}
    assert statuses == {"active", "revoked", "expired"}
    for rec in sessions["records"]:
        assert set(rec.keys()) == {"created_at", "expires_at", "revoked_at", "status"}

    # Audit & upload attribution.
    assert len(bundle["audit_log"]) == 2
    assert {r["action"] for r in bundle["audit_log"]} == {"login", "signal_override"}
    assert len(bundle["uploads"]) == 1
    assert bundle["uploads"][0]["filename"] == "alice_clip.mp4"

    # Strict exclusion of password_hash and raw/hashed session tokens.
    assert "password_hash" not in serialized
    assert "session_id" not in serialized
    assert secret_values["alice_hash"] not in serialized
    for key in ("alice_active_sid", "alice_revoked_sid", "alice_expired_sid"):
        raw_sid = secret_values[key]
        assert raw_sid not in serialized
        assert _hash_session_id(raw_sid) not in serialized


def test_erase_user_data_dry_run_makes_zero_db_mutations(tmp_path: Path) -> None:
    db_path, db, secret_values = _seed_sample_db(tmp_path)
    before = _snapshot_all_tables(db_path)

    receipt = erase_user_data(db_path, "alice", dry_run=True)
    after = _snapshot_all_tables(db_path)

    assert after == before
    assert receipt["found"] is True
    assert receipt["dry_run"] is True
    assert receipt["status"] == "dry_run"
    assert receipt["summary"]["users_matched"] == 1
    assert receipt["summary"]["sessions_matched"] == 3
    assert receipt["summary"]["active_sessions_matched"] == 1
    assert receipt["summary"]["audit_records_matched"] == 2
    assert receipt["summary"]["upload_records_matched"] == 1
    assert receipt["summary"]["user_deleted"] is False
    assert receipt["summary"]["sessions_deleted"] == 0
    assert receipt["summary"]["audit_records_anonymized"] == 0
    assert receipt["summary"]["upload_records_anonymized"] == 0
    assert receipt["summary"]["telemetry_preserved"] is True

    # Active session is still valid after dry_run.
    assert db.get_active_session(secret_values["alice_active_sid"]) is not None
    db.close()


def test_erase_user_data_transactional_erasure_and_telemetry_preservation(tmp_path: Path) -> None:
    db_path, db, secret_values = _seed_sample_db(tmp_path)
    before = _snapshot_all_tables(db_path)

    receipt = erase_user_data(
        db_path,
        "alice",
        anonymize_audit_as="erased-operator-01",
        dry_run=False,
    )
    json.dumps(receipt)  # Must be JSON-serializable.

    assert receipt["found"] is True
    assert receipt["dry_run"] is False
    assert receipt["status"] == "erased"
    assert receipt["anonymize_audit_as"] == "erased-operator-01"
    assert receipt["summary"]["user_deleted"] is True
    assert receipt["summary"]["sessions_deleted"] == 3
    assert receipt["summary"]["audit_records_anonymized"] == 2
    assert receipt["summary"]["upload_records_anonymized"] == 1
    assert receipt["summary"]["telemetry_preserved"] is True

    # Alice account and sessions are completely removed.
    assert db.get_user("alice") is None
    assert db.get_active_session(secret_values["alice_active_sid"]) is None

    # Bob's account and session are untouched.
    assert db.get_user("bob") is not None
    assert db.get_active_session(secret_values["bob_active_sid"]) is not None

    # Audit log rows for Alice are anonymized (username replaced, IP cleared) while keeping actions/details.
    audit_rows = db.recent_audit(limit=20)
    assert not any(r["username"] == "alice" for r in audit_rows)
    anonymized_audits = [r for r in audit_rows if r["username"] == "erased-operator-01"]
    assert len(anonymized_audits) == 2
    assert all(r["ip"] == "" for r in anonymized_audits)
    assert {r["action"] for r in anonymized_audits} == {"login", "signal_override"}
    assert any(r["detail"] == "north:GREEN:30s" for r in anonymized_audits)

    # Bob's audit log is untouched.
    bob_audits = [r for r in audit_rows if r["username"] == "bob"]
    assert len(bob_audits) == 1
    assert bob_audits[0]["ip"] == "10.0.0.22"

    # Upload records for Alice are anonymized while preserving metrics.
    uploads = db.recent_uploads(limit=20)
    assert not any(r["username"] == "alice" for r in uploads)
    anon_uploads = [r for r in uploads if r["username"] == "erased-operator-01"]
    assert len(anon_uploads) == 1
    assert anon_uploads[0]["frames"] == 120
    assert anon_uploads[0]["detections"] == 45

    # Traffic safety telemetry tables are 100% preserved.
    after = _snapshot_all_tables(db_path)
    assert after["violations"] == before["violations"]
    assert after["signal_events"] == before["signal_events"]
    assert after["lane_metrics"] == before["lane_metrics"]
    db.close()


def test_non_existent_user_handling_export_and_erase(tmp_path: Path) -> None:
    db_path, db, _ = _seed_sample_db(tmp_path)
    try:
        export_bundle = export_user_data(db_path, "ghost-user")
        assert export_bundle["found"] is False
        assert export_bundle["user"] is None
        assert export_bundle["sessions"]["total"] == 0
        assert export_bundle["sessions"]["records"] == []
        assert export_bundle["audit_log"] == []
        assert export_bundle["uploads"] == []

        erase_receipt = erase_user_data(db_path, "ghost-user")
        assert erase_receipt["found"] is False
        assert erase_receipt["status"] == "not_found"
        assert erase_receipt["summary"]["user_deleted"] is False
        assert erase_receipt["summary"]["sessions_deleted"] == 0
        assert erase_receipt["summary"]["audit_records_anonymized"] == 0

        # Orphaned audit entry (e.g. failed login for non-existent user) is still discoverable & erasable.
        db.audit("failed-ghost", None, "login_failed", "", "198.51.100.7")
        orphan_export = export_user_data(db_path, "failed-ghost")
        assert orphan_export["found"] is False
        assert len(orphan_export["audit_log"]) == 1

        orphan_erase = erase_user_data(db_path, "failed-ghost")
        assert orphan_erase["found"] is False
        assert orphan_erase["status"] == "erased"
        assert orphan_erase["summary"]["audit_records_anonymized"] == 1
    finally:
        db.close()


def test_validation_errors(tmp_path: Path) -> None:
    missing_db = tmp_path / "does_not_exist.db"
    with pytest.raises(FileNotFoundError):
        export_user_data(missing_db, "alice")
    with pytest.raises(FileNotFoundError):
        erase_user_data(missing_db, "alice")

    db_path = tmp_path / "empty.db"
    db = Database(db_path)
    db.close()

    with pytest.raises(ValueError):
        export_user_data(db_path, "   ")
    with pytest.raises(ValueError):
        erase_user_data(db_path, "")
    with pytest.raises(ValueError):
        erase_user_data(db_path, "alice", anonymize_audit_as="   ")
    with pytest.raises(ValueError):
        erase_user_data(db_path, "alice", anonymize_audit_as="alice")


def test_cli_export_and_erase(tmp_path: Path) -> None:
    db_path, db, _ = _seed_sample_db(tmp_path)
    db.close()

    export_file = tmp_path / "export.json"
    receipt_file = tmp_path / "receipt.json"

    assert gdpr_cli_main(["export", "--db", str(db_path), "--username", "alice", "--output", str(export_file)]) == 0
    exported = json.loads(export_file.read_text(encoding="utf-8"))
    assert exported["found"] is True
    assert "password_hash" not in export_file.read_text(encoding="utf-8")

    assert (
        gdpr_cli_main(
            [
                "erase",
                "--db",
                str(db_path),
                "--username",
                "alice",
                "--dry-run",
                "--output",
                str(receipt_file),
            ]
        )
        == 0
    )
    receipt = json.loads(receipt_file.read_text(encoding="utf-8"))
    assert receipt["status"] == "dry_run"
    assert receipt["dry_run"] is True


def test_privacy_and_compliance_doc_present_with_required_sections() -> None:
    assert PRIVACY_DOC.is_file(), f"Missing compliance guide at {PRIVACY_DOC}"
    content = PRIVACY_DOC.read_text(encoding="utf-8")

    required_phrases = [
        "Data Inventory",
        "Lawful Basis",
        "Data Minimization",
        "Retention Schedules",
        "Article 15",
        "Article 17",
        "Encryption at Rest and in Transit",
        "DPIA Checklist",
        "export_user_data",
        "erase_user_data",
        "password_hash",
    ]
    for phrase in required_phrases:
        assert phrase in content, f"Expected section/term {phrase!r} in {PRIVACY_DOC}"
