from __future__ import annotations

import json

import pytest

from signal_control.emergency_corridor import (
    EmergencyPreemptionManager,
    EmergencyRequest,
    PreemptionConfig,
    PreemptionState,
)

LANES = ("north", "east", "south", "west")


def _assert_single_non_red(status: dict) -> None:
    """Safety invariant: at most one lane may be GREEN or YELLOW at any time."""
    non_red = [lane for lane, aspect in status["signal_aspects"].items() if aspect != "RED"]
    assert len(non_red) <= 1, f"conflicting non-red aspects: {status['signal_aspects']}"


def test_full_clearance_before_green_safety_invariant():
    cfg = PreemptionConfig(
        clearance_yellow_s=3.0,
        clearance_all_red_s=1.0,
        max_hold_s=45.0,
        min_hold_s=8.0,
        recovery_boost_s=10.0,
    )
    mgr = EmergencyPreemptionManager(LANES, config=cfg, current_green_lane="north")
    assert mgr.state == PreemptionState.NORMAL

    # Request preemption for conflicting lane 'east' at t=10.0
    req = EmergencyRequest("amb-1", lane="east", priority=1, requested_at=10.0, vehicle_type="ambulance")
    state = mgr.request(req, now=10.0)
    assert state == PreemptionState.CLEARING_YELLOW

    s10 = mgr.status(now=10.0)
    _assert_single_non_red(s10)
    assert s10["signal_aspects"]["north"] == "YELLOW"
    assert s10["signal_aspects"]["east"] == "RED"
    assert s10["target_lane"] == "east"
    assert s10["phase_remaining_s"] == 3.0

    # Still clearing yellow at t=12.9
    assert mgr.tick(12.9) == PreemptionState.CLEARING_YELLOW
    _assert_single_non_red(mgr.status(now=12.9))
    assert mgr.status(now=12.9)["signal_aspects"]["east"] == "RED"

    # Transitions to CLEARING_ALL_RED at t=13.0
    assert mgr.tick(13.0) == PreemptionState.CLEARING_ALL_RED
    s13 = mgr.status(now=13.0)
    assert all(aspect == "RED" for aspect in s13["signal_aspects"].values())
    assert s13["phase_remaining_s"] == 1.0

    # Still all-red at t=13.9
    assert mgr.tick(13.9) == PreemptionState.CLEARING_ALL_RED
    assert all(aspect == "RED" for aspect in mgr.status(now=13.9)["signal_aspects"].values())

    # Transitions to PREEMPT_GREEN at t=14.0
    assert mgr.tick(14.0) == PreemptionState.PREEMPT_GREEN
    s14 = mgr.status(now=14.0)
    _assert_single_non_red(s14)
    assert s14["signal_aspects"]["east"] == "GREEN"
    assert s14["active_lane"] == "east"
    assert s14["active_request"]["request_id"] == "amb-1"
    assert s14["hold_remaining_s"] == 45.0

    # Release at t=24.0 -> RECOVERING
    assert mgr.release("amb-1", now=24.0) is True
    assert mgr.state == PreemptionState.RECOVERING
    s24 = mgr.status(now=24.0)
    _assert_single_non_red(s24)
    assert s24["recovery_lane"] is not None
    assert s24["recovery_lane"] != "east"
    assert s24["phase_remaining_s"] == 10.0

    # Still recovering at t=33.9, returns to NORMAL at t=34.0
    assert mgr.tick(33.9) == PreemptionState.RECOVERING
    assert mgr.tick(34.0) == PreemptionState.NORMAL
    assert mgr.is_preempting is False
    assert mgr.recovery_lane is None

    # Audit log captures full lifecycle transition sequence
    transitions = [(e.from_state, e.to_state) for e in mgr.audit_log if e.from_state != e.to_state]
    assert transitions == [
        ("NORMAL", "CLEARING_YELLOW"),
        ("CLEARING_YELLOW", "CLEARING_ALL_RED"),
        ("CLEARING_ALL_RED", "PREEMPT_GREEN"),
        ("PREEMPT_GREEN", "RECOVERING"),
        ("RECOVERING", "NORMAL"),
    ]


