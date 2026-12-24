from __future__ import annotations

import time

from core.db import Database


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


def test_violation_count_filters_by_window(tmp_path):
    db = Database(tmp_path / "traffic.db")
    db.log_violation("RED_LIGHT", lane_id="north")
    old_id = db.log_violation("FOOTPATH", lane_id="west")
    with db._connect() as conn:
        conn.execute("UPDATE violations SET ts=? WHERE id=?", ("2000-01-01T00:00:00+00:00", old_id))
    assert db.violation_count(hours=24) == 1
    assert db.violation_count(hours=24) == db.summary(hours=24)["violations"]

