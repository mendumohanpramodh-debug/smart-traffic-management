"""Comprehensive standalone unit and concurrency test suite for ``core/db.py``."""

from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from core.db import Database, _hash_session_id, utc_now
from core.security import UserStore, hash_password, verify_password


@pytest.fixture
def db(tmp_path: Path) -> Database:
    return Database(tmp_path / "traffic_test.db")


def _iso_ago(*, hours: float = 0.0, minutes: float = 0.0, days: float = 0.0) -> str:
    dt = datetime.now(timezone.utc) - timedelta(days=days, hours=hours, minutes=minutes)
    return dt.isoformat(timespec="seconds")


# ---------------------------------------------------------------------------
# 1. Initialization, WAL journal mode, schema tables/indexes, and ping()
# ---------------------------------------------------------------------------


class TestInitSchemaAndPing:
    def test_creates_nested_parent_directories_and_db_file(self, tmp_path: Path):
        db_path = tmp_path / "nested" / "dir" / "traffic.db"
        assert not db_path.parent.exists()

        db = Database(db_path)

        assert db.path == db_path
        assert db_path.exists()
        assert db.ping() is True

    def test_reinitializing_existing_database_is_idempotent(self, tmp_path: Path):
        db_path = tmp_path / "traffic.db"
        first = Database(db_path)
        first.create_user("alice", "hash-1", "operator")
        first.log_violation("RED_LIGHT", lane_id="north")

        second = Database(db_path)
        assert second.ping() is True
        assert second.get_user("alice")["role"] == "operator"
        assert len(second.recent_violations()) == 1

    def test_wal_journal_mode_and_foreign_keys_enabled(self, db: Database):
        with db._connect() as conn:
            journal_mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
            foreign_keys = conn.execute("PRAGMA foreign_keys").fetchone()[0]

        assert str(journal_mode).lower() == "wal"
        assert foreign_keys == 1

    def test_schema_creates_all_expected_tables_and_indexes(self, db: Database):
        expected_tables = {
            "violations",
            "signal_events",
            "lane_metrics",
            "audit_log",
            "users",
            "uploads",
            "sessions",
        }
        expected_indexes = {
            "idx_violations_ts",
            "idx_signal_events_ts",
            "idx_lane_metrics_ts",
            "idx_audit_ts",
            "idx_sessions_username",
            "idx_sessions_expires_at",
        }

        with db._connect() as conn:
            tables = {
                row["name"]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                ).fetchall()
            }
            indexes = {
                row["name"]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='index' AND name NOT LIKE 'sqlite_%'"
                ).fetchall()
            }

        assert expected_tables.issubset(tables)
        assert expected_indexes.issubset(indexes)

    def test_schema_columns_match_expected_definitions(self, db: Database):
        expected_columns = {
            "violations": {
                "id",
                "ts",
                "camera_id",
                "lane_id",
                "type",
                "vehicle_class",
                "confidence",
                "bbox",
                "details",
                "snapshot",
                "status",
                "reviewed_by",
                "reviewed_at",
                "notes",
            },
            "signal_events": {"id", "ts", "lane_id", "previous_state", "new_state", "reason", "duration"},
            "lane_metrics": {"id", "ts", "lane_id", "vehicle_count", "density_level"},
            "audit_log": {"id", "ts", "username", "role", "action", "detail", "ip"},
            "users": {"id", "username", "password_hash", "role", "active", "created_at"},
            "uploads": {
                "id",
                "ts",
                "filename",
                "original_name",
                "frames",
                "detections",
                "violations",
                "output_path",
                "username",
            },
            "sessions": {"session_id", "username", "created_at", "expires_at", "revoked_at"},
        }

        with db._connect() as conn:
            for table, cols in expected_columns.items():
                actual = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
                assert actual == cols, f"column mismatch for table {table}"

    def test_ping_returns_false_when_database_path_unreadable(self, db: Database, tmp_path: Path):
        assert db.ping() is True
        bad_dir = tmp_path / "directory_not_a_file"
        bad_dir.mkdir()
        db.path = bad_dir
        db.close()

        assert db.ping() is False

    def test_utc_now_returns_second_precision_utc_iso_timestamp(self):
        ts = utc_now()
        parsed = datetime.fromisoformat(ts)
        assert parsed.tzinfo == timezone.utc
        assert parsed.microsecond == 0