def test_multi_boundary_tick_preserves_clearance_timestamps():
    cfg = PreemptionConfig(clearance_yellow_s=3.0, clearance_all_red_s=1.0, max_hold_s=45.0)
    mgr = EmergencyPreemptionManager(LANES, config=cfg, current_green_lane="north")
    mgr.request(EmergencyRequest("amb-jump", lane="south", requested_at=10.0), now=10.0)

    # Single jump past both yellow (13.0) and all-red (14.0) to t=20.0
    assert mgr.tick(20.0) == PreemptionState.PREEMPT_GREEN
    status = mgr.status(now=20.0)
    assert status["active_lane"] == "south"
    assert status["phase_started_at"] == 14.0
    assert status["hold_elapsed_s"] == 6.0
    assert status["hold_remaining_s"] == 39.0

    events_by_name = {e.event: e.timestamp for e in mgr.audit_log}
    assert events_by_name["clearance_yellow_started"] == 10.0
    assert events_by_name["clearance_all_red_started"] == 13.0
    assert events_by_name["preempt_green_granted"] == 14.0


def test_same_lane_immediate_hold_without_redundant_clearance():
    mgr = EmergencyPreemptionManager(LANES, current_green_lane="north")
    req = EmergencyRequest("amb-same", lane="north", priority=1, requested_at=5.0)

    state = mgr.request(req, now=5.0)
    assert state == PreemptionState.PREEMPT_GREEN
    status = mgr.status(now=5.0)
    _assert_single_non_red(status)
    assert status["active_lane"] == "north"
    assert status["signal_aspects"]["north"] == "GREEN"

    # No clearance states occurred
    states_visited = {e.to_state for e in mgr.audit_log}
    assert "CLEARING_YELLOW" not in states_visited
    assert "CLEARING_ALL_RED" not in states_visited

    # A second queued request on the same lane also hands off without clearance
    req2 = EmergencyRequest("amb-same-2", lane="north", priority=1, requested_at=8.0)
    mgr.request(req2, now=8.0)
    assert mgr.release("amb-same", now=10.0) is True
    assert mgr.state == PreemptionState.PREEMPT_GREEN
    assert mgr.active_request is not None
    assert mgr.active_request.request_id == "amb-same-2"
    states_visited = {e.to_state for e in mgr.audit_log}
    assert "CLEARING_YELLOW" not in states_visited
    assert "CLEARING_ALL_RED" not in states_visited


def test_same_lane_immediate_hold_during_recovery():
    cfg = PreemptionConfig(clearance_yellow_s=3.0, clearance_all_red_s=1.0, recovery_boost_s=10.0)
    mgr = EmergencyPreemptionManager(LANES, config=cfg, current_green_lane="north")
    mgr.request(EmergencyRequest("amb-1", lane="north", requested_at=0.0), now=0.0)
    mgr.release("amb-1", now=10.0)
    assert mgr.state == PreemptionState.RECOVERING
    rec_lane = mgr.recovery_lane
    assert rec_lane is not None

    # Request on the currently-green recovery lane enters PREEMPT_GREEN immediately
    state = mgr.request(EmergencyRequest("amb-rec", lane=rec_lane, requested_at=12.0), now=12.0)
    assert state == PreemptionState.PREEMPT_GREEN
    assert mgr.active_request is not None
    assert mgr.active_request.request_id == "amb-rec"


def test_priority_queueing_higher_priority_and_earlier_timestamp():
    cfg = PreemptionConfig(clearance_yellow_s=3.0, clearance_all_red_s=1.0, min_hold_s=8.0, max_hold_s=45.0)
    mgr = EmergencyPreemptionManager(LANES, config=cfg, current_green_lane="north")

    # First vehicle holds north immediately at t=0.0 (priority=2)
    mgr.request(EmergencyRequest("lead", lane="north", priority=2, requested_at=0.0), now=0.0)
    assert mgr.state == PreemptionState.PREEMPT_GREEN

    # Three competing requests arrive on other approaches with equal or lower priority:
    # - south (priority=1, t=1.0)
    # - west  (priority=2, t=3.0)
    # - east  (priority=2, t=2.0) -> should beat west (earlier requested_at) and south (higher priority)
    mgr.request(EmergencyRequest("low-south", lane="south", priority=1, requested_at=1.0), now=1.0)
    mgr.request(EmergencyRequest("med-west", lane="west", priority=2, requested_at=3.0), now=3.0)
    mgr.request(EmergencyRequest("med-east", lane="east", priority=2, requested_at=2.0), now=3.5)

    assert [r.request_id for r in mgr.pending_requests] == ["med-east", "med-west", "low-south"]

    # Release lead at t=10.0 -> must clear north before serving med-east
    mgr.release("lead", now=10.0)
    assert mgr.state == PreemptionState.CLEARING_YELLOW
    assert mgr.status(now=10.0)["clearing_lane"] == "north"
    assert mgr.status(now=10.0)["target_lane"] == "east"

    assert mgr.tick(13.0) == PreemptionState.CLEARING_ALL_RED
    assert mgr.tick(14.0) == PreemptionState.PREEMPT_GREEN
    assert mgr.active_request is not None
    assert mgr.active_request.request_id == "med-east"

    # Release med-east at t=22.0 -> must clear east before serving med-west
    mgr.release("med-east", now=22.0)
    assert mgr.state == PreemptionState.CLEARING_YELLOW
    assert mgr.tick(25.0) == PreemptionState.CLEARING_ALL_RED
    assert mgr.tick(26.0) == PreemptionState.PREEMPT_GREEN
    assert mgr.active_request.request_id == "med-west"

    # Release med-west at t=34.0 -> must clear west before serving low-south
    mgr.release("med-west", now=34.0)
    assert mgr.state == PreemptionState.CLEARING_YELLOW
    assert mgr.tick(37.0) == PreemptionState.CLEARING_ALL_RED
    assert mgr.tick(38.0) == PreemptionState.PREEMPT_GREEN
    assert mgr.active_request.request_id == "low-south"


