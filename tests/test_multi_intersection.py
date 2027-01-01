from __future__ import annotations

import json
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from signal_control.multi_intersection import MultiIntersectionSignalManager


def test_crud_lifecycle_and_readd():
    mgr = MultiIntersectionSignalManager()
    assert mgr.list_intersections() == []
    assert len(mgr) == 0
    assert "alpha" not in mgr

    mgr.add_intersection("alpha", ["north", "south"])
    mgr.add_intersection("beta", ["east", "west", "ramp"])

    assert mgr.list_intersections() == ["alpha", "beta"]
    assert len(mgr) == 2
    assert "alpha" in mgr
    assert "beta" in mgr

    # Mutating returned list must not affect internal registry.
    listed = mgr.list_intersections()
    listed.append("gamma")
    assert mgr.list_intersections() == ["alpha", "beta"]

    assert mgr.remove_intersection("alpha") is True
    assert mgr.remove_intersection("alpha") is False
    assert mgr.list_intersections() == ["beta"]
    assert "alpha" not in mgr

    # Re-adding a previously removed ID succeeds with fresh isolated state.
    mgr.add_intersection("alpha", ["in", "out"], min_green=4)
    assert mgr.list_intersections() == ["beta", "alpha"]
    assert mgr.get_status("alpha", now=0.0)["min_green"] == 4.0


@pytest.mark.parametrize(
    "bad_id,lanes",
    [
        ("", ["north"]),
        ("   ", ["north"]),
        ("site-1", []),
        ("site-1", {}),
        ("site-1", "north"),
        ("site-1", ["north", "north"]),
        ("site-1", ["north", ""]),
        ("site-1", ["north", "   "]),
    ],
)
def test_add_intersection_validation_rejects_invalid_inputs(bad_id, lanes):
    mgr = MultiIntersectionSignalManager()
    with pytest.raises(ValueError):
        mgr.add_intersection(bad_id, lanes)


def test_duplicate_intersection_id_is_rejected():
    mgr = MultiIntersectionSignalManager()
    mgr.add_intersection("main-1st", ["north", "south"])
    with pytest.raises(ValueError, match="already exists"):
        mgr.add_intersection("main-1st", ["east", "west"])


def test_unknown_intersection_raises_key_error():
    mgr = MultiIntersectionSignalManager()
    mgr.add_intersection("known", ["north", "south"])

    with pytest.raises(KeyError):
        mgr.update("missing", {"north": 5}, now=10.0)
    with pytest.raises(KeyError):
        mgr.force_green("missing", "north", duration=15, now=10.0)
    with pytest.raises(KeyError):
        mgr.handle_emergency_vehicle("missing", "north", "AMBULANCE", duration=15, now=10.0)
    with pytest.raises(KeyError):
        mgr.clear_emergency("missing", now=10.0)
    with pytest.raises(KeyError):
        mgr.get_status("missing", now=10.0)


def test_complete_state_isolation_on_force_green_and_emergency():
    mgr = MultiIntersectionSignalManager()
    mgr.add_intersection("site-A", ["north", "east", "south", "west"], min_green=8, yellow=3, all_red=1)
    mgr.add_intersection("site-B", ["north", "east", "south", "west"], min_green=8, yellow=3, all_red=1)

    mgr.update("site-A", {"north": 10, "east": 1, "south": 0, "west": 0}, now=100.0)
    mgr.update("site-B", {"north": 1, "east": 1, "south": 9, "west": 0}, now=100.0)

    status_a = mgr.get_status("site-A", now=100.0)
    status_b = mgr.get_status("site-B", now=100.0)
    assert status_a["green_lane"] == "north"
    assert status_b["green_lane"] == "south"

    # Force green on site-A must not affect site-B.
    mgr.force_green("site-A", "west", duration=20, now=102.0)
    status_a = mgr.get_status("site-A", now=103.0)
    status_b = mgr.get_status("site-B", now=103.0)

    assert status_a["green_lane"] == "west"
    assert status_a["phase"] == "GREEN"
    assert status_a["emergency"] is True
    assert status_a["emergency_lane"] == "west"

    assert status_b["green_lane"] == "south"
    assert status_b["phase"] == "GREEN"
    assert status_b["emergency"] is False
    assert status_b["emergency_lane"] is None

    # Clear emergency on site-A transitions only site-A to YELLOW.
    mgr.clear_emergency("site-A", now=104.0)
    status_a = mgr.get_status("site-A", now=104.0)
    status_b = mgr.get_status("site-B", now=104.0)
    assert status_a["phase"] == "YELLOW"
    assert status_a["emergency"] is False
    assert status_b["phase"] == "GREEN"
    assert status_b["green_lane"] == "south"

    # Emergency vehicle on site-B must not affect site-A.
    mgr.handle_emergency_vehicle("site-B", "east", vehicle_type="FIRE_TRUCK", duration=25, now=105.0)
    status_a = mgr.get_status("site-A", now=105.0)
    status_b = mgr.get_status("site-B", now=105.0)
    assert status_b["green_lane"] == "east"
    assert status_b["emergency"] is True
    assert status_b["emergency_lane"] == "east"
    assert status_a["phase"] == "YELLOW"
    assert status_a["emergency"] is False


