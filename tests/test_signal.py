from __future__ import annotations

import pytest

from signal_control.smart_signal import SmartSignalController


def make_controller(**signal_overrides):
    config = {
        "lanes": {
            "north": {"name": "north", "region": [[0, 0], [0.5, 0], [0.5, 0.5], [0, 0.5]]},
            "east": {"name": "east", "region": [[0.5, 0], [1, 0], [1, 0.5], [0.5, 0.5]]},
            "south": {"name": "south", "region": [[0.5, 0.5], [1, 0.5], [1, 1], [0.5, 1]]},
            "west": {"name": "west", "region": [[0, 0.5], [0.5, 0.5], [0.5, 1], [0, 1]]},
        },
        "signal": {
            "min_green": 8,
            "max_green": 45,
            "yellow": 3,
            "all_red": 1,
            "adaptive": True,
            **signal_overrides,
        },
    }
    return SmartSignalController(config)


def density(**counts):
    return {"lane_counts": counts}


def test_initial_phase_uses_highest_demand():
    controller = make_controller()
    controller.update(density(north=2, east=9, south=1, west=0), now=1000.0)
    status = controller.get_signal_status(now=1000.0)
    assert status["green_lane"] == "east"
    assert status["phase"] == "GREEN"
    assert status["signals"]["east"]["state"] == "GREEN"
    assert status["signals"]["north"]["state"] == "RED"


def test_full_phase_cycle_green_yellow_all_red_next_green():
    controller = make_controller(min_green=8, yellow=3, all_red=1)
    controller.update(density(north=9, east=5, south=0, west=0), now=1000.0)
    assert controller.phase_state == "GREEN"

    controller.update(density(north=3, east=5, south=0, west=0), now=1008.0)
    assert controller.phase_state == "YELLOW"
    assert controller.state["north"]["state"] == "YELLOW"

    controller.update(now=1011.0)
    assert controller.phase_state == "ALL_RED"
    assert all(info["state"] == "RED" for info in controller.state.values())

    controller.update(now=1012.0)
    assert controller.phase_state == "GREEN"
    assert controller.green_lane == "east"


def test_busy_lane_is_extended_up_to_max_green():
    controller = make_controller(min_green=5, max_green=15)
    controller.update(density(north=12, east=2), now=0.0)
    controller.update(density(north=12, east=2), now=4.5)
    assert controller.phase_until > 9.0
    controller.update(density(north=12, east=2), now=5.0)
    assert controller.phase_state == "GREEN"
    assert controller.green_lane == "north"


def test_empty_lane_yields_after_min_green():
    controller = make_controller(min_green=8)
    controller.update(density(north=9, east=0), now=0.0)
    controller.update(density(north=0, east=0), now=8.0)
    assert controller.phase_state == "YELLOW"


def test_emergency_priority_overrides_and_expires():
    changes = []
    controller = make_controller(min_green=8)
    controller.on_change = lambda *args: changes.append(args)
    controller.update(density(north=9, east=1), now=0.0)

    controller.handle_emergency_vehicle("east", "AMBULANCE", duration=10, now=100.0)
    status = controller.get_signal_status(now=105.0)
    assert status["phase"] == "GREEN"
    assert status["green_lane"] == "east"
    assert status["emergency"] is True
    assert status["emergency_lane"] == "east"

    controller.update(density(north=2, east=2), now=111.0)
    assert controller.phase_state == "YELLOW"
    controller.update(now=114.0)
    assert controller.phase_state == "ALL_RED"
    controller.update(now=115.0)
    assert controller.phase_state == "GREEN"
    assert controller.get_signal_status(now=115.0)["emergency"] is False

    states = [event[2] for event in changes]  # (lane, previous, new, reason, duration)
    assert "GREEN" in states and "YELLOW" in states


def test_manual_clear_moves_to_yellow():
    controller = make_controller(min_green=8)
    controller.update(density(north=9), now=0.0)
    controller.force_green("west", duration=30, now=100.0)
    assert controller.phase_state == "GREEN"
    assert controller.green_lane == "west"
    controller.clear_emergency(now=120.0)
    assert controller.phase_state == "YELLOW"
    assert controller.state["west"]["state"] == "YELLOW"


def test_unknown_lane_is_rejected():
    controller = make_controller()
    with pytest.raises(ValueError, match="unknown lane"):
        controller.force_green("up", duration=10)
    assert controller._initialized is False
    controller.update(density(north=1, east=9, south=0, west=0), now=100.0)
    assert controller.green_lane == "east"