# ---------------------------------------------------------------------------
# 2. Users: creation, duplicates, password verification/update, deactivation
# ---------------------------------------------------------------------------


class TestUsersPasswordsAndDeactivation:
    def test_create_get_and_list_users(self, db: Database):
        db.create_user("viewer1", "hash-v")
        db.create_user("op1", "hash-o", role="operator")
        db.create_user("admin1", "hash-a", role="admin")

        viewer = db.get_user("viewer1")
        assert viewer == {
            "username": "viewer1",
            "password_hash": "hash-v",
            "role": "viewer",
            "active": 1,
        }
        assert db.get_user("does-not-exist") is None

        users = db.list_users()
        assert [u["username"] for u in users] == ["viewer1", "op1", "admin1"]
        assert [u["role"] for u in users] == ["viewer", "operator", "admin"]
        assert all(u["active"] == 1 for u in users)
        assert all("created_at" in u for u in users)
        assert all("password_hash" not in u for u in users)

    def test_duplicate_user_is_ignored_and_preserves_original_record(self, db: Database):
        db.create_user("alice", "original-hash", role="viewer")
        db.create_user("alice", "new-hash", role="admin")

        user = db.get_user("alice")
        assert user["password_hash"] == "original-hash"
        assert user["role"] == "viewer"
        assert len(db.list_users()) == 1

    def test_password_verification_and_user_store_authentication(self, db: Database):
        pw_hash = hash_password("S3cur3!Pass")
        db.create_user("operator1", pw_hash, role="operator")

        stored = db.get_user("operator1")
        assert verify_password(stored["password_hash"], "S3cur3!Pass") is True
        assert verify_password(stored["password_hash"], "wrong-pass") is False
        assert verify_password("not-a-valid-hash", "S3cur3!Pass") is False

        store = UserStore(db, bootstrap_user="", bootstrap_password="")
        assert store.authenticate("operator1", "S3cur3!Pass") == {
            "username": "operator1",
            "role": "operator",
        }
        assert store.authenticate("operator1", "wrong-pass") is None
        assert store.authenticate("unknown", "S3cur3!Pass") is None

    def test_password_update_rotates_hash_and_revokes_only_target_sessions(self, db: Database):
        store = UserStore(db, bootstrap_user="admin", bootstrap_password="Initial!Password1")
        db.create_user("bob", hash_password("Bob!Pass1"), role="viewer")

        admin_sid = db.create_session("admin", ttl=3600)
        bob_sid = db.create_session("bob", ttl=3600)
        old_hash = db.get_user("admin")["password_hash"]

        assert store.change_password("ghost", "Anything!1") is False
        assert store.change_password("admin", "Rotated!Password2") is True

        new_hash = db.get_user("admin")["password_hash"]
        assert new_hash != old_hash
        assert store.authenticate("admin", "Initial!Password1") is None
        assert store.authenticate("admin", "Rotated!Password2") == {
            "username": "admin",
            "role": "admin",
        }

        # Active sessions for admin must be revoked; bob's session stays valid.
        assert db.get_active_session(admin_sid) is None
        assert db.get_active_session(bob_sid) is not None

    def test_user_deactivation_blocks_auth_and_revokes_sessions(self, db: Database):
        db.create_user("carol", hash_password("Carol!Pass1"), role="operator")
        db.create_user("dave", hash_password("Dave!Pass1"), role="viewer")
        store = UserStore(db, bootstrap_user="", bootstrap_password="")

        carol_sid = db.create_session("carol", ttl=3600)
        dave_sid = db.create_session("dave", ttl=3600)

        assert db.set_user_active("nonexistent", False) is False
        assert db.set_user_active("carol", False) is True
        assert db.get_user("carol")["active"] == 0
        assert store.authenticate("carol", "Carol!Pass1") is None
        assert db.get_active_session(carol_sid) is None
        assert db.get_active_session(dave_sid) is not None

        # Re-activating restores login ability but does not resurrect revoked sessions.
        assert db.set_user_active("carol", True) is True
        assert db.get_user("carol")["active"] == 1
        assert store.authenticate("carol", "Carol!Pass1") == {
            "username": "carol",
            "role": "operator",
        }
        assert db.get_active_session(carol_sid) is None


