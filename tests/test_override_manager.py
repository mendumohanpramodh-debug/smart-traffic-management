from __future__ import annotations

import json
import threading

import pytest

from signal_control.override_manager import (
    ManualOverrideManager,
    OverridePolicy,
    OverrideRecord,
)

LANES = ("north", "east", "south", "west")


def test_apply_active_and_remaining_countdown():
    manager = ManualOverrideManager(LANES)

    record = manager.apply_override(
        "north",
        "op-1",
        "emergency corridor",
        ttl_s=20.0,
        now=1000.0,
    )

    assert isinstance(record, OverrideRecord)
    assert record.override_id == "ovr-000001"
    assert record.lane == "north"
    assert record.operator == "op-1"
    assert record.reason == "emergency corridor"
    assert record.created_at == 1000.0
    assert record.expires_at == 1020.0
    assert record.cleared_at is None
    assert record.cleared_by is None
    assert record.clear_reason is None

    assert manager.active_override(now=1000.0) == record
    assert manager.remaining_seconds(now=1000.0) == pytest.approx(20.0)
    assert manager.remaining_seconds(now=1007.5) == pytest.approx(12.5)
    assert manager.remaining_seconds(now=1019.75) == pytest.approx(0.25)

    status = manager.status(now=1005.0)
    assert status["active"] is True
    assert status["override"]["override_id"] == record.override_id
    assert status["remaining_seconds"] == pytest.approx(15.0)
    assert status["lanes"] == list(LANES)
    assert status["audit_count"] == 0
    # Must be JSON-serializable.
    assert json.loads(json.dumps(status)) == status


def test_default_ttl_used_when_omitted():
    policy = OverridePolicy(min_ttl_s=5.0, max_ttl_s=120.0, default_ttl_s=45.0)
    manager = ManualOverrideManager(LANES, policy=policy)

    record = manager.apply_override("east", "op-2", "vip motorcade", now=500.0)
    assert record.expires_at == pytest.approx(545.0)
    assert manager.remaining_seconds(now=515.0) == pytest.approx(30.0)


def test_automatic_ttl_expiry_and_audit_trail():
    manager = ManualOverrideManager(LANES)
    record = manager.apply_override("south", "op-1", "incident clearance", ttl_s=10.0, now=100.0)

    # Active strictly before expires_at.
    assert manager.active_override(now=109.999) == record

    # At exact expires_at (expires_at <= now), override auto-expires and is audited.
    assert manager.active_override(now=110.0) is None
    assert manager.remaining_seconds(now=110.0) == 0.0

    # Subsequent calls do not duplicate audit entries.
    assert manager.active_override(now=120.0) is None
    assert manager.remaining_seconds(now=120.0) == 0.0

    hist = manager.history()
    assert len(hist) == 1
    entry = hist[0]
    assert entry["override_id"] == record.override_id
    assert entry["lane"] == "south"
    assert entry["operator"] == "op-1"
    assert entry["reason"] == "incident clearance"
    assert entry["created_at"] == 100.0
    assert entry["expires_at"] == 110.0
    assert entry["cleared_at"] == 110.0
    assert entry["cleared_by"] == "system"
    assert entry["clear_reason"] == "ttl_expired"
    assert json.loads(json.dumps(hist)) == hist


def test_remaining_seconds_and_status_trigger_auto_expiry():
    manager = ManualOverrideManager(LANES)
    manager.apply_override("west", "op-1", "roadwork", ttl_s=15.0, now=200.0)

    assert manager.remaining_seconds(now=215.0) == 0.0
    status = manager.status(now=220.0)
    assert status["active"] is False
    assert status["override"] is None
    assert status["remaining_seconds"] == 0.0
    assert status["audit_count"] == 1
    assert manager.history()[0]["clear_reason"] == "ttl_expired"


def test_superseding_existing_override_records_audit_entry():
    manager = ManualOverrideManager(LANES)
    first = manager.apply_override("north", "op-1", "initial queue", ttl_s=60.0, now=100.0)
    second = manager.apply_override("east", "op-2", "ambulance approach", ttl_s=30.0, now=115.0)

    assert second.override_id != first.override_id
    assert manager.active_override(now=120.0) == second
    assert manager.remaining_seconds(now=120.0) == pytest.approx(25.0)

    hist = manager.history()
    assert len(hist) == 1
    superseded = hist[0]
    assert superseded["override_id"] == first.override_id
    assert superseded["lane"] == "north"
    assert superseded["cleared_at"] == 115.0
    assert superseded["cleared_by"] == "op-2"
    assert superseded["clear_reason"] == "superseded"


