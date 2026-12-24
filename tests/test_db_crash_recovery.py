"""SQLite WAL checkpoint, online backup/restore, and corruption-detection tests.

Strictly isolated from video/ML dependencies (stdlib sqlite3, shutil, pathlib +
pytest + core.db.Database only).
"""

from __future__ import annotations

import shutil
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from core.db import Database


CORE_TABLES = ("lane_metrics", "violations", "signal_events", "audit_log")


def _integrity_check(conn: sqlite3.Connection) -> list[str]:
    return [row[0] for row in conn.execute("PRAGMA integrity_check").fetchall()]


def _populate_sample_data(db: Database) -> dict[str, int]:
    """Insert deterministic rows across core telemetry and audit tables."""
    db.log_lane_metrics(
        {"north": 12, "south": 5, "east": 8},
        {"north": "HEAVY", "south": "LIGHT", "east": "MEDIUM"},
    )
    db.log_lane_metrics(
        {"north": 10, "west": 3},
        {"north": "MEDIUM", "west": "LIGHT"},
    )

    db.log_violation(
        "RED_LIGHT",
        lane_id="north",
        vehicle_class="car",
        confidence=0.94,
        bbox=[10, 20, 110, 220],
        details={"track_id": 101},
        snapshot="/tmp/red_light.jpg",
    )
    db.log_violation(
        "FOOTPATH",
        lane_id="east",
        vehicle_class="motorcycle",
        confidence=0.88,
        bbox=[5, 15, 65, 95],
        details={"track_id": 202},
    )

    db.log_signal_event("north", "GREEN", previous_state="RED", reason="density_high", duration=25.0)
    db.log_signal_event("north", "YELLOW", previous_state="GREEN", reason="min_green_elapsed", duration=3.0)
    db.log_signal_event("south", "GREEN", previous_state="RED", reason="round_robin", duration=15.0)

    db.audit("admin", "admin", "login", "initial login", "127.0.0.1")
    db.audit("operator", "operator", "override_signal", "manual green north", "10.0.0.5")

    return {
        "lane_metrics": 5,
        "violations": 2,
        "signal_events": 3,
        "audit_log": 2,
    }


def _assert_corruption_flagged(db_path: Path) -> None:
    """Assert that SQLite reliably detects corruption via DatabaseError or integrity_check."""
    try:
        with closing(sqlite3.connect(db_path)) as conn:
            results = _integrity_check(conn)
    except sqlite3.DatabaseError:
        return

    assert results != ["ok"], f"Expected corruption to be flagged, but integrity_check returned {results!r}"


def test_database_initializes_in_wal_mode_and_passes_integrity_check(tmp_path: Path) -> None:
    db_path = tmp_path / "traffic.db"
    db = Database(db_path)
    try:
        assert db.ping() is True
        with db._connect() as conn:
            journal_mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
            integrity = _integrity_check(conn)
        assert str(journal_mode).lower() == "wal"
        assert integrity == ["ok"]
    finally:
        db.close()


def test_online_backup_preserves_all_tables_and_passes_integrity_check(tmp_path: Path) -> None:
    src_path = tmp_path / "live.db"
    backup_path = tmp_path / "backup.db"

    db = Database(src_path)
    try:
        expected_counts = _populate_sample_data(db)

        # Perform online backup while source Database connection is active.
        with db._connect() as src_conn:
            with closing(sqlite3.connect(backup_path)) as dst_conn:
                src_conn.backup(dst_conn)
    finally:
        db.close()

    assert backup_path.exists()

    restored = Database(backup_path)
    try:
        with restored._connect() as conn:
            assert _integrity_check(conn) == ["ok"]

            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                ).fetchall()
            }
            for table in CORE_TABLES:
                assert table in tables
                count = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                assert count == expected_counts[table], f"Row count mismatch for {table}"

            lane_rows = conn.execute(
                "SELECT lane_id, vehicle_count, density_level FROM lane_metrics ORDER BY id"
            ).fetchall()
            assert [(r["lane_id"], r["vehicle_count"], r["density_level"]) for r in lane_rows] == [
                ("north", 12, "HEAVY"),
                ("south", 5, "LIGHT"),
                ("east", 8, "MEDIUM"),
                ("north", 10, "MEDIUM"),
                ("west", 3, "LIGHT"),
            ]

        violations = restored.recent_violations(limit=10)
        assert [v["type"] for v in violations] == ["FOOTPATH", "RED_LIGHT"]
        assert [v["lane_id"] for v in violations] == ["east", "north"]

        signals = restored.recent_signals(limit=10)
        assert [(s["lane_id"], s["new_state"], s["reason"]) for s in signals] == [
            ("south", "GREEN", "round_robin"),
            ("north", "YELLOW", "min_green_elapsed"),
            ("north", "GREEN", "density_high"),
        ]

        audits = restored.recent_audit(limit=10)
        assert [(a["username"], a["action"]) for a in audits] == [
            ("operator", "override_signal"),
            ("admin", "login"),
        ]

        summary = restored.summary(hours=24)
        assert summary["violations"] == 2
        assert summary["signal_changes"] == 3
        assert summary["violations_by_type"] == {"RED_LIGHT": 1, "FOOTPATH": 1}
        assert summary["average_lane_counts"]["north"] == 11.0
    finally:
        restored.close()


