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


def test_get_upload_by_output_name_matches_relative_absolute_and_rejects_traversal(tmp_path):
    db = Database(tmp_path / "traffic.db")
    db.log_upload(
        filename="a.mp4",
        original_name="a.mp4",
        frames=4,
        detections=1,
        violations=0,
        output_path="/var/app/output/annotated_1234_clip.mp4",
        username="op1",
    )
    db.log_upload(
        filename="b.mp4",
        original_name="b.mp4",
        frames=4,
        detections=1,
        violations=0,
        output_path="output/annotated_5678_rel.mp4",
        username="op2",
    )
    db.log_upload(
        filename="c.mp4",
        original_name="c.mp4",
        frames=4,
        detections=1,
        violations=0,
        output_path=r"C:\traffic\output\annotated_win_clip.mp4",
        username="op3",
    )

    assert db.get_upload_by_output_name("annotated_1234_clip.mp4")["username"] == "op1"
    assert db.get_upload_by_output_name("annotated_5678_rel.mp4")["username"] == "op2"
    assert db.get_upload_by_output_name("annotated_win_clip.mp4")["username"] == "op3"
    # Wildcard characters in filename must be matched literally.
    assert db.get_upload_by_output_name("annotated_1234%clip.mp4") is None
    assert db.get_upload_by_output_name("missing.mp4") is None
    assert db.get_upload_by_output_name("../annotated_1234_clip.mp4") is None
    assert db.get_upload_by_output_name("sub/annotated_1234_clip.mp4") is None
    assert db.get_upload_by_output_name("..") is None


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