def test_apply_after_expiry_audits_expiry_not_supersede():
    manager = ManualOverrideManager(LANES)
    first = manager.apply_override("north", "op-1", "short hold", ttl_s=10.0, now=100.0)
    second = manager.apply_override("east", "op-2", "new hold", ttl_s=20.0, now=125.0)

    assert manager.active_override(now=125.0) == second
    hist = manager.history()
    assert len(hist) == 1
    assert hist[0]["override_id"] == first.override_id
    assert hist[0]["cleared_at"] == 110.0
    assert hist[0]["cleared_by"] == "system"
    assert hist[0]["clear_reason"] == "ttl_expired"


def test_manual_clear_and_noop_when_inactive():
    manager = ManualOverrideManager(LANES)

    # Clearing with no active override is a safe no-op returning None.
    assert manager.clear_override("op-1", now=50.0) is None
    assert manager.history() == []

    active = manager.apply_override("north", "op-1", "parade crossing", ttl_s=60.0, now=100.0)
    cleared = manager.clear_override("op-2", reason="parade passed", now=122.0)

    assert cleared is not None
    assert cleared.override_id == active.override_id
    assert cleared.cleared_at == 122.0
    assert cleared.cleared_by == "op-2"
    assert cleared.clear_reason == "parade passed"
    assert manager.active_override(now=122.0) is None
    assert manager.remaining_seconds(now=122.0) == 0.0

    # Second clear returns None and does not add another audit entry.
    assert manager.clear_override("op-2", now=123.0) is None
    hist = manager.history()
    assert len(hist) == 1
    assert hist[0] == cleared.to_dict()


def test_clear_override_default_reason_and_expired_handling():
    manager = ManualOverrideManager(LANES)
    manager.apply_override("east", "op-1", "maintenance", ttl_s=10.0, now=10.0)
    cleared = manager.clear_override("op-1", now=14.0)
    assert cleared is not None
    assert cleared.clear_reason == "manual_clear"

    # If override already expired before clear_override is called, it records ttl_expired and returns None.
    manager.apply_override("south", "op-1", "maintenance", ttl_s=10.0, now=50.0)
    assert manager.clear_override("op-2", now=65.0) is None
    hist = manager.history()
    assert len(hist) == 2
    assert hist[-1]["clear_reason"] == "ttl_expired"
    assert hist[-1]["cleared_by"] == "system"


def test_validation_rejects_invalid_inputs():
    with pytest.raises(ValueError):
        ManualOverrideManager([])
    with pytest.raises(ValueError):
        ManualOverrideManager("north")
    with pytest.raises(ValueError):
        ManualOverrideManager(["north", "   "])
    with pytest.raises(TypeError):
        ManualOverrideManager(LANES, policy="invalid")  # type: ignore[arg-type]

    policy = OverridePolicy(min_ttl_s=5.0, max_ttl_s=60.0, default_ttl_s=30.0, require_reason=True)
    manager = ManualOverrideManager(LANES, policy=policy)

    # Unknown lane
    with pytest.raises(ValueError, match="unknown lane"):
        manager.apply_override("up", "op-1", "valid reason", ttl_s=10.0, now=0.0)

    # Empty / whitespace / non-string operator
    for bad_op in ("", "   ", None, 123):
        with pytest.raises(ValueError, match="operator"):
            manager.apply_override("north", bad_op, "valid reason", ttl_s=10.0, now=0.0)  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="operator"):
            manager.clear_override(bad_op, now=0.0)  # type: ignore[arg-type]

    # Missing reason when require_reason=True
    for bad_reason in ("", "   ", None, 42):
        with pytest.raises(ValueError, match="reason"):
            manager.apply_override("north", "op-1", bad_reason, ttl_s=10.0, now=0.0)  # type: ignore[arg-type]

    # TTL out of bounds or invalid types
    for bad_ttl in (4.99, 0.0, -5.0, 60.01, float("nan"), float("inf"), float("-inf"), True, "10"):
        with pytest.raises(ValueError, match="ttl_s"):
            manager.apply_override("north", "op-1", "valid", ttl_s=bad_ttl, now=0.0)  # type: ignore[arg-type]

    # Invalid now values
    for bad_now in (float("nan"), float("inf"), True, "100"):
        with pytest.raises(ValueError, match="now"):
            manager.active_override(now=bad_now)  # type: ignore[arg-type]

    # Invalid history limit
    for bad_limit in (-1, True, "5"):
        with pytest.raises(ValueError, match="limit"):
            manager.history(limit=bad_limit)  # type: ignore[arg-type]

    # Nothing should have been activated or audited by rejected calls.
    assert manager.active_override(now=0.0) is None
    assert manager.history() == []