# ---------------------------------------------------------------------------
# 3. Sessions: creation, hashing, foreign keys, lookup, revocation, purge
# ---------------------------------------------------------------------------


class TestSessions:
    def test_create_session_hashes_token_and_supports_ttl_types(self, db: Database):
        db.create_user("alice", "hash", role="operator")

        sid_int = db.create_session("alice", ttl=3600)
        sid_float = db.create_session("alice", ttl=1800.5)
        sid_delta = db.create_session("alice", ttl=timedelta(hours=2))

        assert len({sid_int, sid_float, sid_delta}) == 3

        with db._connect() as conn:
            stored_ids = {r["session_id"] for r in conn.execute("SELECT session_id FROM sessions").fetchall()}

        for raw_sid in (sid_int, sid_float, sid_delta):
            assert raw_sid not in stored_ids
            assert _hash_session_id(raw_sid) in stored_ids
            session = db.get_active_session(raw_sid)
            assert session is not None
            assert session["username"] == "alice"
            assert session["role"] == "operator"
            assert session["active"] == 1
            assert session["revoked_at"] is None
            assert session["expires_at"] > session["created_at"]

    def test_session_foreign_key_enforced_and_cascades_on_user_delete(self, db: Database):
        with pytest.raises(sqlite3.IntegrityError):
            db.create_session("missing-user", ttl=3600)

        db.create_user("temp_user", "hash", role="viewer")
        sid = db.create_session("temp_user", ttl=3600)
        assert db.get_active_session(sid) is not None

        with db._connect() as conn:
            conn.execute("DELETE FROM users WHERE username=?", ("temp_user",))

        assert db.get_active_session(sid) is None
        with db._connect() as conn:
            remaining = conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]
        assert remaining == 0

    def test_get_active_session_rejects_invalid_expired_and_revoked(self, db: Database):
        db.create_user("alice", "hash", role="viewer")
        expired_sid = db.create_session("alice", ttl=-5)
        expired_delta_sid = db.create_session("alice", ttl=timedelta(seconds=-30))
        valid_sid = db.create_session("alice", ttl=3600)

        assert db.get_active_session(None) is None
        assert db.get_active_session("") is None
        assert db.get_active_session(12345) is None  # type: ignore[arg-type]
        assert db.get_active_session("nonexistent-token") is None
        assert db.get_active_session(expired_sid) is None
        assert db.get_active_session(expired_delta_sid) is None
        assert db.get_active_session(valid_sid) is not None

        assert db.revoke_session(valid_sid) is True
        assert db.get_active_session(valid_sid) is None

    def test_revoke_session_and_revoke_user_sessions(self, db: Database):
        db.create_user("alice", "hash", role="operator")
        db.create_user("bob", "hash", role="viewer")

        a1 = db.create_session("alice", ttl=3600)
        a2 = db.create_session("alice", ttl=3600)
        a3 = db.create_session("alice", ttl=3600)
        b1 = db.create_session("bob", ttl=3600)

        assert db.revoke_session(None) is False
        assert db.revoke_session("") is False
        assert db.revoke_session(123) is False  # type: ignore[arg-type]
        assert db.revoke_session("missing") is False

        assert db.revoke_session(a1) is True
        assert db.revoke_session(a1) is False  # idempotent
        assert db.get_active_session(a1) is None
        assert db.get_active_session(a2) is not None

        # Only the 2 remaining active sessions for alice should be revoked.
        assert db.revoke_user_sessions("alice") == 2
        assert db.revoke_user_sessions("alice") == 0
        assert db.get_active_session(a2) is None
        assert db.get_active_session(a3) is None
        assert db.get_active_session(b1) is not None

    def test_purge_expired_sessions_only_deletes_expired_rows(self, db: Database):
        db.create_user("alice", "hash", role="viewer")
        active_sid = db.create_session("alice", ttl=3600)
        revoked_unexpired_sid = db.create_session("alice", ttl=3600)
        db.revoke_session(revoked_unexpired_sid)
        db.create_session("alice", ttl=-10)
        db.create_session("alice", ttl=-60)

        removed = db.purge_expired_sessions()
        assert removed == 2
        assert db.purge_expired_sessions() == 0

        # Active and unexpired-revoked rows remain in table; active lookup still works.
        assert db.get_active_session(active_sid) is not None
        with db._connect() as conn:
            total = conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]
        assert total == 2


