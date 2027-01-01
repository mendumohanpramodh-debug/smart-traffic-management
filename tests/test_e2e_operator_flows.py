"""Isolated end-to-end operator workflow verification suite.

Exercises full operator lifecycles against a temporary SQLite ``core.db.Database``,
``signal_control.smart_signal.SmartSignalController``, and ``dashboard.jobs.JobManager``
using only the Python standard library, ``pytest``, and core/signal_control/jobs modules
(no ``cv2``, ``PyYAML``, ``flask``, ``werkzeug``, or YOLO weights required).
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import sys
import threading
import time
from pathlib import Path
from typing import Callable

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.db import Database  # noqa: E402
from dashboard.jobs import JobManager, JobQueueFullError  # noqa: E402
from signal_control.smart_signal import SmartSignalController  # noqa: E402

try:
    from core.security import hash_password as _hash_password
    from core.security import verify_password as _verify_password
except ModuleNotFoundError:
    def _hash_password(password: str) -> str:
        salt = secrets.token_hex(16)
        iterations = 100_000
        digest = hashlib.pbkdf2_hmac(
            "sha256",
            password.encode("utf-8"),
            salt.encode("utf-8"),
            iterations,
        ).hex()
        return f"pbkdf2:sha256:{iterations}${salt}${digest}"

    def _verify_password(password_hash: str, password: str) -> bool:
        try:
            scheme, salt, expected = password_hash.split("$", 2)
            algo, hash_name, iter_str = scheme.split(":", 2)
            if algo != "pbkdf2":
                return False
            actual = hashlib.pbkdf2_hmac(
                hash_name,
                password.encode("utf-8"),
                salt.encode("utf-8"),
                int(iter_str),
            ).hex()
        except (ValueError, TypeError):
            return False
        return hmac.compare_digest(actual, expected)


@pytest.fixture
def db(tmp_path: Path):
    database = Database(tmp_path / "operator_e2e.db")
    assert database.ping() is True
    try:
        yield database
    finally:
        database.close()


def _make_controller(on_change: Callable | None = None, **signal_overrides) -> SmartSignalController:
    config = {
        "lanes": {
            "north": {"name": "North approach", "region": [[0.25, 0.0], [0.75, 0.0], [0.75, 0.5], [0.25, 0.5]]},
            "east": {"name": "East approach", "region": [[0.75, 0.25], [1.0, 0.25], [1.0, 0.75], [0.75, 0.75]]},
            "south": {"name": "South approach", "region": [[0.25, 0.5], [0.75, 0.5], [0.75, 1.0], [0.25, 1.0]]},
            "west": {"name": "West approach", "region": [[0.0, 0.25], [0.25, 0.25], [0.25, 0.75], [0.0, 0.75]]},
        },
        "signal": {
            "min_green": 8,
            "max_green": 20,
            "yellow": 3,
            "all_red": 1,
            "adaptive": True,
            **signal_overrides,
        },
    }
    return SmartSignalController(config, on_change=on_change)


def _wait_for_job_status(
    jobs: JobManager,
    job_id: str,
    expected_statuses: set[str],
    timeout: float = 5.0,
) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        job = jobs.get(job_id)
        if job is not None and job["status"] in expected_statuses:
            return job
        time.sleep(0.01)
    raise AssertionError(f"job {job_id} did not reach {expected_statuses!r}; last={jobs.get(job_id)!r}")


# ---------------------------------------------------------------------------
# Flow 1: User creation, password verification, session lifecycle, audit log
# ---------------------------------------------------------------------------
def test_e2e_user_auth_session_lifecycle_and_audit(db: Database):
    admin_hash = _hash_password("AdminPass!123")
    op_hash = _hash_password("OperatorPass!456")
    viewer_hash = _hash_password("ViewerPass!789")

    db.create_user("admin", admin_hash, role="admin")
    db.create_user("ops1", op_hash, role="operator")
    db.create_user("viewer1", viewer_hash, role="viewer")
    # Duplicate username is ignored without overwriting role or password hash.
    db.create_user("ops1", _hash_password("OverwriteAttempt!"), role="admin")

    users = db.list_users()
    assert [u["username"] for u in users] == ["admin", "ops1", "viewer1"]
    assert {u["username"]: u["role"] for u in users} == {
        "admin": "admin",
        "ops1": "operator",
        "viewer1": "viewer",
    }

    # Password verification against stored hash
    op_record = db.get_user("ops1")
    assert op_record is not None
    assert op_record["role"] == "operator"
    assert op_record["active"] == 1
    assert _verify_password(op_record["password_hash"], "OperatorPass!456") is True
    assert _verify_password(op_record["password_hash"], "WrongPassword!") is False
    assert _verify_password(op_record["password_hash"], "OverwriteAttempt!") is False

    # Session creation, lookup, and hashed storage
    op_sid_1 = db.create_session("ops1", ttl=3600)
    op_sid_2 = db.create_session("ops1", ttl=3600)
    viewer_sid = db.create_session("viewer1", ttl=3600)
    expired_sid = db.create_session("ops1", ttl=-5)

    with db._connect() as conn:
        stored_sids = {r["session_id"] for r in conn.execute("SELECT session_id FROM sessions").fetchall()}
    assert op_sid_1 not in stored_sids
    assert op_sid_2 not in stored_sids
    assert viewer_sid not in stored_sids

    active_op = db.get_active_session(op_sid_1)
    assert active_op is not None
    assert active_op["username"] == "ops1"
    assert active_op["role"] == "operator"
    assert active_op["active"] == 1
    assert active_op["revoked_at"] is None
    assert db.get_active_session(expired_sid) is None
    assert db.get_active_session("unknown-session-token") is None
    assert db.get_active_session(None) is None

    db.audit("ops1", "operator", "login", "session established", "10.0.0.15")

    # Single-session revocation leaves sibling sessions active
    assert db.revoke_session(op_sid_1) is True
    assert db.revoke_session(op_sid_1) is False
    assert db.get_active_session(op_sid_1) is None
    assert db.get_active_session(op_sid_2) is not None
    db.audit("ops1", "operator", "logout", "session revoked", "10.0.0.15")

    # Deactivating a user revokes remaining active sessions immediately
    assert db.set_user_active("ops1", False) is True
    assert db.get_user("ops1")["active"] == 0
    assert db.get_active_session(op_sid_2) is None
    # Reactivating does not resurrect previously revoked sessions
    assert db.set_user_active("ops1", True) is True
    assert db.get_active_session(op_sid_2) is None
    # Other users' sessions remain intact
    assert db.get_active_session(viewer_sid) is not None
    db.audit("admin", "admin", "user_toggle", "ops1 deactivated and reactivated", "127.0.0.1")

    # Bulk revocation and expired-session cleanup
    op_sid_3 = db.create_session("ops1", ttl=3600)
    op_sid_4 = db.create_session("ops1", ttl=3600)
    assert db.revoke_user_sessions("ops1") == 2
    assert db.get_active_session(op_sid_3) is None
    assert db.get_active_session(op_sid_4) is None
    assert db.purge_expired_sessions() == 1
    assert db.get_active_session(viewer_sid) is not None

    # Verify audit trail ordering (newest first) and fields
    audit_entries = db.recent_audit(limit=10)
    assert [entry["action"] for entry in audit_entries] == ["user_toggle", "logout", "login"]
    assert audit_entries[0]["username"] == "admin"
    assert audit_entries[0]["role"] == "admin"
    assert audit_entries[2]["ip"] == "10.0.0.15"


# ---------------------------------------------------------------------------
# Flow 2: Lane metrics, violation recording, summary aggregation, filtering
# ---------------------------------------------------------------------------
def test_e2e_metrics_violations_summary_and_filtering(db: Database):
    # Empty baseline summary
    baseline = db.summary(hours=24)
    assert baseline == {
        "window_hours": 24,
        "violations": 0,
        "signal_changes": 0,
        "uploads": 0,
        "violations_by_type": {},
        "average_lane_counts": {},
    }

    # Ingest multiple snapshots of lane metrics
    db.log_lane_metrics(
        {"north": 4, "east": 10, "south": 2, "west": 0},
        {"north": "LIGHT", "east": "HEAVY", "south": "LIGHT", "west": "CLEAR"},
    )
    db.log_lane_metrics(
        {"north": 8, "east": 6, "south": 2, "west": 4},
        {"north": "MEDIUM", "east": "MEDIUM", "south": "LIGHT", "west": "LIGHT"},
    )

    # Record violations across types and lanes
    v1 = db.log_violation(
        "RED_LIGHT",
        lane_id="north",
        vehicle_class="car",
        confidence=0.92,
        bbox=[100, 200, 180, 260],
        details={"track_id": 11, "signal_state": "RED"},
        snapshot="data/violations/v1.jpg",
    )
    v2 = db.log_violation(
        "FOOTPATH",
        lane_id="west",
        vehicle_class="motorcycle",
        confidence=0.84,
        bbox=[20, 300, 65, 360],
        details={"track_id": 19},
        snapshot="data/violations/v2.jpg",
    )
    v3 = db.log_violation(
        "RED_LIGHT",
        lane_id="east",
        vehicle_class="truck",
        confidence=0.88,
        bbox=[400, 180, 520, 290],
        details={"track_id": 27, "signal_state": "RED"},
        snapshot="data/violations/v3.jpg",
    )
    assert [v1, v2, v3] == [1, 2, 3]

    # Recent violation listing (newest first) and limit filtering
    all_recent = db.recent_violations(limit=10)
    assert [v["id"] for v in all_recent] == [v3, v2, v1]
    assert all_recent[0]["type"] == "RED_LIGHT"
    assert all_recent[0]["lane_id"] == "east"
    assert all_recent[0]["vehicle_class"] == "truck"
    assert all_recent[0]["confidence"] == pytest.approx(0.88)

    top_two = db.recent_violations(limit=2)
    assert [v["id"] for v in top_two] == [v3, v2]

    # Filter listed violations by lane and type on operator read model
    red_light_only = [v for v in all_recent if v["type"] == "RED_LIGHT"]
    assert {v["lane_id"] for v in red_light_only} == {"north", "east"}
    west_only = [v for v in all_recent if v["lane_id"] == "west"]
    assert len(west_only) == 1
    assert west_only[0]["type"] == "FOOTPATH"

    # Summary aggregation and cache isolation
    summary = db.summary(hours=24)
    assert summary["window_hours"] == 24
    assert summary["violations"] == 3
    assert summary["violations_by_type"] == {"RED_LIGHT": 2, "FOOTPATH": 1}
    assert summary["average_lane_counts"] == {
        "north": 6.0,
        "east": 8.0,
        "south": 2.0,
        "west": 2.0,
    }
    assert db.violation_count(hours=24) == 3

    # Mutating returned summary must not pollute internal summary cache
    summary["violations"] = 999
    summary["violations_by_type"]["RED_LIGHT"] = 999
    assert db.summary(hours=24)["violations"] == 3
    assert db.summary(hours=24)["violations_by_type"]["RED_LIGHT"] == 2

    # Backdated violation is excluded from 24h window and removed by retention purge
    with db._connect() as conn:
        conn.execute("UPDATE violations SET ts=? WHERE id=?", ("2000-01-01T00:00:00+00:00", v2))
    assert db.violation_count(hours=24) == 2

    removed = db.purge_older_than(days=30)
    assert removed == 1
    post_purge = db.summary(hours=24)
    assert post_purge["violations"] == 2
    assert post_purge["violations_by_type"] == {"RED_LIGHT": 2}
    assert [v["id"] for v in db.recent_violations(limit=10)] == [v3, v1]


# ---------------------------------------------------------------------------
# Flow 3: Signal controller lifecycle, emergency/override, DB persistence
# ---------------------------------------------------------------------------
def test_e2e_signal_controller_adaptive_emergency_override_and_persistence(db: Database):
    def persist_signal_event(
        lane: str,
        previous: str,
        new: str,
        reason: str,
        duration: float | None,
    ) -> None:
        db.log_signal_event(
            lane,
            new,
            previous_state=previous,
            reason=reason,
            duration=duration,
        )

    controller = _make_controller(
        on_change=persist_signal_event,
        min_green=8,
        max_green=20,
        yellow=3,
        all_red=1,
        adaptive=True,
    )

    # 1. Normal adaptive cycle: highest demand lane ("east") gets initial GREEN
    controller.update({"lane_counts": {"north": 2, "east": 9, "south": 1, "west": 0}}, now=1000.0)
    status = controller.get_signal_status(now=1000.0)
    assert status["phase"] == "GREEN"
    assert status["green_lane"] == "east"
    assert status["emergency"] is False
    assert status["signals"]["east"]["state"] == "GREEN"
    assert status["signals"]["north"]["state"] == "RED"

    # Busy lane (>= 6 vehicles) gets extended near min_green expiry
    controller.update({"lane_counts": {"north": 4, "east": 8, "south": 1, "west": 0}}, now=1006.5)
    assert controller.phase_state == "GREEN"
    assert controller.green_lane == "east"
    assert controller.phase_until > 1008.0

    # Once demand drops below extension threshold and extended green expires -> YELLOW -> ALL_RED -> next GREEN
    end_of_green = controller.phase_until
    controller.update({"lane_counts": {"north": 7, "east": 1, "south": 2, "west": 0}}, now=end_of_green)
    assert controller.phase_state == "YELLOW"
    assert controller.state["east"]["state"] == "YELLOW"

    controller.update(now=end_of_green + 3.0)
    assert controller.phase_state == "ALL_RED"
    assert all(info["state"] == "RED" for info in controller.state.values())

    controller.update(now=end_of_green + 4.0)
    assert controller.phase_state == "GREEN"
    assert controller.green_lane == "north"

    # 2. Emergency vehicle activation and natural expiration
    em_start = end_of_green + 5.0
    controller.handle_emergency_vehicle("south", vehicle_type="AMBULANCE", duration=12.0, now=em_start)
    db.audit("system", "operator", "emergency_activate", "south AMBULANCE 12s", "127.0.0.1")

    em_status = controller.get_signal_status(now=em_start + 4.0)
    assert em_status["phase"] == "GREEN"
    assert em_status["green_lane"] == "south"
    assert em_status["emergency"] is True
    assert em_status["emergency_lane"] == "south"

    # Emergency expires -> YELLOW -> ALL_RED -> adaptive GREEN
    controller.update({"lane_counts": {"north": 1, "east": 1, "south": 1, "west": 5}}, now=em_start + 12.0)
    assert controller.phase_state == "YELLOW"
    controller.update(now=em_start + 15.0)
    assert controller.phase_state == "ALL_RED"
    controller.update(now=em_start + 16.0)
    assert controller.phase_state == "GREEN"
    assert controller.green_lane == "west"
    assert controller.get_signal_status(now=em_start + 16.0)["emergency"] is False

    # 3. Manual operator override (force_green) + early deactivation (clear_emergency)
    ov_start = em_start + 18.0
    controller.force_green("north", duration=30.0, reason="manual override", now=ov_start)
    db.audit("ops1", "operator", "override", "north 30s", "10.0.0.15")

    ov_status = controller.get_signal_status(now=ov_start + 2.0)
    assert ov_status["phase"] == "GREEN"
    assert ov_status["green_lane"] == "north"
    assert ov_status["emergency"] is True
    assert ov_status["emergency_lane"] == "north"

    # Unknown lane rejected without corrupting active state
    with pytest.raises(ValueError, match="unknown lane"):
        controller.force_green("diagonal", duration=10.0, now=ov_start + 3.0)
    assert controller.green_lane == "north"

    controller.clear_emergency(now=ov_start + 5.0)
    db.audit("ops1", "operator", "override_clear", "north cleared early", "10.0.0.15")
    assert controller.phase_state == "YELLOW"
    assert controller.state["north"]["state"] == "YELLOW"
    assert controller.get_signal_status(now=ov_start + 5.0)["emergency"] is False

    # 4. Verify signal_events persistence and audit trail in SQLite
    signal_events = db.recent_signals(limit=50)
    assert len(signal_events) >= 10
    reasons = [e["reason"] for e in signal_events]
    assert "adaptive demand" in reasons
    assert "green expired" in reasons
    assert "all-red clearance" in reasons
    assert "emergency: AMBULANCE" in reasons
    assert "manual override" in reasons

    states_seen = {e["new_state"] for e in signal_events}
    assert states_seen == {"GREEN", "YELLOW", "RED"}

    assert db.summary(hours=24)["signal_changes"] == len(signal_events)

    audit_rows = db.recent_audit(limit=10)
    assert [row["action"] for row in audit_rows] == [
        "override_clear",
        "override",
        "emergency_activate",
    ]


# ---------------------------------------------------------------------------
# Flow 4: Video job lifecycle (queued -> running -> done / error) & uploads
# ---------------------------------------------------------------------------
def test_e2e_video_job_lifecycle_completed_failed_and_queue_bounds(db: Database):
    # max_workers=1, max_queue_size=1 => max_in_flight=2
    jobs = JobManager(max_jobs=10, max_workers=1, max_queue_size=1)
    gate_started = threading.Event()
    gate_release = threading.Event()

    def process_success_clip() -> dict:
        gate_started.set()
        assert gate_release.wait(timeout=5.0), "test gate timed out"
        result = {
            "frames_total": 120,
            "detections_total": 48,
            "violations_total": 2,
            "output_path": "/tmp/output/clip_annotated.mp4",
        }
        db.log_upload(
            filename="clip_001.mp4",
            original_name="morning_rush.mp4",
            frames=result["frames_total"],
            detections=result["detections_total"],
            violations=result["violations_total"],
            output_path=result["output_path"],
            username="ops1",
        )
        db.audit("ops1", "operator", "upload_complete", "morning_rush.mp4 (120 frames)", "10.0.0.15")
        return result

    def process_corrupt_clip() -> dict:
        db.audit("ops1", "operator", "upload_failed", "corrupt.mp4: unreadable stream", "10.0.0.15")
        raise RuntimeError("unreadable video stream")

    try:
        # Submit first job and wait until it transitions queued -> running
        job_ok_id = jobs.submit("morning_rush.mp4", process_success_clip, meta={"username": "ops1"})
        assert gate_started.wait(timeout=5.0)
        running_job = _wait_for_job_status(jobs, job_ok_id, {"running"})
        assert running_job["status"] == "running"
        assert running_job["started"] is not None
        assert running_job["finished"] is None

        # Submit second job while worker is busy -> stays queued
        job_fail_id = jobs.submit("corrupt.mp4", process_corrupt_clip, meta={"username": "ops1"})
        queued_job = jobs.get(job_fail_id)
        assert queued_job is not None
        assert queued_job["status"] == "queued"
        assert jobs.in_flight() == 2
        assert jobs.is_full() is True

        # Third submission is rejected when queue is at capacity
        with pytest.raises(JobQueueFullError):
            jobs.submit("overflow.mp4", lambda: {})

        # Release first job -> completes ("done"), then second job runs and fails ("error")
        gate_release.set()

        done_job = _wait_for_job_status(jobs, job_ok_id, {"done"})
        assert done_job["error"] is None
        assert done_job["finished"] is not None
        assert done_job["result"]["frames_total"] == 120
        assert done_job["result"]["violations_total"] == 2

        failed_job = _wait_for_job_status(jobs, job_fail_id, {"error"})
        assert failed_job["result"] is None
        assert failed_job["finished"] is not None
        assert "unreadable video stream" in failed_job["error"]

        assert jobs.in_flight() == 0
        assert jobs.is_full() is False

        listed_jobs = jobs.list()
        assert {j["id"] for j in listed_jobs} == {job_ok_id, job_fail_id}
        assert {j["status"] for j in listed_jobs} == {"done", "error"}
    finally:
        gate_release.set()
        jobs.shutdown(wait=True)

    # Verify upload persistence, summary aggregation, and audit trail in SQLite
    uploads = db.recent_uploads(limit=10)
    assert len(uploads) == 1
    assert uploads[0]["filename"] == "clip_001.mp4"
    assert uploads[0]["original_name"] == "morning_rush.mp4"
    assert uploads[0]["frames"] == 120
    assert uploads[0]["detections"] == 48
    assert uploads[0]["violations"] == 2
    assert uploads[0]["username"] == "ops1"
    assert db.summary(hours=24)["uploads"] == 1

    audit_actions = [row["action"] for row in db.recent_audit(limit=10)]
    assert audit_actions == ["upload_failed", "upload_complete"]