def test_optional_reason_when_policy_disables_require_reason():
    policy = OverridePolicy(require_reason=False)
    manager = ManualOverrideManager(LANES, policy=policy)

    rec1 = manager.apply_override("north", "op-1", "", ttl_s=10.0, now=100.0)
    assert rec1.reason == ""

    rec2 = manager.apply_override("east", "op-1", None, ttl_s=10.0, now=105.0)
    assert rec2.reason == ""


def test_policy_validation():
    with pytest.raises(ValueError):
        OverridePolicy(min_ttl_s=0.0)
    with pytest.raises(ValueError):
        OverridePolicy(min_ttl_s=20.0, max_ttl_s=10.0, default_ttl_s=15.0)
    with pytest.raises(ValueError):
        OverridePolicy(min_ttl_s=5.0, max_ttl_s=30.0, default_ttl_s=45.0)
    with pytest.raises(ValueError):
        OverridePolicy(max_audit_entries=0)
    with pytest.raises(ValueError):
        OverridePolicy(max_audit_entries=True)  # type: ignore[arg-type]


def test_bounded_audit_history_eviction_and_limit():
    policy = OverridePolicy(max_audit_entries=5)
    manager = ManualOverrideManager(LANES, policy=policy)

    # Apply and clear 8 overrides -> oldest 3 evicted, newest 5 retained.
    for idx in range(8):
        base = float(idx * 100)
        manager.apply_override(LANES[idx % len(LANES)], f"op-{idx}", f"reason-{idx}", ttl_s=10.0, now=base)
        manager.clear_override(f"op-{idx}", reason=f"clear-{idx}", now=base + 5.0)

    full = manager.history(limit=50)
    assert len(full) == 5
    assert [entry["operator"] for entry in full] == ["op-3", "op-4", "op-5", "op-6", "op-7"]

    last_two = manager.history(limit=2)
    assert [entry["operator"] for entry in last_two] == ["op-6", "op-7"]
    assert manager.history(limit=0) == []
    assert len(manager.history(limit=None)) == 5
    assert manager.status(now=1000.0)["audit_count"] == 5


def test_thread_safety_under_concurrent_access():
    policy = OverridePolicy(max_audit_entries=500)
    manager = ManualOverrideManager(LANES, policy=policy)
    errors: list[BaseException] = []
    barrier = threading.Barrier(8)

    def worker(worker_id: int) -> None:
        try:
            barrier.wait()
            for step in range(40):
                t = float(worker_id * 1000 + step)
                lane = LANES[(worker_id + step) % len(LANES)]
                manager.apply_override(lane, f"worker-{worker_id}", f"step-{step}", ttl_s=15.0, now=t)
                _ = manager.active_override(now=t + 1.0)
                _ = manager.remaining_seconds(now=t + 2.0)
                _ = manager.status(now=t + 2.0)
                if step % 3 == 0:
                    manager.clear_override(f"worker-{worker_id}", now=t + 3.0)
                _ = manager.history(limit=10)
        except BaseException as exc:  # pragma: no cover - test failure collector
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert errors == []

    # Clear any remaining active override at a far future timestamp and verify invariants.
    final_status = manager.status(now=1_000_000.0)
    assert final_status["active"] is False
    assert final_status["remaining_seconds"] == 0.0
    hist = manager.history(limit=None)
    assert len(hist) == 320  # 8 workers * 40 overrides, all finalized and within max_audit_entries=500
    assert len({entry["override_id"] for entry in hist}) == 320
    assert all(entry["clear_reason"] in ("superseded", "manual_clear", "ttl_expired") for entry in hist)