# ---------------------------------------------------------------------------
# 4. Tables: violations, signal_events, lane_metrics, uploads, audit_log, purge
# ---------------------------------------------------------------------------


class TestDomainTablesAndQueries:
    def test_log_and_query_violations(self, db: Database):
        id1 = db.log_violation(
            "RED_LIGHT",
            lane_id="north",
            vehicle_class="car",
            confidence=0.92,
            bbox=[10, 20, 110, 220],
            details={"track_id": 42, "speed": 31.5},
            snapshot="/tmp/snap1.jpg",
            camera_id="cam-north",
        )
        id2 = db.log_violation("HELMET", lane_id="east", vehicle_class="motorcycle", confidence=0.81)
        id3 = db.log_violation("FOOTPATH")

        assert (id1, id2, id3) == (1, 2, 3)

        # Verify reverse-ID ordering and limit enforcement
        recent_all = db.recent_violations(limit=10)
        assert [r["id"] for r in recent_all] == [3, 2, 1]
        assert recent_all[0]["type"] == "FOOTPATH"
        assert recent_all[0]["lane_id"] is None
        assert recent_all[2]["confidence"] == pytest.approx(0.92)
        assert recent_all[2]["snapshot"] == "/tmp/snap1.jpg"

        limited = db.recent_violations(limit=2)
        assert [r["id"] for r in limited] == [3, 2]

        # Verify JSON serialization and camera_id stored in raw table
        with db._connect() as conn:
            row1 = conn.execute("SELECT * FROM violations WHERE id=?", (id1,)).fetchone()
            row2 = conn.execute("SELECT * FROM violations WHERE id=?", (id2,)).fetchone()

        assert row1["camera_id"] == "cam-north"
        assert json.loads(row1["bbox"]) == [10, 20, 110, 220]
        assert json.loads(row1["details"]) == {"track_id": 42, "speed": 31.5}
        assert row2["camera_id"] == "cam-1"
        assert row2["bbox"] is None
        assert json.loads(row2["details"]) == {}

    def test_log_and_query_signal_events(self, db: Database):
        db.log_signal_event("north", "GREEN", previous_state="RED", reason="high density", duration=25.0)
        db.log_signal_event("north", "YELLOW", previous_state="GREEN", reason="transition", duration=3.0)
        db.log_signal_event("south", "GREEN")

        signals = db.recent_signals(limit=10)
        assert len(signals) == 3
        assert [s["lane_id"] for s in signals] == ["south", "north", "north"]
        assert signals[0]["new_state"] == "GREEN"
        assert signals[0]["previous_state"] is None
        assert signals[0]["reason"] == ""
        assert signals[0]["duration"] is None
        assert signals[2]["previous_state"] == "RED"
        assert signals[2]["duration"] == pytest.approx(25.0)

        assert len(db.recent_signals(limit=1)) == 1

    def test_log_lane_metrics_batch_missing_level_and_empty_noop(self, db: Database):
        # Empty dict should be a safe no-op
        db.log_lane_metrics({}, {})
        with db._connect() as conn:
            assert conn.execute("SELECT COUNT(*) FROM lane_metrics").fetchone()[0] == 0

        db.log_lane_metrics(
            {"north": 12, "south": 3, "east": 0},
            {"north": "HIGH", "south": "LOW"},  # 'east' intentionally omitted
        )
        with db._connect() as conn:
            rows = [
                dict(r)
                for r in conn.execute(
                    "SELECT lane_id, vehicle_count, density_level FROM lane_metrics ORDER BY id"
                ).fetchall()
            ]

        assert rows == [
            {"lane_id": "north", "vehicle_count": 12, "density_level": "HIGH"},
            {"lane_id": "south", "vehicle_count": 3, "density_level": "LOW"},
            {"lane_id": "east", "vehicle_count": 0, "density_level": ""},
        ]

    def test_log_and_query_uploads(self, db: Database):
        u1 = db.log_upload(
            filename="2026_clip1.mp4",
            original_name="clip1.mp4",
            frames=120,
            detections=45,
            violations=2,
            output_path="/tmp/out1.mp4",
            username="operator1",
            extra_ignored_field="should-be-ignored",
        )
        u2 = db.log_upload(
            filename="2026_clip2.mp4",
            original_name="clip2.mp4",
            frames=60,
            detections=10,
            violations=0,
            output_path="/tmp/out2.mp4",
            username="admin",
        )
        assert (u1, u2) == (1, 2)

        uploads = db.recent_uploads(limit=10)
        assert [u["id"] for u in uploads] == [2, 1]
        assert uploads[1]["filename"] == "2026_clip1.mp4"
        assert uploads[1]["original_name"] == "clip1.mp4"
        assert uploads[1]["frames"] == 120
        assert uploads[1]["detections"] == 45
        assert uploads[1]["violations"] == 2
        assert uploads[1]["output_path"] == "/tmp/out1.mp4"
        assert uploads[1]["username"] == "operator1"

        assert len(db.recent_uploads(limit=1)) == 1

    def test_audit_log_write_and_query(self, db: Database):
        db.audit("admin", "admin", "login_success", "ok", "10.0.0.1")
        db.audit(None, None, "api_denied")

        entries = db.recent_audit(limit=10)
        assert len(entries) == 2
        assert entries[0]["username"] is None
        assert entries[0]["role"] is None
        assert entries[0]["action"] == "api_denied"
        assert entries[0]["detail"] == ""
        assert entries[0]["ip"] == ""
        assert entries[1]["username"] == "admin"
        assert entries[1]["ip"] == "10.0.0.1"
        assert len(db.recent_audit(limit=1)) == 1

    def test_purge_older_than_cleans_old_rows_and_expired_sessions_only(self, db: Database):
        db.create_user("alice", "hash", role="viewer")
        old_ts = _iso_ago(days=120)

        # Insert 1 old + 1 fresh row in each purged table
        v_old = db.log_violation("RED_LIGHT", lane_id="north")
        db.log_violation("HELMET", lane_id="south")

        db.log_signal_event("north", "GREEN")
        db.log_signal_event("south", "RED")

        db.log_lane_metrics({"north": 5}, {"north": "LOW"})
        db.log_lane_metrics({"south": 8}, {"south": "MED"})

        db.audit("alice", "viewer", "old_action")
        db.audit("alice", "viewer", "new_action")

        u_old = db.log_upload(filename="old.mp4", original_name="old.mp4")
        db.log_upload(filename="new.mp4", original_name="new.mp4")

        # 1 expired session + 1 active session
        db.create_session("alice", ttl=-15)
        active_sid = db.create_session("alice", ttl=3600)

        with db._connect() as conn:
            conn.execute("UPDATE violations SET ts=? WHERE id=?", (old_ts, v_old))
            conn.execute("UPDATE signal_events SET ts=? WHERE id=1", (old_ts,))
            conn.execute("UPDATE lane_metrics SET ts=? WHERE id=1", (old_ts,))
            conn.execute("UPDATE audit_log SET ts=? WHERE id=1", (old_ts,))
            conn.execute("UPDATE uploads SET ts=? WHERE id=?", (old_ts, u_old))

        removed = db.purge_older_than(days=90)
        # 1 violation + 1 signal_event + 1 lane_metric + 1 audit_log + 1 upload + 1 expired session = 6
        assert removed == 6

        assert len(db.recent_violations()) == 1
        assert db.recent_violations()[0]["type"] == "HELMET"
        assert len(db.recent_signals()) == 1
        assert db.recent_signals()[0]["lane_id"] == "south"
        assert len(db.recent_audit()) == 1
        assert db.recent_audit()[0]["action"] == "new_action"
        assert len(db.recent_uploads()) == 1
        assert db.recent_uploads()[0]["filename"] == "new.mp4"
        assert db.get_active_session(active_sid) is not None
        with db._connect() as conn:
            assert conn.execute("SELECT COUNT(*) FROM lane_metrics").fetchone()[0] == 1