def test_higher_priority_preempts_after_min_hold_with_mandatory_clearance():
    cfg = PreemptionConfig(clearance_yellow_s=3.0, clearance_all_red_s=1.0, min_hold_s=8.0, max_hold_s=45.0)
    mgr = EmergencyPreemptionManager(LANES, config=cfg, current_green_lane="north")

    # Priority 1 ambulance on north at t=0.0
    mgr.request(EmergencyRequest("amb-1", lane="north", priority=1, requested_at=0.0), now=0.0)
    assert mgr.state == PreemptionState.PREEMPT_GREEN

    # Higher priority (3) fire engine on east arrives at t=2.0 -> must wait for min_hold_s (t=8.0)
    mgr.request(EmergencyRequest("fire-1", lane="east", priority=3, requested_at=2.0, vehicle_type="fire_truck"), now=2.0)
    assert mgr.state == PreemptionState.PREEMPT_GREEN
    assert mgr.active_request is not None
    assert mgr.active_request.request_id == "amb-1"

    # Still holding at t=7.9
    assert mgr.tick(7.9) == PreemptionState.PREEMPT_GREEN

    # At t=8.0 (min_hold_s elapsed), begins yellow clearance for north; amb-1 is re-queued
    assert mgr.tick(8.0) == PreemptionState.CLEARING_YELLOW
    assert mgr.status(now=8.0)["clearing_lane"] == "north"
    assert mgr.status(now=8.0)["target_lane"] == "east"
    assert [r.request_id for r in mgr.pending_requests] == ["amb-1"]

    # Must complete yellow (11.0) and all-red (12.0) before east turns green
    assert mgr.tick(11.0) == PreemptionState.CLEARING_ALL_RED
    assert mgr.tick(12.0) == PreemptionState.PREEMPT_GREEN
    assert mgr.active_request.request_id == "fire-1"

    # After fire-1 finishes at t=20.0, displaced amb-1 is served after clearance
    mgr.release("fire-1", now=20.0)
    assert mgr.state == PreemptionState.CLEARING_YELLOW
    assert mgr.tick(24.0) == PreemptionState.PREEMPT_GREEN
    assert mgr.active_request.request_id == "amb-1"


def test_clearance_retargets_to_higher_priority_without_restarting_clearance():
    cfg = PreemptionConfig(clearance_yellow_s=3.0, clearance_all_red_s=1.0)
    mgr = EmergencyPreemptionManager(LANES, config=cfg, current_green_lane="north")

    mgr.request(EmergencyRequest("amb-east", lane="east", priority=1, requested_at=10.0), now=10.0)
    assert mgr.state == PreemptionState.CLEARING_YELLOW
    assert mgr.status(now=10.0)["target_lane"] == "east"

    # Higher priority request arrives mid-clearance at t=11.5
    mgr.request(EmergencyRequest("fire-south", lane="south", priority=3, requested_at=11.5, vehicle_type="fire_truck"), now=11.5)
    assert mgr.state == PreemptionState.CLEARING_YELLOW
    assert mgr.status(now=11.5)["target_lane"] == "south"
    assert [r.request_id for r in mgr.pending_requests] == ["amb-east"]

    # Clearance finishes on original schedule (13.0 -> all-red, 14.0 -> green for south)
    assert mgr.tick(13.0) == PreemptionState.CLEARING_ALL_RED
    assert mgr.tick(14.0) == PreemptionState.PREEMPT_GREEN
    assert mgr.active_request is not None
    assert mgr.active_request.request_id == "fire-south"