def test_independent_lane_topologies_and_controller_configs():
    events_t = []
    mgr = MultiIntersectionSignalManager()

    # 2-lane shuttle with dict lane definitions and custom timing.
    mgr.add_intersection(
        "bridge",
        {"inbound": {"region": [[0, 0], [1, 0], [1, 1], [0, 1]]}, "outbound": {"region": [[0, 0], [1, 0], [1, 1], [0, 1]]}},
        min_green=5,
        yellow=2,
        all_red=1,
    )
    # 3-lane T-junction with callback.
    mgr.add_intersection(
        "t-junction",
        ["stem", "left", "right"],
        min_green=12,
        max_green=60,
        on_change=lambda *args: events_t.append(args),
    )
    # 4-lane non-adaptive round-robin junction.
    mgr.add_intersection(
        "roundabout-feed",
        ["n", "e", "s", "w"],
        adaptive=False,
        min_green=3,
        yellow=1,
        all_red=0,
    )

    mgr.update("bridge", {"inbound": 7, "outbound": 1}, now=0.0)
    mgr.update("t-junction", {"lane_counts": {"stem": 2, "left": 8, "right": 3}}, now=0.0)
    mgr.update("roundabout-feed", {"n": 0, "e": 50, "s": 0, "w": 0}, now=0.0)

    all_statuses = mgr.get_all_statuses(now=0.0)
    assert set(all_statuses.keys()) == {"bridge", "t-junction", "roundabout-feed"}

    assert set(all_statuses["bridge"]["signals"].keys()) == {"inbound", "outbound"}
    assert all_statuses["bridge"]["green_lane"] == "inbound"
    assert all_statuses["bridge"]["min_green"] == 5.0

    assert set(all_statuses["t-junction"]["signals"].keys()) == {"stem", "left", "right"}
    assert all_statuses["t-junction"]["green_lane"] == "left"
    assert all_statuses["t-junction"]["min_green"] == 12.0
    assert all_statuses["t-junction"]["max_green"] == 60.0
    assert len(events_t) > 0

    assert set(all_statuses["roundabout-feed"]["signals"].keys()) == {"n", "e", "s", "w"}
    # Non-adaptive mode ignores high demand on "e" and starts round-robin at index 0 ("n").
    assert all_statuses["roundabout-feed"]["green_lane"] == "n"

    # Unknown lane on a specific intersection raises ValueError without affecting others.
    with pytest.raises(ValueError, match="unknown lane"):
        mgr.force_green("bridge", "stem", duration=10, now=1.0)
    assert mgr.get_status("bridge", now=1.0)["green_lane"] == "inbound"


def test_force_green_default_duration_when_none():
    mgr = MultiIntersectionSignalManager()
    mgr.add_intersection("site-1", ["north", "south"], min_green=8)
    mgr.update("site-1", {"north": 5, "south": 1}, now=0.0)

    mgr.force_green("site-1", "south", duration=None, now=10.0)
    # Default duration is 30s, so active at t=35.0 and expired at t=41.0.
    assert mgr.get_status("site-1", now=35.0)["emergency"] is True
    assert mgr.get_status("site-1", now=35.0)["emergency_lane"] == "south"
    assert mgr.get_status("site-1", now=41.0)["emergency"] is False


