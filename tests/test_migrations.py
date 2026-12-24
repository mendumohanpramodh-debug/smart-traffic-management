from __future__ import annotations

import hashlib
import sqlite3

import pytest

from core.db import Database
from core.migrations import (
    MIGRATIONS,
    ChecksumMismatchError,
    Migration,
    MigrationError,
    MigrationExecutionError,
    MigrationRunner,
    MigrationValidationError,
    compute_checksum,
)


def _list_objects(conn: sqlite3.Connection, obj_type: str) -> set[str]:
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type = ?",
        (obj_type,),
    ).fetchall()
    return {row[0] for row in rows}


def test_migration_dataclass_validation_and_checksum():
    m = Migration(version=1, name="init", sql="CREATE TABLE t (id INTEGER PRIMARY KEY);")
    assert m.version == 1
    assert m.name == "init"
    assert m.checksum == hashlib.sha256(m.sql.encode("utf-8")).hexdigest()
    assert m.checksum == compute_checksum(m.sql)

    with pytest.raises(MigrationValidationError):
        Migration(version=0, name="bad", sql="SELECT 1;")
    with pytest.raises(MigrationValidationError):
        Migration(version=-1, name="bad", sql="SELECT 1;")
    with pytest.raises(MigrationValidationError):
        Migration(version=True, name="bad", sql="SELECT 1;")  # type: ignore[arg-type]
    with pytest.raises(MigrationValidationError):
        Migration(version=1, name="   ", sql="SELECT 1;")
    with pytest.raises(MigrationValidationError):
        Migration(version=1, name="empty_sql", sql="   ")
    with pytest.raises(MigrationValidationError):
        Migration(version=1, name="comment_only", sql="-- just a comment\n/* block */")


def test_registry_validation_rejects_duplicates_and_unsorted():
    m1 = Migration(version=1, name="one", sql="CREATE TABLE a (id INT);")
    m2 = Migration(version=2, name="two", sql="CREATE TABLE b (id INT);")
    m1_dup = Migration(version=1, name="one_dup", sql="CREATE TABLE c (id INT);")

    with pytest.raises(MigrationValidationError):
        MigrationRunner(":memory:", migrations=[m1, m1_dup])
    with pytest.raises(MigrationValidationError):
        MigrationRunner(":memory:", migrations=[m2, m1])
    with pytest.raises(MigrationValidationError):
        MigrationRunner(":memory:", migrations=["not-a-migration"])  # type: ignore[list-item]


def test_fresh_db_migration_file_path(tmp_path):
    db_path = tmp_path / "nested" / "traffic.db"
    runner = MigrationRunner(db_path)

    assert runner.current_version() == 0
    assert runner.applied() == []
    assert runner.pending() == list(MIGRATIONS)
    assert runner.verify_checksums() is True

    applied_now = runner.apply_all()
    assert applied_now == list(MIGRATIONS)
    assert runner.current_version() == MIGRATIONS[-1].version
    assert runner.pending() == []
    assert runner.verify_checksums() is True

    records = runner.applied()
    assert len(records) == len(MIGRATIONS)
    for rec, mig in zip(records, MIGRATIONS):
        assert rec["version"] == mig.version
        assert rec["name"] == mig.name
        assert rec["checksum"] == mig.checksum
        assert rec["applied_at"]  # ISO-8601 UTC timestamp

    conn = sqlite3.connect(db_path)
    try:
        tables = _list_objects(conn, "table")
        indexes = _list_objects(conn, "index")
    finally:
        conn.close()

    expected_tables = {
        "schema_migrations",
        "violations",
        "signal_events",
        "lane_metrics",
        "audit_log",
        "users",
        "uploads",
        "sessions",
    }
    assert expected_tables.issubset(tables)
    assert {
        "idx_lane_metrics_lane_ts",
        "idx_violations_type_ts",
        "idx_violations_lane_ts",
        "idx_signal_events_lane_ts",
        "idx_audit_username_ts",
    }.issubset(indexes)


def test_fresh_db_migration_in_memory_and_external_connection():
    # In-memory runner retains state across calls and closes cleanly as context manager.
    with MigrationRunner(":memory:") as mem_runner:
        assert mem_runner.current_version() == 0
        assert len(mem_runner.apply_all()) == len(MIGRATIONS)
        assert mem_runner.current_version() == MIGRATIONS[-1].version
        assert mem_runner.apply_all() == []

    # External connection is never closed by runner.close() and preserves caller row_factory.
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    runner = MigrationRunner(conn)
    assert len(runner.apply_all()) == len(MIGRATIONS)
    runner.close()
    assert conn.row_factory is sqlite3.Row
    row = conn.execute("SELECT COUNT(*) AS cnt FROM schema_migrations").fetchone()
    assert row["cnt"] == len(MIGRATIONS)
    conn.close()