def test_max_hold_auto_release_safety_timeout():
    cfg = PreemptionConfig(
        clearance_yellow_s=3.0,
        clearance_all_red_s=1.0,
        max_hold_s=20.0,
        min_hold_s=5.0,
        recovery_boost_s=10.0,
    )
    mgr = EmergencyPreemptionManager(LANES, config=cfg, current_green_lane="north")

    mgr.request(EmergencyRequest("amb-hold", lane="east", requested_at=0.0), now=0.0)
    # Enters PREEMPT_GREEN at t=4.0, max_hold expires at t=24.0
    assert mgr.tick(4.0) == PreemptionState.PREEMPT_GREEN
    assert mgr.tick(23.9) == PreemptionState.PREEMPT_GREEN
    assert mgr.status(now=23.9)["hold_remaining_s"] == 0.1

    # At t=24.0, auto-releases into RECOVERING
    assert mgr.tick(24.0) == PreemptionState.RECOVERING
    assert mgr.active_request is None
    assert any(e.event == "max_hold_auto_release" and e.timestamp == 24.0 for e in mgr.audit_log)

    # Recovery finishes at t=34.0 -> NORMAL
    assert mgr.tick(34.0) == PreemptionState.NORMAL


def test_max_hold_auto_release_hands_off_to_queued_request_with_clearance():
    cfg = PreemptionConfig(clearance_yellow_s=3.0, clearance_all_red_s=1.0, max_hold_s=15.0, min_hold_s=5.0)
    mgr = EmergencyPreemptionManager(LANES, config=cfg, current_green_lane="north")

    mgr.request(EmergencyRequest("amb-1", lane="north", priority=1, requested_at=0.0), now=0.0)
    mgr.request(EmergencyRequest("amb-2", lane="west", priority=1, requested_at=2.0), now=2.0)

    # At t=15.0, amb-1 auto-releases and begins clearance for amb-2
    assert mgr.tick(15.0) == PreemptionState.CLEARING_YELLOW
    assert mgr.status(now=15.0)["clearing_lane"] == "north"
    assert mgr.status(now=15.0)["target_lane"] == "west"

    assert mgr.tick(18.0) == PreemptionState.CLEARING_ALL_RED
    assert mgr.tick(19.0) == PreemptionState.PREEMPT_GREEN
    assert mgr.active_request is not None
    assert mgr.active_request.request_id == "amb-2"


def test_post_preemption_starvation_compensated_recovery_lane_selection():
    cfg = PreemptionConfig(clearance_yellow_s=2.0, clearance_all_red_s=1.0, recovery_boost_s=10.0)
    mgr = EmergencyPreemptionManager(LANES, config=cfg, current_green_lane="north")

    # Normal phase: north is green for 12s -> east, south, west each accumulate 12s starvation
    mgr.tick(0.0, current_green_lane="north")
    mgr.tick(12.0, current_green_lane="north")
    # Switch normal green to south for 5s -> north=5s, east=17s, south=0s, west=17s
    mgr.tick(12.0, current_green_lane="south")
    mgr.tick(17.0, current_green_lane="south", lane_counts={"north": 1, "east": 1, "south": 1, "west": 6})

    # Emergency preempts east at t=17.0 (clears south: 17->20, east green: 20->30)
    mgr.request(EmergencyRequest("amb-e", lane="east", requested_at=17.0), now=17.0)
    assert mgr.tick(30.0) == PreemptionState.PREEMPT_GREEN

    # Before release, west has highest starvation (17 + 3 + 10 = 30s) vs north (5 + 3 + 10 = 18s) and south (0 + 3 + 10 = 13s)
    assert mgr.recommend_recovery_lane() == "west"

    mgr.release("amb-e", now=30.0)
    assert mgr.state == PreemptionState.RECOVERING
    assert mgr.recovery_lane == "west"
    assert mgr.status(now=30.0)["signal_aspects"]["west"] == "GREEN"
    assert mgr.status(now=30.0)["starvation_seconds"]["west"] == 0.0

    # Demand tie-breaker when starvation is equal
    mgr2 = EmergencyPreemptionManager(LANES, config=cfg, current_green_lane="east")
    mgr2.request(EmergencyRequest("amb-tie", lane="east", requested_at=0.0), now=0.0)
    mgr2.tick(10.0, lane_counts={"north": 2, "east": 9, "south": 8, "west": 4})
    assert mgr2.recommend_recovery_lane() == "south"
    mgr2.release("amb-tie", now=10.0)
    assert mgr2.recovery_lane == "south"