def test_corruption_detection_truncated_file(tmp_path: Path) -> None:
    src_path = tmp_path / "source.db"
    db = Database(src_path)
    try:
        _populate_sample_data(db)
        with db._connect() as conn:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
    finally:
        db.close()

    truncated_path = tmp_path / "truncated.db"
    shutil.copy2(src_path, truncated_path)
    original_size = truncated_path.stat().st_size
    assert original_size > 1024

    # Truncate mid-database so page structure is incomplete.
    with truncated_path.open("r+b") as fh:
        fh.truncate(original_size // 3)

    _assert_corruption_flagged(truncated_path)


def test_corruption_detection_corrupted_header_and_data_page(tmp_path: Path) -> None:
    src_path = tmp_path / "source.db"
    db = Database(src_path)
    try:
        # Write enough rows to guarantee multiple allocated database pages.
        for i in range(60):
            db.log_violation(
                "RED_LIGHT",
                lane_id=f"lane-{i % 4}",
                vehicle_class="car",
                confidence=0.9,
                details={"seq": i, "payload": "x" * 128},
            )
        with db._connect() as conn:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            page_size = conn.execute("PRAGMA page_size").fetchone()[0]
            page_count = conn.execute("PRAGMA page_count").fetchone()[0]
    finally:
        db.close()

    assert page_count >= 3

    # 1. Corrupt the SQLite file header magic bytes.
    bad_header_path = tmp_path / "bad_header.db"
    shutil.copy2(src_path, bad_header_path)
    with bad_header_path.open("r+b") as fh:
        fh.seek(0)
        fh.write(b"NOT_A_VALID_SQLITE_HEADER" * 4)

    _assert_corruption_flagged(bad_header_path)
    with pytest.raises(sqlite3.DatabaseError):
        Database(bad_header_path)

    # 2. Corrupt an interior allocated data page while keeping the header intact.
    bad_page_path = tmp_path / "bad_page.db"
    shutil.copy2(src_path, bad_page_path)
    target_offset = (page_count - 1) * page_size
    with bad_page_path.open("r+b") as fh:
        fh.seek(target_offset)
        fh.write(b"\xff" * min(512, page_size))

    _assert_corruption_flagged(bad_page_path)


def test_wal_checkpoint_truncate_leaves_clean_standalone_copyable_db(tmp_path: Path) -> None:
    src_path = tmp_path / "primary.db"
    wal_path = Path(f"{src_path}-wal")
    standalone_dir = tmp_path / "standalone"
    standalone_dir.mkdir()
    standalone_path = standalone_dir / "primary_copy.db"

    db = Database(src_path)
    try:
        expected_counts = _populate_sample_data(db)

        with db._connect() as conn:
            busy, log_frames, checkpointed_frames = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()

        assert busy == 0
        assert checkpointed_frames == log_frames
        if wal_path.exists():
            assert wal_path.stat().st_size == 0

        # Copy ONLY the main .db file (no -wal or -shm sidecars).
        shutil.copy2(src_path, standalone_path)
    finally:
        db.close()

    assert not Path(f"{standalone_path}-wal").exists()
    assert not Path(f"{standalone_path}-shm").exists()

    copied = Database(standalone_path)
    try:
        with copied._connect() as conn:
            assert _integrity_check(conn) == ["ok"]
            for table, expected in expected_counts.items():
                actual = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                assert actual == expected, f"Standalone copy missing rows in {table}"

        assert len(copied.recent_violations(limit=10)) == expected_counts["violations"]
        assert len(copied.recent_signals(limit=10)) == expected_counts["signal_events"]
        assert len(copied.recent_audit(limit=10)) == expected_counts["audit_log"]
    finally:
        copied.close()
