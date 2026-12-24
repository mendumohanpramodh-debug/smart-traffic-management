from __future__ import annotations

import os
import threading
import time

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