def test_idempotent_rerun(tmp_path):
    db_path = tmp_path / "idempotent.db"
    runner = MigrationRunner(db_path)

    first = runner.apply_all()
    assert len(first) == len(MIGRATIONS)
    first_applied = runner.applied()

    second = runner.apply_all()
    assert second == []
    assert runner.applied() == first_applied
    assert runner.pending() == []
    assert runner.current_version() == MIGRATIONS[-1].version
    assert runner.verify_checksums() is True


def test_dry_run_does_not_mutate_database(tmp_path):
    db_path = tmp_path / "dry_run.db"
    runner = MigrationRunner(db_path)

    planned = runner.apply_all(dry_run=True)
    assert planned == list(MIGRATIONS)
    assert runner.current_version() == 0
    assert runner.applied() == []
    assert runner.pending() == list(MIGRATIONS)

    # Confirm schema_migrations and core tables were not created during dry_run.
    conn = sqlite3.connect(db_path)
    try:
        assert _list_objects(conn, "table") == set()
    finally:
        conn.close()

    # Partial migration followed by dry_run reports only remaining migrations.
    partial_runner = MigrationRunner(db_path, migrations=MIGRATIONS[:1])
    assert partial_runner.apply_all() == [MIGRATIONS[0]]
    assert runner.current_version() == 1
    assert runner.apply_all(dry_run=True) == list(MIGRATIONS[1:])
    assert runner.current_version() == 1


def test_checksum_drift_detection_modified_sql(tmp_path):
    db_path = tmp_path / "drift.db"
    v1 = Migration(version=1, name="create_items", sql="CREATE TABLE items (id INTEGER PRIMARY KEY);")
    v2 = Migration(version=2, name="add_idx", sql="CREATE INDEX idx_items_id ON items(id);")

    runner1 = MigrationRunner(db_path, migrations=[v1])
    assert runner1.apply_all() == [v1]

    # Mutate v1 SQL in a new runner instance to simulate drift.
    v1_modified = Migration(
        version=1,
        name="create_items",
        sql="CREATE TABLE items (id INTEGER PRIMARY KEY, label TEXT);",
    )
    drifted_runner = MigrationRunner(db_path, migrations=[v1_modified, v2])

    with pytest.raises(ChecksumMismatchError) as exc_info:
        drifted_runner.verify_checksums()
    assert exc_info.value.version == 1
    assert exc_info.value.expected == v1_modified.checksum
    assert exc_info.value.actual == v1.checksum

    # apply_all must refuse to proceed when checksum drift is detected.
    with pytest.raises(ChecksumMismatchError):
        drifted_runner.apply_all()
    assert drifted_runner.current_version() == 1


def test_checksum_drift_detection_tampered_db_and_unknown_version(tmp_path):
    db_path = tmp_path / "tampered.db"
    runner = MigrationRunner(db_path)
    runner.apply_all()

    # Tamper directly with the stored checksum in schema_migrations.
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "UPDATE schema_migrations SET checksum = ? WHERE version = 1",
            ("0" * 64,),
        )
        conn.commit()
    finally:
        conn.close()

    with pytest.raises(ChecksumMismatchError) as exc_info:
        runner.verify_checksums()
    assert exc_info.value.version == 1
    assert exc_info.value.actual == "0" * 64

    # Unknown applied version in schema_migrations also triggers ChecksumMismatchError.
    db_path2 = tmp_path / "unknown_ver.db"
    full_runner = MigrationRunner(db_path2)
    full_runner.apply_all()
    smaller_runner = MigrationRunner(db_path2, migrations=MIGRATIONS[:1])
    with pytest.raises(ChecksumMismatchError) as exc_info2:
        smaller_runner.verify_checksums()
    assert exc_info2.value.version == 2
    assert exc_info2.value.expected is None


def test_transactional_rollback_on_failing_migration_sql(tmp_path):
    db_path = tmp_path / "rollback.db"
    m1 = Migration(
        version=1,
        name="good_migration",
        sql="CREATE TABLE events (id INTEGER PRIMARY KEY, payload TEXT);",
    )
    m2_failing = Migration(
        version=2,
        name="failing_migration",
        sql="""
        CREATE TABLE partial_table (id INTEGER PRIMARY KEY, note TEXT);
        INSERT INTO events (payload) VALUES ('should_be_rolled_back; with semicolon');
        INSERT INTO non_existent_table (x) VALUES (1);
        """,
    )
    m3 = Migration(
        version=3,
        name="never_reached",
        sql="CREATE TABLE unreachable (id INTEGER PRIMARY KEY);",
    )

    runner = MigrationRunner(db_path, migrations=[m1, m2_failing, m3])

    with pytest.raises(MigrationExecutionError) as exc_info:
        runner.apply_all()

    assert isinstance(exc_info.value, MigrationError)
    assert exc_info.value.version == 2
    assert exc_info.value.name == "failing_migration"
    assert isinstance(exc_info.value.original_error, sqlite3.Error)

    # Migration 1 succeeded and persisted; migration 2 was completely rolled back; migration 3 never ran.
    assert runner.current_version() == 1
    assert [entry["version"] for entry in runner.applied()] == [1]
    assert [m.version for m in runner.pending()] == [2, 3]

    conn = sqlite3.connect(db_path)
    try:
        tables = _list_objects(conn, "table")
        assert "events" in tables
        assert "partial_table" not in tables
        assert "unreachable" not in tables
        row_count = conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
        assert row_count == 0
    finally:
        conn.close()