def test_manual_release_queued_target_and_unknown():
    cfg = PreemptionConfig(clearance_yellow_s=3.0, clearance_all_red_s=1.0, recovery_boost_s=5.0)
    mgr = EmergencyPreemptionManager(LANES, config=cfg, current_green_lane="north")

    mgr.request(EmergencyRequest("amb-target", lane="east", requested_at=0.0), now=0.0)
    mgr.request(EmergencyRequest("amb-queued", lane="south", requested_at=1.0), now=1.0)

    # Cancel queued request
    assert mgr.release("amb-queued", now=1.5) is True
    assert mgr.pending_requests == []

    # Cancel unknown request returns False
    assert mgr.release("nonexistent", now=1.6) is False

    # Cancel target during clearance: clearance finishes safely, then enters RECOVERING
    assert mgr.release("amb-target", now=2.0) is True
    assert mgr.state == PreemptionState.CLEARING_YELLOW
    assert mgr.tick(3.0) == PreemptionState.CLEARING_ALL_RED
    assert mgr.tick(4.0) == PreemptionState.RECOVERING
    assert mgr.tick(9.0) == PreemptionState.NORMAL


def test_bounded_audit_log():
    cfg = PreemptionConfig(max_audit_events=5, clearance_yellow_s=1.0, clearance_all_red_s=1.0, recovery_boost_s=1.0)
    mgr = EmergencyPreemptionManager(LANES, config=cfg, current_green_lane="north")

    t = 0.0
    for i in range(6):
        mgr.request(EmergencyRequest(f"req-{i}", lane="east", requested_at=t), now=t)
        t += 3.0
        mgr.tick(t)
        mgr.release(f"req-{i}", now=t)
        t += 2.0
        mgr.tick(t)

    assert len(mgr.audit_log) == 5
    status = mgr.status(now=t)
    assert status["audit_log_size"] == 5
    assert len(status["audit_log"]) == 5


def test_status_is_json_serializable_across_all_states():
    cfg = PreemptionConfig(clearance_yellow_s=3.0, clearance_all_red_s=1.0, recovery_boost_s=5.0)
    mgr = EmergencyPreemptionManager(LANES, config=cfg, current_green_lane="north")

    snapshots = [mgr.status(now=0.0)]  # NORMAL
    mgr.request(EmergencyRequest("amb-json", lane="east", requested_at=1.0), now=1.0)
    snapshots.append(mgr.status(now=2.0))  # CLEARING_YELLOW
    mgr.tick(4.0)
    snapshots.append(mgr.status(now=4.5))  # CLEARING_ALL_RED
    mgr.tick(5.0)
    mgr.request(EmergencyRequest("amb-queued", lane="west", priority=1, requested_at=6.0), now=6.0)
    snapshots.append(mgr.status(now=7.0))  # PREEMPT_GREEN with queued request
    mgr.release("amb-queued", now=7.5)
    mgr.release("amb-json", now=10.0)
    snapshots.append(mgr.status(now=11.0))  # RECOVERING
    mgr.tick(15.0)
    snapshots.append(mgr.status(now=16.0))  # NORMAL

    expected_states = [
        "NORMAL",
        "CLEARING_YELLOW",
        "CLEARING_ALL_RED",
        "PREEMPT_GREEN",
        "RECOVERING",
        "NORMAL",
    ]
    assert [s["state"] for s in snapshots] == expected_states

    for snap in snapshots:
        encoded = json.dumps(snap)
        decoded = json.loads(encoded)
        assert decoded == snap


def test_validation_errors():
    with pytest.raises(ValueError, match="at least one lane"):
        EmergencyPreemptionManager([])
    with pytest.raises(ValueError, match="duplicate lane"):
        EmergencyPreemptionManager(["north", "north"])
    with pytest.raises(ValueError, match="unknown lane"):
        EmergencyPreemptionManager(LANES, current_green_lane="up")

    with pytest.raises(ValueError, match="max_hold_s"):
        PreemptionConfig(max_hold_s=0.0)
    with pytest.raises(ValueError, match="min_hold_s"):
        PreemptionConfig(min_hold_s=20.0, max_hold_s=10.0)
    with pytest.raises(ValueError, match="max_audit_events"):
        PreemptionConfig(max_audit_events=0)

    with pytest.raises(ValueError, match="request_id"):
        EmergencyRequest("", lane="north")
    with pytest.raises(ValueError, match="priority"):
        EmergencyRequest("r1", lane="north", priority=-1)

    mgr = EmergencyPreemptionManager(LANES, current_green_lane="north")
    with pytest.raises(ValueError, match="unknown lane"):
        mgr.request(EmergencyRequest("r-bad", lane="diagonal"), now=0.0)

    mgr.request(EmergencyRequest("r-dup", lane="north"), now=0.0)
    with pytest.raises(ValueError, match="duplicate request_id"):
        mgr.request(EmergencyRequest("r-dup", lane="east"), now=1.0)
