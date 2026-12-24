from __future__ import annotations

import json

import pytest

from signal_control.failsafe_mode import (
    FailsafeConfig,
    FailsafeState,
    SignalConflictMonitor,
)

LANES = ("north", "east", "south", "west")


def make_monitor(**config_overrides) -> SignalConflictMonitor:
    config = FailsafeConfig(**config_overrides)
    return SignalConflictMonitor(LANES, config=config)


def test_normal_non_conflicting_states_stay_normal():
    monitor = make_monitor()

    assert (
        monitor.check_signal_states(
            {"north": "GREEN", "east": "RED", "south": "RED", "west": "RED"},
            now=10.0,
        )
        == FailsafeState.NORMAL
    )
    assert (
        monitor.check_signal_states(
            {"north": {"state": "YELLOW", "remaining": 2.0}, "east": {"state": "RED"}},
            now=11.0,
        )
        == FailsafeState.NORMAL
    )
    assert (
        monitor.check_signal_states(
            {"north": "RED", "east": "RED", "south": "RED", "west": "RED"},
            now=12.0,
        )
        == FailsafeState.NORMAL
    )
    assert monitor.is_latched is False
    assert monitor.lamp_outputs(now=12.0) == {lane: "NORMAL" for lane in LANES}


def test_conflict_detection_two_simultaneous_greens_latches_failsafe():
    monitor = make_monitor(all_red_transition_s=2.0)

    state = monitor.check_signal_states(
        {"north": "GREEN", "east": "GREEN", "south": "RED", "west": "RED"},
        now=100.0,
    )
    assert state == FailsafeState.ALL_RED_HOLD
    assert monitor.is_latched is True
    assert monitor.lamp_outputs(now=100.0) == {lane: "ALL_RED" for lane in LANES}

    snapshot = monitor.status(now=100.5)
    assert snapshot["state"] == "ALL_RED_HOLD"
    assert snapshot["healthy"] is False
    assert snapshot["latched"] is True
    assert snapshot["trip_trigger"] == "conflict"
    assert "north=GREEN" in snapshot["trip_reason"]
    assert "east=GREEN" in snapshot["trip_reason"]


def test_conflict_detection_green_and_yellow_latches_failsafe():
    monitor = make_monitor(all_red_transition_s=2.0)

    state = monitor.check_signal_states(
        {"north": "GREEN", "east": "RED", "south": "YELLOW", "west": "RED"},
        now=50.0,
    )
    assert state == FailsafeState.ALL_RED_HOLD
    assert monitor.is_latched is True
    assert monitor.lamp_outputs(now=52.0) == {lane: "FLASH_RED_ON" for lane in LANES}
    assert monitor.state == FailsafeState.FLASHING_RED


def test_heartbeat_watchdog_triggers_after_timeout():
    monitor = make_monitor(heartbeat_timeout_s=10.0, all_red_transition_s=2.0)

    assert monitor.heartbeat(now=100.0) == FailsafeState.NORMAL
    assert monitor.check_watchdog(now=105.0) == FailsafeState.NORMAL
    assert monitor.check_watchdog(now=110.0) == FailsafeState.NORMAL  # exact boundary does not exceed

    assert monitor.heartbeat(now=110.0) == FailsafeState.NORMAL
    assert monitor.check_watchdog(now=119.5) == FailsafeState.NORMAL

    state = monitor.check_watchdog(now=120.1)
    assert state == FailsafeState.ALL_RED_HOLD
    assert monitor.is_latched is True
    assert monitor.status(now=120.1)["trip_trigger"] == "watchdog_timeout"


def test_consecutive_fault_threshold_triggers_failsafe():
    monitor = make_monitor(max_consecutive_faults=3, all_red_transition_s=2.0)

    assert monitor.record_fault("camera frame timeout", now=1.0) == FailsafeState.NORMAL
    assert monitor.record_fault("detector exception", now=2.0) == FailsafeState.NORMAL
    assert monitor.is_latched is False

    # Clearing consecutive faults before reaching the threshold resets the streak
    monitor.clear_consecutive_faults()
    assert monitor.record_fault("transient read error", now=3.0) == FailsafeState.NORMAL
    assert monitor.record_fault("transient read error", now=4.0) == FailsafeState.NORMAL
    assert monitor.is_latched is False

    state = monitor.record_fault("persistent sensor failure", now=5.0)
    assert state == FailsafeState.ALL_RED_HOLD
    assert monitor.is_latched is True

    snapshot = monitor.status(now=5.0)
    assert snapshot["trip_trigger"] == "consecutive_faults"
    assert snapshot["consecutive_faults"] == 3
    assert len(snapshot["fault_history"]) == 5