def test_transactional_rollback_on_external_connection_with_trigger_sql():
    conn = sqlite3.connect(":memory:")
    m1 = Migration(
        version=1,
        name="with_trigger",
        sql="""
        CREATE TABLE src (id INTEGER PRIMARY KEY, val TEXT);
        CREATE TABLE log (msg TEXT);
        CREATE TRIGGER trg_src_insert AFTER INSERT ON src
        BEGIN
            INSERT INTO log (msg) VALUES ('inserted:' || NEW.val);
        END;
        INSERT INTO src (val) VALUES ('ok;semi');
        """,
    )
    m2_bad = Migration(
        version=2,
        name="bad_ddl",
        sql="""
        CREATE TABLE temp_should_vanish (id INT);
        THIS IS NOT VALID SQL;
        """,
    )
    runner = MigrationRunner(conn, migrations=[m1, m2_bad])
    with pytest.raises(MigrationExecutionError) as exc_info:
        runner.apply_all()
    assert exc_info.value.version == 2

    assert runner.current_version() == 1
    assert conn.execute("SELECT msg FROM log").fetchall() == [("inserted:ok;semi",)]
    assert "temp_should_vanish" not in _list_objects(conn, "table")
    conn.close()


def test_compatibility_with_core_database_existing_schema(tmp_path):
    db_path = tmp_path / "existing.db"
    db = Database(db_path)
    db.log_violation("RED_LIGHT", lane_id="north", vehicle_class="car", confidence=0.95)
    db.log_lane_metrics({"north": 5, "south": 2}, {"north": "MEDIUM", "south": "LIGHT"})
    db.log_signal_event("north", "GREEN", previous_state="RED", reason="density", duration=12.0)
    db.audit("admin", "admin", "override", "north->GREEN", "127.0.0.1")
    db.close()

    runner = MigrationRunner(db_path)
    applied = runner.apply_all()
    assert applied == list(MIGRATIONS)
    assert runner.current_version() == MIGRATIONS[-1].version
    assert runner.verify_checksums() is True

    # Re-open Database and confirm all existing data & queries work seamlessly.
    db2 = Database(db_path)
    try:
        assert len(db2.recent_violations()) == 1
        assert db2.recent_violations()[0]["type"] == "RED_LIGHT"
        summary = db2.summary(hours=24)
        assert summary["violations"] == 1
        assert summary["signal_changes"] == 1
        assert summary["average_lane_counts"]["north"] == 5.0

        # Verify v2 composite indexes are utilized by SQLite query planner.
        with db2._connect() as conn:
            lane_plan = [
                r["detail"]
                for r in conn.execute(
                    "EXPLAIN QUERY PLAN SELECT ts, vehicle_count FROM lane_metrics "
                    "WHERE lane_id = ? AND ts >= ?",
                    ("north", "2020-01-01T00:00:00+00:00"),
                ).fetchall()
            ]
            viol_plan = [
                r["detail"]
                for r in conn.execute(
                    "EXPLAIN QUERY PLAN SELECT id, ts FROM violations "
                    "WHERE type = ? AND ts >= ?",
                    ("RED_LIGHT", "2020-01-01T00:00:00+00:00"),
                ).fetchall()
            ]
        assert any("idx_lane_metrics_lane_ts" in line for line in lane_plan), lane_plan
        assert any("idx_violations_type_ts" in line for line in viol_plan), viol_plan
    finally:
        db2.close()


def test_compatibility_database_opens_migration_created_db(tmp_path):
    db_path = tmp_path / "migrated_first.db"
    runner = MigrationRunner(db_path)
    assert runner.apply_all() == list(MIGRATIONS)

    db = Database(db_path)
    try:
        assert db.ping() is True
        vid = db.log_violation("WRONG_WAY", lane_id="east")
        assert vid == 1
        db.log_lane_metrics({"east": 7}, {"east": "HIGH"})
        assert db.summary(hours=24)["violations"] == 1
        assert db.summary(hours=24)["average_lane_counts"] == {"east": 7.0}
    finally:
        db.close()

    # Checksums remain valid after Database._init() ran on the migrated DB.
    assert runner.verify_checksums() is True
    assert runner.pending() == []
