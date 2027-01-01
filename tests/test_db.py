from __future__ import annotations

import os
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone

import core.db as db_mod
from core.db import Database
from core.security import UserStore, hash_password


def test_schema_and_ping(tmp_path):
    db = Database(tmp_path / "traffic.db")
    assert db.ping()
    assert db.recent_violations() == []
    assert db.list_users() == []


def test_violation_signal_metrics_audit_and_uploads(tmp_path):
    db = Database(tmp_path / "traffic.db")
    violation_id = db.log_violation(
        "RED_LIGHT",
        lane_id="north",
        vehicle_class="car",
        confidence=0.91,
        bbox=[1, 2, 3, 4],
        details={"track_id": 7},
        snapshot="/tmp/snap.jpg",
    )
    assert violation_id == 1
    db.log_signal_event("north", "GREEN", previous_state="RED", reason="test", duration=8)
    db.log_lane_metrics({"north": 4, "south": 0}, {"north": "LIGHT", "south": "CLEAR"})
    db.audit("admin", "admin", "login", "ok", "127.0.0.1")
    upload_id = db.log_upload(
        filename="clip.mp4",
        original_name="clip.mp4",
        frames=10,
        detections=3,
        violations=0,
        output_path="/tmp/out.mp4",
        username="admin",
    )
    assert upload_id == 1

    violations = db.recent_violations()
    assert violations[0]["type"] == "RED_LIGHT"
    assert violations[0]["lane_id"] == "north"

    signals = db.recent_signals()
    assert signals[0]["new_state"] == "GREEN"

    assert db.recent_audit()[0]["action"] == "login"
    assert db.recent_uploads()[0]["original_name"] == "clip.mp4"

    summary = db.summary(hours=24)
    assert summary["violations"] == 1
    assert summary["signal_changes"] == 1
    assert summary["uploads"] == 1
    assert summary["violations_by_type"] == {"RED_LIGHT": 1}
    assert summary["average_lane_counts"]["north"] == 4.0


def test_users_and_deactivation(tmp_path):
    db = Database(tmp_path / "traffic.db")
    db.create_user("alice", "hash", "viewer")
    db.create_user("alice", "other-hash", "admin")  # ignored duplicate
    user = db.get_user("alice")
    assert user["role"] == "viewer"
    assert db.set_user_active("alice", False)
    assert db.get_user("alice")["active"] == 0
    assert not db.set_user_active("nobody", False)
    assert [u["username"] for u in db.list_users()] == ["alice"]


def test_purge_removes_only_old_rows(tmp_path):
    db = Database(tmp_path / "traffic.db")
    db.log_violation("FOOTPATH", lane_id="west")
    # Backdate the row so the purge has something to remove.
    with db._connect() as conn:
        old = "2000-01-01T00:00:00+00:00"
        conn.execute("UPDATE violations SET ts=?", (old,))
    assert db.purge_older_than(days=30) == 1
    assert db.recent_violations() == []


def test_writes_are_visible_from_a_second_connection(tmp_path):
    path = tmp_path / "traffic.db"
    writer = Database(path)
    writer.log_violation("RED_LIGHT", lane_id="east")
    reader = Database(path)
    assert len(reader.recent_violations()) == 1
    started = time.monotonic()
    assert reader.ping()
    assert time.monotonic() - started < 1.0
    writer.close()
    reader.close()


def test_connect_does_not_leak_file_descriptors(tmp_path):
    db = Database(tmp_path / "traffic.db")
    # Warm the thread-local connection once before measuring.
    with db._connect() as conn:
        conn.execute("SELECT 1").fetchone()

    if os.path.isdir("/proc/self/fd"):
        before = len(os.listdir("/proc/self/fd"))
        for _ in range(50):
            with db._connect() as conn:
                conn.execute("SELECT 1").fetchone()
        after = len(os.listdir("/proc/self/fd"))
        assert after <= before

    db.close()
    # Connection can be cleanly re-established after close().
    assert db.ping()
    db.close()