def test_all_red_hold_to_flashing_red_transition_and_duty_cycle():
    monitor = make_monitor(all_red_transition_s=2.0, flash_period_s=1.0)

    monitor.check_signal_states({"north": "GREEN", "west": "GREEN"}, now=10.0)

    # During ALL_RED_HOLD: [10.0, 12.0)
    assert monitor.lamp_outputs(now=10.0) == {lane: "ALL_RED" for lane in LANES}
    assert monitor.lamp_outputs(now=11.99) == {lane: "ALL_RED" for lane in LANES}
    assert monitor.state == FailsafeState.ALL_RED_HOLD

    # Transition to FLASHING_RED at t=12.0, 50% duty cycle with period=1.0s
    assert monitor.lamp_outputs(now=12.0) == {lane: "FLASH_RED_ON" for lane in LANES}
    assert monitor.state == FailsafeState.FLASHING_RED
    assert monitor.lamp_outputs(now=12.25) == {lane: "FLASH_RED_ON" for lane in LANES}
    assert monitor.lamp_outputs(now=12.49) == {lane: "FLASH_RED_ON" for lane in LANES}

    assert monitor.lamp_outputs(now=12.50) == {lane: "FLASH_RED_OFF" for lane in LANES}
    assert monitor.lamp_outputs(now=12.75) == {lane: "FLASH_RED_OFF" for lane in LANES}
    assert monitor.lamp_outputs(now=12.99) == {lane: "FLASH_RED_OFF" for lane in LANES}

    # Next full cycle
    assert monitor.lamp_outputs(now=13.0) == {lane: "FLASH_RED_ON" for lane in LANES}
    assert monitor.lamp_outputs(now=13.5) == {lane: "FLASH_RED_OFF" for lane in LANES}
    assert monitor.lamp_outputs(now=14.0) == {lane: "FLASH_RED_ON" for lane in LANES}


def test_latched_failsafe_ignores_automatic_recovery_until_operator_reset():
    monitor = make_monitor(heartbeat_timeout_s=5.0, all_red_transition_s=2.0)

    monitor.check_signal_states({"north": "GREEN", "east": "GREEN"}, now=0.0)
    assert monitor.is_latched is True

    # Valid signal states, fresh heartbeats, and fault clear do NOT unlatch
    assert (
        monitor.check_signal_states(
            {"north": "RED", "east": "RED", "south": "RED", "west": "RED"},
            now=1.0,
        )
        == FailsafeState.ALL_RED_HOLD
    )
    assert monitor.heartbeat(now=2.0) == FailsafeState.FLASHING_RED
    monitor.clear_consecutive_faults()
    assert monitor.check_watchdog(now=2.5) == FailsafeState.FLASHING_RED
    assert monitor.is_latched is True
    assert monitor.lamp_outputs(now=2.5) == {lane: "FLASH_RED_OFF" for lane in LANES}

    # Explicit operator reset clears the latch and records an audit entry
    audit_entry = monitor.reset(
        operator="operator.jane",
        reason="verified controller cabinet and cleared relay fault",
        now=3.0,
    )
    assert audit_entry["action"] == "failsafe_reset"
    assert audit_entry["operator"] == "operator.jane"
    assert audit_entry["reason"] == "verified controller cabinet and cleared relay fault"
    assert audit_entry["previous_state"] == "FLASHING_RED"
    assert audit_entry["was_latched"] is True

    assert monitor.state == FailsafeState.NORMAL
    assert monitor.is_latched is False
    assert monitor.lamp_outputs(now=3.0) == {lane: "NORMAL" for lane in LANES}
    # Watchdog baseline is refreshed on reset so immediate check stays NORMAL
    assert monitor.check_watchdog(now=4.0) == FailsafeState.NORMAL


@pytest.mark.parametrize(
    ("operator", "reason"),
    [
        ("", "valid reason"),
        ("   ", "valid reason"),
        (None, "valid reason"),
        ("operator.jane", ""),
        ("operator.jane", "   \t\n"),
        ("operator.jane", None),
    ],
)
def test_invalid_reset_is_rejected_and_keeps_latch(operator, reason):
    monitor = make_monitor(all_red_transition_s=2.0)
    monitor.check_signal_states({"north": "GREEN", "south": "GREEN"}, now=10.0)
    assert monitor.is_latched is True

    with pytest.raises(ValueError):
        monitor.reset(operator, reason, now=15.0)

    # State remains latched and no audit entry is recorded
    assert monitor.is_latched is True
    assert monitor.lamp_outputs(now=15.0) == {lane: "FLASH_RED_ON" for lane in LANES}
    assert monitor.status(now=15.0)["audit_log"] == []


def test_status_is_json_serializable_and_captures_history():
    monitor = make_monitor(heartbeat_timeout_s=10.0, all_red_transition_s=2.0, flash_period_s=1.0)
    monitor.heartbeat(now=100.0)
    monitor.record_fault("sensor glitch", now=101.0)
    monitor.check_signal_states({"east": "GREEN", "west": "YELLOW"}, now=102.0)
    monitor.reset("admin", "inspected intersection", now=105.0)

    snapshot = monitor.status(now=106.0)
    encoded = json.dumps(snapshot)
    decoded = json.loads(encoded)

    assert decoded["state"] == "NORMAL"
    assert decoded["healthy"] is True
    assert decoded["latched"] is False
    assert decoded["lanes"] == list(LANES)
    assert decoded["heartbeat_age_s"] == pytest.approx(1.0)
    assert len(decoded["fault_history"]) == 2
    assert len(decoded["audit_log"]) == 1
    assert decoded["audit_log"][0]["operator"] == "admin"


def test_validation_errors():
    with pytest.raises(ValueError):
        FailsafeConfig(heartbeat_timeout_s=0)
    with pytest.raises(ValueError):
        FailsafeConfig(all_red_transition_s=-1.0)
    with pytest.raises(ValueError):
        FailsafeConfig(flash_period_s=0)
    with pytest.raises(ValueError):
        FailsafeConfig(max_consecutive_faults=0)
    with pytest.raises(ValueError):
        SignalConflictMonitor([])

    monitor = make_monitor()
    with pytest.raises(ValueError, match="unknown lane"):
        monitor.check_signal_states({"up": "GREEN"}, now=0.0)