def test_fleet_overview_accuracy_and_json_serializability():
    mgr = MultiIntersectionSignalManager()

    empty_overview = mgr.fleet_overview(now=0.0)
    assert empty_overview["total_intersections"] == 0
    assert empty_overview["active_emergency_count"] == 0
    assert empty_overview["active_emergencies"] == {}
    assert empty_overview["green_lanes"] == {}
    assert json.loads(json.dumps(empty_overview)) == empty_overview

    mgr.add_intersection("downtown", ["north", "south"])
    mgr.add_intersection("uptown", ["east", "west"])
    mgr.add_intersection("harbor", ["dock", "highway", "local"])

    mgr.update("downtown", {"north": 6, "south": 1}, now=100.0)
    mgr.update("uptown", {"east": 1, "west": 8}, now=100.0)
    mgr.update("harbor", {"dock": 2, "highway": 9, "local": 0}, now=100.0)

    mgr.handle_emergency_vehicle("uptown", "east", "AMBULANCE", duration=20, now=101.0)

    overview = mgr.fleet_overview(now=105.0)
    assert overview["total_intersections"] == 3
    assert overview["active_emergency_count"] == 1
    assert overview["active_emergencies"] == {"uptown": "east"}
    assert overview["green_lanes"] == {
        "downtown": "north",
        "uptown": "east",
        "harbor": "highway",
    }
    assert overview["phases"] == {
        "downtown": "GREEN",
        "uptown": "GREEN",
        "harbor": "GREEN",
    }

    encoded = json.dumps(overview)
    decoded = json.loads(encoded)
    assert decoded == overview


def test_multithreaded_concurrent_ticks_across_intersections():
    mgr = MultiIntersectionSignalManager()
    site_ids = [f"site-{i}" for i in range(6)]
    for idx, site_id in enumerate(site_ids):
        lanes = [f"lane_{idx}_a", f"lane_{idx}_b", f"lane_{idx}_c"]
        mgr.add_intersection(site_id, lanes, min_green=2, max_green=6, yellow=1, all_red=1)

    barrier = threading.Barrier(len(site_ids) + 2)
    errors: list[BaseException] = []

    def tick_site(idx: int, site_id: str) -> None:
        try:
            barrier.wait(timeout=5.0)
            lanes = [f"lane_{idx}_a", f"lane_{idx}_b", f"lane_{idx}_c"]
            for step in range(40):
                t = float(step)
                counts = {
                    lanes[0]: (step + idx) % 10,
                    lanes[1]: (step * 2 + idx) % 10,
                    lanes[2]: (step * 3) % 10,
                }
                mgr.update(site_id, counts, now=t)
                if step == 10 and idx % 2 == 0:
                    mgr.force_green(site_id, lanes[2], duration=5, now=t)
                if step == 15 and idx % 2 == 0:
                    mgr.clear_emergency(site_id, now=t)
                status = mgr.get_status(site_id, now=t)
                assert status["intersection_id"] == site_id
                assert set(status["signals"].keys()) == set(lanes)
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    def read_fleet() -> None:
        try:
            barrier.wait(timeout=5.0)
            for step in range(40):
                overview = mgr.fleet_overview(now=float(step))
                assert overview["total_intersections"] == len(site_ids)
                json.dumps(overview)
                all_statuses = mgr.get_all_statuses(now=float(step))
                assert len(all_statuses) == len(site_ids)
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    with ThreadPoolExecutor(max_workers=len(site_ids) + 2) as pool:
        futures = [pool.submit(tick_site, idx, sid) for idx, sid in enumerate(site_ids)]
        futures.append(pool.submit(read_fleet))
        futures.append(pool.submit(read_fleet))
        for fut in futures:
            fut.result()

    assert errors == []
    final_overview = mgr.fleet_overview(now=40.0)
    assert final_overview["total_intersections"] == len(site_ids)
    assert set(final_overview["green_lanes"].keys()) == set(site_ids)