# ---------------------------------------------------------------------------
# 5. summary(hours=...) and violation_count(hours=...) aggregation accuracy
# ---------------------------------------------------------------------------


class TestSummaryAndViolationCount:
    def test_empty_database_summary_and_violation_count(self, db: Database):
        for hours in (1, 6, 24, 168):
            assert db.violation_count(hours=hours) == 0
            assert db.summary(hours=hours) == {
                "window_hours": hours,
                "violations": 0,
                "signal_changes": 0,
                "uploads": 0,
                "violations_by_type": {},
                "average_lane_counts": {},
            }

    def test_summary_accuracy_across_multiple_time_windows(self, db: Database):
        # Bucket A: 30 minutes ago (inside 1h, 6h, 24h, 72h)
        ts_30m = _iso_ago(minutes=30)
        # Bucket B: 3 hours ago (inside 6h, 24h, 72h; outside 1h)
        ts_3h = _iso_ago(hours=3)
        # Bucket C: 12 hours ago (inside 24h, 72h; outside 6h)
        ts_12h = _iso_ago(hours=12)
        # Bucket D: 48 hours ago (inside 72h; outside 24h)
        ts_48h = _iso_ago(hours=48)
        # Bucket E: 100 hours ago (outside 72h)
        ts_100h = _iso_ago(hours=100)

        with db._connect() as conn:
            # Violations
            conn.executemany(
                "INSERT INTO violations (ts, camera_id, lane_id, type) VALUES (?,?,?,?)",
                [
                    (ts_30m, "cam-1", "north", "RED_LIGHT"),
                    (ts_30m, "cam-1", "north", "RED_LIGHT"),
                    (ts_30m, "cam-1", "east", "HELMET"),
                    (ts_3h, "cam-1", "south", "HELMET"),
                    (ts_3h, "cam-1", "south", "HELMET"),
                    (ts_12h, "cam-1", "west", "FOOTPATH"),
                    (ts_48h, "cam-1", "north", "RED_LIGHT"),
                    (ts_100h, "cam-1", "west", "FOOTPATH"),
                ],
            )
            # Signal events
            conn.executemany(
                "INSERT INTO signal_events (ts, lane_id, new_state) VALUES (?,?,?)",
                [
                    (ts_30m, "north", "GREEN"),
                    (ts_3h, "east", "GREEN"),
                    (ts_3h, "south", "GREEN"),
                    (ts_12h, "west", "GREEN"),
                    (ts_48h, "north", "RED"),
                    (ts_100h, "south", "RED"),
                ],
            )
            # Uploads
            conn.executemany(
                "INSERT INTO uploads (ts, filename) VALUES (?,?)",
                [
                    (ts_30m, "a.mp4"),
                    (ts_12h, "b.mp4"),
                    (ts_48h, "c.mp4"),
                    (ts_100h, "d.mp4"),
                ],
            )
            # Lane metrics (chosen to exercise rounding to 2 decimals)
            conn.executemany(
                "INSERT INTO lane_metrics (ts, lane_id, vehicle_count, density_level) VALUES (?,?,?,?)",
                [
                    (ts_30m, "north", 4, "LOW"),
                    (ts_30m, "north", 5, "LOW"),
                    (ts_30m, "north", 5, "LOW"),  # avg in 1h = 14/3 = 4.67
                    (ts_3h, "north", 10, "HIGH"),  # avg in 6h = 24/4 = 6.0
                    (ts_3h, "south", 2, "LOW"),
                    (ts_12h, "south", 5, "MED"),  # avg in 24h = 7/2 = 3.5
                    (ts_48h, "east", 9, "HIGH"),
                    (ts_100h, "north", 100, "HIGH"),  # excluded from 72h
                ],
            )

        db.rebuild_rollups()

        # 1-hour window
        s1 = db.summary(hours=1)
        assert db.violation_count(hours=1) == 3
        assert s1["window_hours"] == 1
        assert s1["violations"] == 3
        assert s1["signal_changes"] == 1
        assert s1["uploads"] == 1
        assert s1["violations_by_type"] == {"RED_LIGHT": 2, "HELMET": 1}
        assert list(s1["violations_by_type"].keys()) == ["RED_LIGHT", "HELMET"]
        assert s1["average_lane_counts"] == {"north": 4.67}

        # 6-hour window
        s6 = db.summary(hours=6)
        assert db.violation_count(hours=6) == 5
        assert s6["violations"] == 5
        assert s6["signal_changes"] == 3
        assert s6["uploads"] == 1
        assert s6["violations_by_type"] == {"HELMET": 3, "RED_LIGHT": 2}
        assert list(s6["violations_by_type"].keys()) == ["HELMET", "RED_LIGHT"]
        assert s6["average_lane_counts"] == {"north": 6.0, "south": 2.0}

        # 24-hour window
        s24 = db.summary(hours=24)
        assert db.violation_count(hours=24) == 6
        assert s24["violations"] == 6
        assert s24["signal_changes"] == 4
        assert s24["uploads"] == 2
        assert s24["violations_by_type"] == {"HELMET": 3, "RED_LIGHT": 2, "FOOTPATH": 1}
        assert s24["average_lane_counts"] == {"north": 6.0, "south": 3.5}

        # 72-hour window
        s72 = db.summary(hours=72)
        assert db.violation_count(hours=72) == 7
        assert s72["violations"] == 7
        assert s72["signal_changes"] == 5
        assert s72["uploads"] == 3
        assert s72["violations_by_type"] == {"RED_LIGHT": 3, "HELMET": 3, "FOOTPATH": 1}
        assert s72["average_lane_counts"] == {"north": 6.0, "south": 3.5, "east": 9.0}