def test_force_green_and_emergency_before_first_update_are_preserved():
    manual_controller = make_controller(min_green=8)
    manual_controller.force_green("west", duration=30.0, now=100.0)
    manual_controller.update(density(north=15, east=10, south=5, west=0), now=101.0)
    manual_status = manual_controller.get_signal_status(now=101.0)
    assert manual_status["phase"] == "GREEN"
    assert manual_status["green_lane"] == "west"
    assert manual_status["signals"]["west"]["state"] == "GREEN"
    assert manual_status["emergency"] is True
    assert manual_status["emergency_lane"] == "west"

    emergency_controller = make_controller(min_green=8)
    emergency_controller.handle_emergency_vehicle("south", "AMBULANCE", duration=25.0, now=200.0)
    emergency_controller.update(density(north=20, east=12, south=0, west=3), now=202.0)
    emergency_status = emergency_controller.get_signal_status(now=202.0)
    assert emergency_status["phase"] == "GREEN"
    assert emergency_status["green_lane"] == "south"
    assert emergency_status["signals"]["south"]["state"] == "GREEN"
    assert emergency_status["emergency"] is True
    assert emergency_status["emergency_lane"] == "south"


def test_non_adaptive_mode_round_robins():
    controller = make_controller(adaptive=False, min_green=2, yellow=1, all_red=0)
    controller.update(density(north=0, east=100), now=0.0)
    first = controller.green_lane
    controller.update(now=2.0)   # -> yellow
    controller.update(now=3.0)   # -> all red (0s) then immediately next
    controller.update(now=3.0)
    second = controller.green_lane
    assert first != second or len(controller.lanes) == 1


def test_force_green_synchronizes_30s_deadline_status_and_draw(monkeypatch):
    import cv2
    import numpy as np

    controller = make_controller(min_green=8)
    controller.update(density(north=2, east=9), now=100.0)

    controller.force_green("north", duration=30.0, now=105.0)
    assert controller.phase_until == pytest.approx(135.0)
    assert controller.state["north"]["remaining"] == pytest.approx(30.0)

    status_start = controller.get_signal_status(now=105.0)
    assert status_start["emergency"] is True
    assert status_start["emergency_lane"] == "north"
    assert status_start["emergency_remaining"] == pytest.approx(30.0)
    assert status_start["signals"]["north"]["state"] == "GREEN"
    assert status_start["signals"]["north"]["remaining"] == pytest.approx(30.0)

    status_mid = controller.get_signal_status(now=115.5)
    assert status_mid["emergency"] is True
    assert status_mid["emergency_remaining"] == pytest.approx(19.5)
    assert status_mid["signals"]["north"]["remaining"] == pytest.approx(19.5)

    drawn_texts = []
    orig_put_text = cv2.putText

    def capture_text(img, text, *args, **kwargs):
        drawn_texts.append(text)
        return orig_put_text(img, text, *args, **kwargs)

    monkeypatch.setattr(cv2, "putText", capture_text)
    frame = np.zeros((160, 320, 3), dtype=np.uint8)
    controller.draw_signal_status(frame)
    assert any("NORTH" in t and "GREEN" in t and "30s" in t for t in drawn_texts), drawn_texts


def test_force_green_before_initial_update_preserves_override():
    controller = make_controller(min_green=8)
    controller.force_green("north", duration=30.0, now=50.0)
    controller.update(density(north=0, east=12), now=52.0)

    status = controller.get_signal_status(now=52.0)
    assert status["emergency"] is True
    assert status["emergency_lane"] == "north"
    assert status["green_lane"] == "north"
    assert status["emergency_remaining"] == pytest.approx(28.0)
    assert status["signals"]["north"]["remaining"] == pytest.approx(28.0)


def test_handle_emergency_vehicle_and_clear_transition():
    controller = make_controller(min_green=8, yellow=3, all_red=1)
    controller.update(density(north=5, east=2), now=0.0)

    controller.handle_emergency_vehicle("south", "AMBULANCE", duration=30.0, now=10.0)
    status = controller.get_signal_status(now=12.0)
    assert status["emergency"] is True
    assert status["emergency_lane"] == "south"
    assert status["emergency_remaining"] == pytest.approx(28.0)
    assert status["signals"]["south"]["remaining"] == pytest.approx(28.0)

    controller.clear_emergency(now=15.0)
    cleared = controller.get_signal_status(now=15.0)
    assert cleared["emergency"] is False
    assert cleared["emergency_lane"] is None
    assert cleared["emergency_remaining"] == 0.0
    assert cleared["phase"] == "YELLOW"
    assert cleared["signals"]["south"]["state"] == "YELLOW"
    assert cleared["signals"]["south"]["remaining"] == pytest.approx(3.0)

    controller.update(now=18.0)
    assert controller.phase_state == "ALL_RED"
    controller.update(now=19.0)
    assert controller.phase_state == "GREEN"
    assert controller.green_lane != "south"