def test_summary_queries_use_covering_indexes(tmp_path):
    db = Database(tmp_path / "traffic.db")
    since = "2020-01-01T00:00:00+00:00"
    with db._connect() as conn:
        uploads_plan = [
            r["detail"]
            for r in conn.execute(
                "EXPLAIN QUERY PLAN SELECT COUNT(*) FROM uploads WHERE ts>=?",
                (since,),
            ).fetchall()
        ]
        violations_plan = [
            r["detail"]
            for r in conn.execute(
                "EXPLAIN QUERY PLAN SELECT type, COUNT(*) AS n FROM violations "
                "WHERE ts>=? GROUP BY type ORDER BY n DESC",
                (since,),
            ).fetchall()
        ]
        lane_metrics_plan = [
            r["detail"]
            for r in conn.execute(
                "EXPLAIN QUERY PLAN SELECT lane_id, AVG(vehicle_count) AS avg_count "
                "FROM lane_metrics WHERE ts>=? GROUP BY lane_id",
                (since,),
            ).fetchall()
        ]

    assert any("SEARCH uploads USING COVERING INDEX idx_uploads_ts" in line for line in uploads_plan), uploads_plan
    assert not any(line.startswith("SCAN uploads") for line in uploads_plan), uploads_plan
    assert any(
        "SEARCH violations USING COVERING INDEX idx_violations_ts_type" in line for line in violations_plan
    ), violations_plan
    assert any(
        "SEARCH lane_metrics USING COVERING INDEX idx_lane_metrics_ts_lane_count" in line for line in lane_metrics_plan
    ), lane_metrics_plan
    db.close()


def test_summary_cache_copy_isolation_and_write_invalidation(tmp_path):
    db = Database(tmp_path / "traffic.db")

    s0 = db.summary(24)
    assert s0 == {
        "window_hours": 24,
        "violations": 0,
        "signal_changes": 0,
        "uploads": 0,
        "violations_by_type": {},
        "average_lane_counts": {},
    }

    # Mutating the returned summary must not corrupt cached state.
    s0["violations"] = 999
    s0["violations_by_type"]["TAMPERED"] = 42
    s0["average_lane_counts"]["north"] = 123.45
    assert db.summary(24)["violations"] == 0
    assert db.summary(24)["violations_by_type"] == {}
    assert db.summary(24)["average_lane_counts"] == {}

    # Each write method must immediately invalidate the cache.
    db.log_violation("RED_LIGHT", lane_id="north")
    s1 = db.summary(24)
    assert s1["violations"] == 1
    assert s1["violations_by_type"] == {"RED_LIGHT": 1}

    db.log_signal_event("north", "GREEN", previous_state="RED", reason="test", duration=5)
    assert db.summary(24)["signal_changes"] == 1

    db.log_lane_metrics({"north": 6, "south": 2}, {"north": "MEDIUM", "south": "LIGHT"})
    assert db.summary(24)["average_lane_counts"] == {"north": 6.0, "south": 2.0}

    db.log_upload(
        filename="a.mp4",
        original_name="a.mp4",
        frames=5,
        detections=1,
        violations=0,
        output_path="/tmp/a.mp4",
        username="admin",
    )
    assert db.summary(24)["uploads"] == 1

    # Cache keys are isolated by window_hours.
    assert db.summary(1)["window_hours"] == 1
    assert db.summary(24)["window_hours"] == 24

    # purge_older_than must invalidate the cache as well.
    with db._connect() as conn:
        conn.execute("UPDATE violations SET ts=?", ("2000-01-01T00:00:00+00:00",))
    # Cache still holds the pre-backdate count until purge invalidates it.
    assert db.summary(24)["violations"] == 1
    assert db.purge_older_than(days=30) == 1
    assert db.summary(24)["violations"] == 0
    assert db.summary(24)["violations_by_type"] == {}
    db.close()