# ---------------------------------------------------------------------------
# 6. Multi-threaded concurrency under WAL mode
# ---------------------------------------------------------------------------


class TestConcurrency:
    def test_four_writers_and_four_readers_no_database_locked_errors(self, tmp_path: Path):
        db = Database(tmp_path / "concurrent.db")
        db.create_user("worker", "hash", role="operator")
        shared_sid = db.create_session("worker", ttl=3600)

        num_writers = 4
        num_readers = 4
        writes_per_thread = 25
        reads_per_thread = 40

        barrier = threading.Barrier(num_writers + num_readers)
        errors: list[tuple[str, BaseException]] = []
        error_lock = threading.Lock()

        def record_error(worker_name: str, exc: BaseException) -> None:
            with error_lock:
                errors.append((worker_name, exc))

        def writer_worker(writer_idx: int) -> None:
            name = f"writer-{writer_idx}"
            try:
                barrier.wait(timeout=10.0)
                for step in range(writes_per_thread):
                    lane = ("north", "east", "south", "west")[(writer_idx + step) % 4]
                    db.log_violation(
                        "RED_LIGHT" if step % 2 == 0 else "HELMET",
                        lane_id=lane,
                        vehicle_class="car",
                        confidence=0.88,
                        bbox=[0, 0, 50, 50],
                        details={"writer": writer_idx, "step": step},
                    )
                    db.log_signal_event(
                        lane,
                        "GREEN",
                        previous_state="RED",
                        reason=f"{name}-{step}",
                        duration=10.0,
                    )
                    db.log_lane_metrics(
                        {lane: step + 1, "north": writer_idx + 1},
                        {lane: "MED", "north": "LOW"},
                    )
                    db.log_upload(
                        filename=f"{name}_{step}.mp4",
                        original_name=f"clip_{step}.mp4",
                        frames=10,
                        detections=2,
                        violations=1,
                        output_path=f"/tmp/{name}_{step}.mp4",
                        username="worker",
                    )
                    db.audit("worker", "operator", "write_step", f"{name}:{step}", "127.0.0.1")
                    temp_sid = db.create_session("worker", ttl=600)
                    assert db.revoke_session(temp_sid) is True
            except BaseException as exc:  # pragma: no cover
                record_error(name, exc)

        def reader_worker(reader_idx: int) -> None:
            name = f"reader-{reader_idx}"
            try:
                barrier.wait(timeout=10.0)
                for _ in range(reads_per_thread):
                    assert db.ping() is True
                    violations = db.recent_violations(limit=20)
                    signals = db.recent_signals(limit=20)
                    uploads = db.recent_uploads(limit=10)
                    audits = db.recent_audit(limit=10)
                    summary = db.summary(hours=24)
                    count = db.violation_count(hours=24)
                    users = db.list_users()
                    active = db.get_active_session(shared_sid)

                    assert isinstance(violations, list)
                    assert isinstance(signals, list)
                    assert isinstance(uploads, list)
                    assert isinstance(audits, list)
                    assert summary["window_hours"] == 24
                    assert count >= 0
                    assert len(users) == 1
                    assert active is not None and active["username"] == "worker"
            except BaseException as exc:  # pragma: no cover
                record_error(name, exc)

        threads = [
            *(threading.Thread(target=writer_worker, args=(i,), name=f"writer-{i}") for i in range(num_writers)),
            *(threading.Thread(target=reader_worker, args=(i,), name=f"reader-{i}") for i in range(num_readers)),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60.0)
            assert not thread.is_alive(), f"thread {thread.name} timed out"

        assert not errors, f"Concurrent DB errors occurred: {errors}"

        expected_total = num_writers * writes_per_thread
        assert db.violation_count(hours=24) == expected_total
        summary = db.summary(hours=24)
        assert summary["violations"] == expected_total
        assert summary["signal_changes"] == expected_total
        assert summary["uploads"] == expected_total

        with db._connect() as conn:
            audit_count = conn.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0]
            metrics_count = conn.execute("SELECT COUNT(*) FROM lane_metrics").fetchone()[0]
            active_sessions = conn.execute(
                "SELECT COUNT(*) FROM sessions WHERE revoked_at IS NULL"
            ).fetchone()[0]

        assert audit_count == expected_total
        # Each write inserts 1 or 2 lane_metrics rows (1 when lane == 'north', 2 otherwise)
        assert metrics_count >= expected_total
        assert active_sessions == 1

    def test_concurrent_access_across_separate_database_instances(self, tmp_path: Path):
        db_path = tmp_path / "shared_instances.db"
        Database(db_path)

        num_writers = 4
        num_readers = 4
        iterations = 15
        barrier = threading.Barrier(num_writers + num_readers)
        errors: list[BaseException] = []
        error_lock = threading.Lock()

        def writer(idx: int) -> None:
            local_db = Database(db_path)
            try:
                barrier.wait(timeout=10.0)
                for step in range(iterations):
                    local_db.log_violation("RED_LIGHT", lane_id=f"lane-{idx}", confidence=0.9)
                    local_db.log_lane_metrics({f"lane-{idx}": step + 1}, {f"lane-{idx}": "LOW"})
            except BaseException as exc:  # pragma: no cover
                with error_lock:
                    errors.append(exc)

        def reader() -> None:
            local_db = Database(db_path)
            try:
                barrier.wait(timeout=10.0)
                for _ in range(iterations * 2):
                    assert local_db.ping() is True
                    _ = local_db.recent_violations(limit=10)
                    _ = local_db.summary(hours=24)
            except BaseException as exc:  # pragma: no cover
                with error_lock:
                    errors.append(exc)

        threads = [
            *(threading.Thread(target=writer, args=(i,)) for i in range(num_writers)),
            *(threading.Thread(target=reader) for _ in range(num_readers)),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=60.0)
            assert not t.is_alive()

        assert not errors, f"Errors across separate Database instances: {errors}"
        verifier = Database(db_path)
        assert verifier.violation_count(hours=24) == num_writers * iterations