def test_summary_cache_ttl_expires(tmp_path):
    path = tmp_path / "traffic.db"
    reader = Database(path, summary_cache_ttl=0.05)
    writer = Database(path)

    assert reader.summary(24)["violations"] == 0
    writer.log_violation("FOOTPATH", lane_id="west")
    # Within TTL, reader still returns cached value; after TTL it refreshes.
    assert reader.summary(24)["violations"] == 0
    time.sleep(0.08)
    assert reader.summary(24)["violations"] == 1
    reader.close()
    writer.close()


def test_concurrent_summary_metrics_and_password_changes(tmp_path):
    db = Database(tmp_path / "traffic.db")
    store = UserStore(db, bootstrap_user="admin", bootstrap_password="InitialPassword!1")
    db.create_user("operator", hash_password("OpPass!1"), "operator")

    errors: list[BaseException] = []
    barrier = threading.Barrier(6)

    def run_summaries():
        try:
            barrier.wait()
            for _ in range(30):
                s = db.summary(24)
                assert s["window_hours"] == 24
                assert isinstance(s["violations_by_type"], dict)
                assert isinstance(s["average_lane_counts"], dict)
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    def run_metrics():
        try:
            barrier.wait()
            for i in range(25):
                db.log_lane_metrics({"north": i % 10, "south": (i + 3) % 10}, {"north": "LIGHT", "south": "LIGHT"})
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    def run_password_changes():
        try:
            barrier.wait()
            for i in range(10):
                assert store.change_password("operator", f"NewPass!{i}")
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    threads = [
        threading.Thread(target=run_summaries),
        threading.Thread(target=run_summaries),
        threading.Thread(target=run_metrics),
        threading.Thread(target=run_metrics),
        threading.Thread(target=run_password_changes),
        threading.Thread(target=run_password_changes),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
        assert not t.is_alive()

    assert errors == []
    final_summary = db.summary(24)
    assert "north" in final_summary["average_lane_counts"]
    assert "south" in final_summary["average_lane_counts"]
    db.close()


def test_violation_count_filters_by_window(tmp_path):
    db = Database(tmp_path / "traffic.db")
    db.log_violation("RED_LIGHT", lane_id="north")
    old_id = db.log_violation("FOOTPATH", lane_id="west")
    with db._connect() as conn:
        conn.execute("UPDATE violations SET ts=? WHERE id=?", ("2000-01-01T00:00:00+00:00", old_id))
    assert db.violation_count(hours=24) == 1
    assert db.violation_count(hours=24) == db.summary(hours=24)["violations"]


def test_session_lifecycle_revocation_and_purge(tmp_path):
    db = Database(tmp_path / "traffic.db")
    db.create_user("alice", "hash", "operator")
    db.create_user("bob", "hash", "viewer")

    sid1 = db.create_session("alice", ttl=3600)
    sid2 = db.create_session("alice", ttl=3600)
    bob_sid = db.create_session("bob", ttl=3600)
    expired_sid = db.create_session("alice", ttl=-10)

    # Raw session ID is hashed before storage
    with db._connect() as conn:
        stored_ids = {r["session_id"] for r in conn.execute("SELECT session_id FROM sessions").fetchall()}
    assert sid1 not in stored_ids
    assert sid2 not in stored_ids

    active = db.get_active_session(sid1)
    assert active is not None
    assert active["username"] == "alice"
    assert active["role"] == "operator"
    assert db.get_active_session(expired_sid) is None
    assert db.get_active_session("nonexistent") is None
    assert db.get_active_session(None) is None

    # Revoking one session leaves other sessions untouched
    assert db.revoke_session(sid1) is True
    assert db.revoke_session(sid1) is False
    assert db.get_active_session(sid1) is None
    assert db.get_active_session(sid2) is not None
    assert db.get_active_session(bob_sid) is not None

    # Deactivating a user revokes all their active sessions in the same transaction
    assert db.set_user_active("alice", False) is True
    assert db.get_active_session(sid2) is None
    # Re-activating does not resurrect previously revoked sessions
    assert db.set_user_active("alice", True) is True
    assert db.get_active_session(sid2) is None
    # Bob's session is unaffected
    assert db.get_active_session(bob_sid) is not None

    # Revoking all sessions for a user
    sid3 = db.create_session("alice", ttl=3600)
    sid4 = db.create_session("alice", ttl=3600)
    assert db.revoke_user_sessions("alice") == 2
    assert db.get_active_session(sid3) is None
    assert db.get_active_session(sid4) is None

    # Purging expired sessions removes expired rows only
    assert db.purge_expired_sessions() == 1
    assert db.get_active_session(bob_sid) is not None

    # purge_older_than also purges expired sessions
    db.create_session("bob", ttl=-5)
    assert db.purge_older_than(days=30) == 1
    assert db.get_active_session(bob_sid) is not None


def test_wal_and_synchronous_normal_pragmas(tmp_path):
    db = Database(tmp_path / "traffic.db")
    with db._connect() as conn:
        journal_mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        synchronous = conn.execute("PRAGMA synchronous").fetchone()[0]
    assert str(journal_mode).lower() == "wal"
    # SQLite PRAGMA synchronous: 0=OFF, 1=NORMAL, 2=FULL, 3=EXTRA
    assert int(synchronous) == 1

    # New connections on other threads also get synchronous=NORMAL.
    thread_results: list[tuple[str, int]] = []

    def check_in_thread():
        with db._connect() as conn:
            jm = str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
            sync = int(conn.execute("PRAGMA synchronous").fetchone()[0])
            thread_results.append((jm, sync))

    t = threading.Thread(target=check_in_thread)
    t.start()
    t.join(timeout=5.0)
    assert thread_results == [("wal", 1)]
    db.close()


def test_log_frame_batch_single_transaction_and_single_cache_invalidation(tmp_path, monkeypatch):
    db = Database(tmp_path / "traffic.db")
    connect_calls = 0
    invalidate_calls = 0

    orig_connect = db._connect
    orig_invalidate = db._invalidate_summary_cache

    def counting_connect():
        nonlocal connect_calls
        connect_calls += 1
        return orig_connect()

    def counting_invalidate():
        nonlocal invalidate_calls
        invalidate_calls += 1
        return orig_invalidate()

    monkeypatch.setattr(db, "_connect", counting_connect)
    monkeypatch.setattr(db, "_invalidate_summary_cache", counting_invalidate)

    # Empty batch should be a no-op (zero transactions, zero cache invalidations).
    db.log_frame_batch()
    assert connect_calls == 0
    assert invalidate_calls == 0

    # Combined frame: 4 signal events, 3 violations, 4 lane metrics -> 1 transaction, 1 invalidation.
    db.log_frame_batch(
        signal_events=[
            ("north", "GREEN", "YELLOW", "cycle", 3.0),
            ("north", "YELLOW", "RED", "cycle", 2.0),
            ("east", "RED", "GREEN", "cycle", 12.0),
            ("south", "RED", "RED", "hold", None),
        ],
        violations=[
            {
                "type": "RED_LIGHT",
                "lane_id": "north",
                "vehicle_class": "car",
                "confidence": 0.91,
                "bbox": [1, 2, 3, 4],
                "details": {"track_id": 1},
                "snapshot": "/tmp/v1.jpg",
            },
            {
                "type": "RED_LIGHT",
                "lane_id": "south",
                "vehicle_class": "truck",
                "confidence": 0.87,
                "bbox": [5, 6, 7, 8],
                "details": {"track_id": 2},
                "snapshot": "/tmp/v2.jpg",
            },
            {
                "type": "FOOTPATH",
                "lane_id": "sidewalk",
                "vehicle_class": "motorcycle",
                "confidence": 0.82,
                "bbox": [9, 10, 11, 12],
                "details": {"track_id": 3},
                "snapshot": "/tmp/v3.jpg",
            },
        ],
        lane_counts={"north": 4, "east": 6, "south": 2, "west": 8},
        density_levels={"north": "LIGHT", "east": "LIGHT", "south": "CLEAR", "west": "LIGHT"},
    )
    assert connect_calls == 1
    assert invalidate_calls == 1

    # Restore helpers before reading back
    monkeypatch.undo()
    assert len(db.recent_signals(10)) == 4
    assert len(db.recent_violations(10)) == 3
    summary = db.summary(24)
    assert summary["signal_changes"] == 4
    assert summary["violations"] == 3
    assert summary["violations_by_type"] == {"RED_LIGHT": 2, "FOOTPATH": 1}
    assert summary["average_lane_counts"] == {"east": 6.0, "north": 4.0, "south": 2.0, "west": 8.0}
    db.close()


def _raw_summary(conn: sqlite3.Connection, since: str, hours: int) -> dict:
    signals = conn.execute("SELECT COUNT(*) FROM signal_events WHERE ts>=?", (since,)).fetchone()[0]
    uploads = conn.execute("SELECT COUNT(*) FROM uploads WHERE ts>=?", (since,)).fetchone()[0]
    by_type = conn.execute(
        "SELECT type, COUNT(*) AS n FROM violations WHERE ts>=? GROUP BY type ORDER BY n DESC, type ASC",
        (since,),
    ).fetchall()
    by_lane = conn.execute(
        "SELECT lane_id, AVG(vehicle_count) AS avg_count FROM lane_metrics WHERE ts>=? GROUP BY lane_id",
        (since,),
    ).fetchall()
    violations_by_type = {r[0]: r[1] for r in by_type}
    return {
        "window_hours": hours,
        "violations": sum(violations_by_type.values()),
        "signal_changes": signals,
        "uploads": uploads,
        "violations_by_type": violations_by_type,
        "average_lane_counts": {r[0]: round(r[1] or 0, 2) for r in by_lane},
    }


def _patch_now(monkeypatch, fixed_now: datetime) -> None:
    class _FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed_now if tz is not None else fixed_now.replace(tzinfo=None)

    monkeypatch.setattr(db_mod, "datetime", _FixedDatetime)


def test_hourly_rollup_summary_parity_across_boundaries(tmp_path, monkeypatch):
    db = Database(tmp_path / "traffic.db", summary_cache_ttl=0.0)

    # Empty tables
    assert db.summary(24) == {
        "window_hours": 24,
        "violations": 0,
        "signal_changes": 0,
        "uploads": 0,
        "violations_by_type": {},
        "average_lane_counts": {},
    }

    # Populate across multiple hours around both partial and exact boundaries.
    base_now = datetime(2026, 6, 15, 14, 30, 0, tzinfo=timezone.utc)
    samples = [
        # Strictly outside 24h window (25h ago)
        (base_now - timedelta(hours=25), "FOOTPATH", {"north": 10, "south": 20}),
        # Inside oldest partial hour of 24h window, BEFORE since (14:15 vs since 14:30)
        (datetime(2026, 6, 14, 14, 15, 0, tzinfo=timezone.utc), "RED_LIGHT", {"north": 3, "south": 9}),
        # Exactly ON since boundary (14:30:00)
        (datetime(2026, 6, 14, 14, 30, 0, tzinfo=timezone.utc), "RED_LIGHT", {"north": 5, "south": 1}),
        # Inside oldest partial hour, AFTER since (14:45:00)
        (datetime(2026, 6, 14, 14, 45, 0, tzinfo=timezone.utc), "WRONG_WAY", {"north": 7, "south": 3}),
        # Complete full hours inside window
        (datetime(2026, 6, 14, 15, 0, 0, tzinfo=timezone.utc), "RED_LIGHT", {"north": 4, "south": 6}),
        (datetime(2026, 6, 15, 2, 10, 5, tzinfo=timezone.utc), "FOOTPATH", {"north": 8, "east": 12}),
        # Current hour
        (datetime(2026, 6, 15, 14, 20, 0, tzinfo=timezone.utc), "RED_LIGHT", {"north": 2, "south": 4}),
    ]
    for ts_dt, vtype, lane_counts in samples:
        _patch_now(monkeypatch, ts_dt)
        db.log_violation(vtype, lane_id="north")
        db.log_signal_event("north", "GREEN", previous_state="RED")
        db.log_lane_metrics(lane_counts, {k: "MEDIUM" for k in lane_counts})
        db.log_upload(filename="clip.mp4", original_name="clip.mp4", frames=1, detections=1, violations=0)

    # Check partial-hour boundary (now = 14:30:00 -> since = previous day 14:30:00)
    _patch_now(monkeypatch, base_now)
    with db._connect() as conn:
        for hours in (1, 12, 24, 48):
            since = (base_now - timedelta(hours=hours)).isoformat(timespec="seconds")
            assert db.summary(hours) == _raw_summary(conn, since, hours)

    # Check exact hour boundary (now = 15:00:00 -> since = previous day 15:00:00)
    exact_now = datetime(2026, 6, 15, 15, 0, 0, tzinfo=timezone.utc)
    _patch_now(monkeypatch, exact_now)
    with db._connect() as conn:
        for hours in (1, 24, 48):
            since = (exact_now - timedelta(hours=hours)).isoformat(timespec="seconds")
            assert db.summary(hours) == _raw_summary(conn, since, hours)

    db.close()


def test_startup_backfill_upgrades_existing_db_idempotently(tmp_path, monkeypatch):
    db_path = tmp_path / "legacy.db"
    # Create a legacy database without rollup tables and seed raw rows.
    raw_conn = sqlite3.connect(db_path)
    raw_conn.executescript(
        """
        CREATE TABLE violations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts TEXT NOT NULL, camera_id TEXT, lane_id TEXT, type TEXT NOT NULL,
            vehicle_class TEXT, confidence REAL, bbox TEXT, details TEXT, snapshot TEXT
        );
        CREATE TABLE signal_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts TEXT NOT NULL, lane_id TEXT NOT NULL, previous_state TEXT,
            new_state TEXT NOT NULL, reason TEXT, duration REAL
        );
        CREATE TABLE lane_metrics (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts TEXT NOT NULL, lane_id TEXT NOT NULL, vehicle_count INTEGER NOT NULL,
            density_level TEXT
        );
        CREATE TABLE uploads (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts TEXT NOT NULL, filename TEXT NOT NULL, original_name TEXT,
            frames INTEGER, detections INTEGER, violations INTEGER, output_path TEXT, username TEXT
        );
        """
    )
    fixed_now = datetime(2026, 6, 15, 12, 25, 0, tzinfo=timezone.utc)
    timestamps = [
        (fixed_now - timedelta(hours=30)).isoformat(timespec="seconds"),
        (fixed_now - timedelta(hours=10)).isoformat(timespec="seconds"),
        (fixed_now - timedelta(hours=2)).isoformat(timespec="seconds"),
        (fixed_now - timedelta(minutes=5)).isoformat(timespec="seconds"),
    ]
    for idx, ts in enumerate(timestamps):
        raw_conn.execute("INSERT INTO violations (ts, type) VALUES (?, ?)", (ts, "RED_LIGHT" if idx % 2 == 0 else "FOOTPATH"))
        raw_conn.execute("INSERT INTO signal_events (ts, lane_id, new_state) VALUES (?, 'north', 'GREEN')", (ts,))
        raw_conn.execute("INSERT INTO lane_metrics (ts, lane_id, vehicle_count) VALUES (?, 'north', ?)", (ts, idx * 3 + 1))
        raw_conn.execute("INSERT INTO uploads (ts, filename) VALUES (?, ?)", (ts, f"u{idx}.mp4"))
    raw_conn.commit()
    raw_conn.close()

    _patch_now(monkeypatch, fixed_now)

    # First open upgrades schema and backfills rollups.
    db1 = Database(db_path, summary_cache_ttl=0.0)
    with db1._connect() as conn:
        for hours in (24, 48):
            since = (fixed_now - timedelta(hours=hours)).isoformat(timespec="seconds")
            assert db1.summary(hours) == _raw_summary(conn, since, hours)
    db1.close()

    # Second open must be idempotent (no double-counting).
    db2 = Database(db_path, summary_cache_ttl=0.0)
    with db2._connect() as conn:
        for hours in (24, 48):
            since = (fixed_now - timedelta(hours=hours)).isoformat(timespec="seconds")
            assert db2.summary(hours) == _raw_summary(conn, since, hours)
    db2.close()


def test_purge_reconciles_expired_and_cutoff_hour_rollups(tmp_path, monkeypatch):
    db = Database(tmp_path / "traffic.db", summary_cache_ttl=0.0)
    fixed_now = datetime(2026, 6, 15, 10, 30, 0, tzinfo=timezone.utc)
    # With days=2, cutoff is 2026-06-13T10:30:00+00:00, cutoff_hour is 10:00:00.
    points = [
        # Strictly before cutoff_hour -> should be fully purged
        (datetime(2026, 6, 13, 9, 15, 0, tzinfo=timezone.utc), "FOOTPATH", 10),
        # Inside cutoff_hour, before cutoff -> should be purged, bucket reconciled
        (datetime(2026, 6, 13, 10, 10, 0, tzinfo=timezone.utc), "RED_LIGHT", 20),
        # Inside cutoff_hour, at/after cutoff -> must remain in reconciled bucket
        (datetime(2026, 6, 13, 10, 45, 0, tzinfo=timezone.utc), "RED_LIGHT", 4),
        # Recent -> must remain
        (datetime(2026, 6, 15, 9, 0, 0, tzinfo=timezone.utc), "WRONG_WAY", 8),
    ]
    for ts_dt, vtype, count in points:
        _patch_now(monkeypatch, ts_dt)
        db.log_violation(vtype, lane_id="north")
        db.log_signal_event("north", "GREEN", previous_state="RED")
        db.log_lane_metrics({"north": count}, {"north": "MEDIUM"})
        db.log_upload(filename="clip.mp4", original_name="clip.mp4", frames=1, detections=1, violations=0)

    _patch_now(monkeypatch, fixed_now)
    # 2 expired timestamps * 4 tables (violations, signal_events, lane_metrics, uploads) = 8 deleted raw rows
    removed = db.purge_older_than(days=2)
    assert removed == 8

    with db._connect() as conn:
        # Expired bucket 09:00 must be gone
        assert conn.execute(
            "SELECT COUNT(*) FROM hourly_violations WHERE hour_ts < '2026-06-13T10:00:00+00:00'"
        ).fetchone()[0] == 0
        assert conn.execute(
            "SELECT COUNT(*) FROM hourly_uploads WHERE hour_ts < '2026-06-13T10:00:00+00:00'"
        ).fetchone()[0] == 0
        # Cutoff hour 10:00 must be reconciled to only the single surviving row (vehicle_count=4)
        row = conn.execute(
            "SELECT vehicle_count_sum, sample_count FROM hourly_lane_metrics "
            "WHERE hour_ts = '2026-06-13T10:00:00+00:00' AND lane_id = 'north'"
        ).fetchone()
        assert (row["vehicle_count_sum"], row["sample_count"]) == (4, 1)
        upload_row = conn.execute(
            "SELECT upload_count FROM hourly_uploads "
            "WHERE hour_ts = '2026-06-13T10:00:00+00:00'"
        ).fetchone()
        assert upload_row["upload_count"] == 1

        # Full 100h window summary must match raw SQL exactly
        since = (fixed_now - timedelta(hours=100)).isoformat(timespec="seconds")
        assert db.summary(100) == _raw_summary(conn, since, 100)

    db.close()


def test_direct_sql_update_and_rebuild_rollups(tmp_path):
    db = Database(tmp_path / "traffic.db", summary_cache_ttl=0.0)
    vid = db.log_violation("RED_LIGHT", lane_id="north")
    db.log_signal_event("north", "GREEN", previous_state="RED")
    db.log_lane_metrics({"north": 10}, {"north": "HEAVY"})
    db.log_upload(filename="x.mp4", original_name="x.mp4", frames=1, detections=1, violations=0)

    # Direct SQL backdating via UPDATE must keep rollups in sync via triggers.
    old_ts = "2000-01-01T00:00:00+00:00"
    with db._connect() as conn:
        conn.execute("UPDATE violations SET ts=? WHERE id=?", (old_ts, vid))
        conn.execute("UPDATE signal_events SET ts=?", (old_ts,))
        conn.execute("UPDATE lane_metrics SET ts=?", (old_ts,))
        conn.execute("UPDATE uploads SET ts=?", (old_ts,))

    summary = db.summary(24)
    assert summary["violations"] == 0
    assert summary["signal_changes"] == 0
    assert summary["uploads"] == 0
    assert summary["average_lane_counts"] == {}

    # Direct SQL INSERT/DELETE bypassing Database helpers is repaired by rebuild_rollups().
    now_ts = db_mod.utc_now()
    with db._connect() as conn:
        conn.execute("INSERT INTO violations (ts, type) VALUES (?, 'SPEEDING')", (now_ts,))
        conn.execute("INSERT INTO lane_metrics (ts, lane_id, vehicle_count) VALUES (?, 'south', 6)", (now_ts,))
    db.rebuild_rollups()
    rebuilt = db.summary(24)
    assert rebuilt["violations"] == 1
    assert rebuilt["violations_by_type"] == {"SPEEDING": 1}
    assert rebuilt["average_lane_counts"] == {"south": 6.0}
    db.close()


def test_rollup_and_boundary_explain_query_plans(tmp_path):
    db = Database(tmp_path / "traffic.db", summary_cache_ttl=0.0)
    since = "2026-06-14T14:30:00+00:00"
    first_full_hour = "2026-06-14T15:00:00+00:00"
    with db._connect() as conn:
        rollup_queries = [
            ("SELECT COALESCE(SUM(event_count), 0) FROM hourly_signal_events WHERE hour_ts >= ?", (first_full_hour,)),
            ("SELECT COALESCE(SUM(upload_count), 0) FROM hourly_uploads WHERE hour_ts >= ?", (first_full_hour,)),
            ("SELECT type, SUM(violation_count) FROM hourly_violations WHERE hour_ts >= ? GROUP BY type", (first_full_hour,)),
            (
                "SELECT lane_id, SUM(vehicle_count_sum), SUM(sample_count) "
                "FROM hourly_lane_metrics WHERE hour_ts >= ? GROUP BY lane_id",
                (first_full_hour,),
            ),
        ]
        for sql, params in rollup_queries:
            plan = [r["detail"] for r in conn.execute(f"EXPLAIN QUERY PLAN {sql}", params).fetchall()]
            assert any("USING PRIMARY KEY" in line for line in plan), plan
            assert not any(line.startswith("SCAN ") for line in plan), plan

        boundary_queries = [
            ("SELECT COUNT(*) FROM signal_events WHERE ts >= ? AND ts < ?", (since, first_full_hour), "idx_signal_events_ts"),
            ("SELECT COUNT(*) FROM uploads WHERE ts >= ? AND ts < ?", (since, first_full_hour), "idx_uploads_ts"),
            (
                "SELECT type, COUNT(*) FROM violations WHERE ts >= ? AND ts < ? GROUP BY type",
                (since, first_full_hour),
                "idx_violations_ts_type",
            ),
            (
                "SELECT lane_id, SUM(vehicle_count), COUNT(*) FROM lane_metrics WHERE ts >= ? AND ts < ? GROUP BY lane_id",
                (since, first_full_hour),
                "idx_lane_metrics_ts_lane_count",
            ),
        ]
        for sql, params, expected_idx in boundary_queries:
            plan = [r["detail"] for r in conn.execute(f"EXPLAIN QUERY PLAN {sql}", params).fetchall()]
            assert any(f"USING COVERING INDEX {expected_idx}" in line for line in plan), plan
            assert not any(line.startswith("SCAN ") for line in plan), plan
    db.close()
