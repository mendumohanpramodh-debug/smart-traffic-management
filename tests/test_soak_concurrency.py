"""Multi-threaded SQLite WAL and signal controller soak/concurrency invariant tests.

Strictly isolated from cv2, PyYAML, numpy, and YOLO weights so the suite can
run standalone with ``pytest --noconftest tests/test_soak_concurrency.py -v``.
"""

from __future__ import annotations

import sqlite3
import threading
import time
from typing import Any

from core.db import Database
from signal_control.smart_signal import SmartSignalController

LANES = ("north", "east", "south", "west")
VALID_LANE_STATES = frozenset({"GREEN", "YELLOW", "RED"})
VALID_PHASES = frozenset({"GREEN", "YELLOW", "ALL_RED"})


def _assert_signal_safety_invariant(snapshot: dict[str, Any], lanes: tuple[str, ...] = LANES) -> None:
    """Assert single-green safety and phase consistency on a signal status snapshot."""
    signals = snapshot["signals"]
    assert set(signals.keys()) == set(lanes), f"unexpected lanes: {signals.keys()}"

    green_lanes: list[str] = []
    yellow_lanes: list[str] = []
    for lane, info in signals.items():
        state = info["state"]
        assert state in VALID_LANE_STATES, f"invalid state {state!r} for lane {lane!r}"
        assert info["remaining"] >= 0.0, f"negative remaining time for lane {lane!r}: {info}"
        if state == "GREEN":
            green_lanes.append(lane)
        elif state == "YELLOW":
            yellow_lanes.append(lane)

    # Core traffic-safety invariant: never more than one non-RED lane at once.
    assert len(green_lanes) <= 1, f"multiple GREEN lanes detected: {green_lanes} in {snapshot}"
    assert len(yellow_lanes) <= 1, f"multiple YELLOW lanes detected: {yellow_lanes} in {snapshot}"
    assert len(green_lanes) + len(yellow_lanes) <= 1, (
        f"simultaneous GREEN ({green_lanes}) and YELLOW ({yellow_lanes}) in {snapshot}"
    )

    phase = snapshot["phase"]
    assert phase in VALID_PHASES, f"invalid phase {phase!r}"
    if phase == "GREEN":
        assert len(green_lanes) == 1 and not yellow_lanes, f"phase=GREEN mismatch: {snapshot}"
        assert snapshot["green_lane"] == green_lanes[0], f"green_lane mismatch: {snapshot}"
    elif phase == "YELLOW":
        assert len(yellow_lanes) == 1 and not green_lanes, f"phase=YELLOW mismatch: {snapshot}"
        assert snapshot["green_lane"] == yellow_lanes[0], f"yellow lane mismatch: {snapshot}"
    elif phase == "ALL_RED":
        assert not green_lanes and not yellow_lanes, f"phase=ALL_RED mismatch: {snapshot}"


def _make_controller(on_change=None) -> SmartSignalController:
    config = {
        "lanes": list(LANES),
        "signal": {
            "min_green": 0.04,
            "max_green": 0.12,
            "yellow": 0.02,
            "all_red": 0.01,
            "adaptive": True,
        },
    }
    return SmartSignalController(config, on_change=on_change)


def test_sqlite_wal_concurrent_writers_and_readers_soak(tmp_path) -> None:
    """Concurrent SQLite WAL writers and readers must not lock, lose rows, or corrupt the DB."""
    db_path = tmp_path / "soak_wal.db"
    db = Database(db_path, summary_cache_ttl=0.02)

    try:
        with db._connect() as conn:
            journal_mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        assert str(journal_mode).lower() == "wal"

        # Bounded soak: 4 writer threads * 25 ops = 100 write operations + 3 reader threads * 25 ops = 75 reads.
        ops_per_writer = 25
        ops_per_reader = 25
        num_threads = 7
        barrier = threading.Barrier(num_threads)

        errors: list[BaseException] = []
        errors_lock = threading.Lock()
        read_samples = {"summary": 0, "violations": 0, "lane_metrics": 0}
        samples_lock = threading.Lock()

        def record_error(exc: BaseException) -> None:
            with errors_lock:
                errors.append(exc)

        def metrics_writer() -> None:
            try:
                barrier.wait(timeout=5.0)
                for i in range(ops_per_writer):
                    counts = {lane: (i + idx) % 12 for idx, lane in enumerate(LANES)}
                    levels = {lane: "HIGH" if counts[lane] >= 8 else "LIGHT" for lane in LANES}
                    db.log_lane_metrics(counts, levels)
            except BaseException as exc:  # pragma: no cover
                record_error(exc)

        def violation_writer() -> None:
            try:
                barrier.wait(timeout=5.0)
                for i in range(ops_per_writer):
                    vtype = "RED_LIGHT" if i % 2 == 0 else "FOOTPATH"
                    lane = LANES[i % len(LANES)]
                    row_id = db.log_violation(
                        vtype,
                        lane_id=lane,
                        vehicle_class="car",
                        confidence=0.88,
                        bbox=[10, 20, 100, 120],
                        details={"seq": i},
                    )
                    assert row_id > 0
            except BaseException as exc:  # pragma: no cover
                record_error(exc)

        def signal_writer() -> None:
            try:
                barrier.wait(timeout=5.0)
                states = ("GREEN", "YELLOW", "RED")
                for i in range(ops_per_writer):
                    lane = LANES[i % len(LANES)]
                    prev_state = states[i % len(states)]
                    next_state = states[(i + 1) % len(states)]
                    db.log_signal_event(
                        lane,
                        next_state,
                        previous_state=prev_state,
                        reason=f"soak-{i}",
                        duration=5.0,
                    )
            except BaseException as exc:  # pragma: no cover
                record_error(exc)

        def audit_writer() -> None:
            try:
                barrier.wait(timeout=5.0)
                for i in range(ops_per_writer):
                    db.audit(
                        username="operator",
                        role="operator",
                        action="override" if i % 2 == 0 else "status_check",
                        detail=f"op={i}",
                        ip="127.0.0.1",
                    )
            except BaseException as exc:  # pragma: no cover
                record_error(exc)

        def summary_reader() -> None:
            try:
                barrier.wait(timeout=5.0)
                for _ in range(ops_per_reader):
                    s = db.summary(hours=24)
                    assert s["window_hours"] == 24
                    assert s["violations"] >= 0
                    assert s["signal_changes"] >= 0
                    assert isinstance(s["violations_by_type"], dict)
                    assert isinstance(s["average_lane_counts"], dict)
                    with samples_lock:
                        read_samples["summary"] += 1
            except BaseException as exc:  # pragma: no cover
                record_error(exc)

        def recent_reader() -> None:
            try:
                barrier.wait(timeout=5.0)
                for _ in range(ops_per_reader):
                    recent_v = db.recent_violations(limit=20)
                    recent_s = db.recent_signals(limit=20)
                    recent_a = db.recent_audit(limit=20)
                    assert isinstance(recent_v, list)
                    assert isinstance(recent_s, list)
                    assert isinstance(recent_a, list)
                    with samples_lock:
                        read_samples["violations"] += 1
            except BaseException as exc:  # pragma: no cover
                record_error(exc)

        def lane_metrics_reader() -> None:
            try:
                barrier.wait(timeout=5.0)
                for _ in range(ops_per_reader):
                    with db._connect() as conn:
                        rows = conn.execute(
                            "SELECT lane_id, vehicle_count, density_level "
                            "FROM lane_metrics ORDER BY id DESC LIMIT 4"
                        ).fetchall()
                    assert len(rows) <= 4
                    assert db.violation_count(hours=24) >= 0
                    with samples_lock:
                        read_samples["lane_metrics"] += 1
            except BaseException as exc:  # pragma: no cover
                record_error(exc)

        threads = [
            threading.Thread(target=metrics_writer, name="soak-metrics-writer"),
            threading.Thread(target=violation_writer, name="soak-violation-writer"),
            threading.Thread(target=signal_writer, name="soak-signal-writer"),
            threading.Thread(target=audit_writer, name="soak-audit-writer"),
            threading.Thread(target=summary_reader, name="soak-summary-reader"),
            threading.Thread(target=recent_reader, name="soak-recent-reader"),
            threading.Thread(target=lane_metrics_reader, name="soak-lane-metrics-reader"),
        ]

        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10.0)
            assert not t.is_alive(), f"thread {t.name} did not finish within timeout"

        # Zero sqlite3.OperationalError: database is locked and zero uncaught thread errors.
        locked_errors = [e for e in errors if isinstance(e, sqlite3.OperationalError)]
        assert not locked_errors, f"SQLite OperationalError(s) observed: {locked_errors}"
        assert not errors, f"Uncaught thread error(s) observed: {errors}"

        assert read_samples == {
            "summary": ops_per_reader,
            "violations": ops_per_reader,
            "lane_metrics": ops_per_reader,
        }

        # Exact row-count conservation across all tables.
        expected_lane_metric_rows = ops_per_writer * len(LANES)
        with db._connect() as conn:
            lane_metrics_count = conn.execute("SELECT COUNT(*) FROM lane_metrics").fetchone()[0]
            violations_count = conn.execute("SELECT COUNT(*) FROM violations").fetchone()[0]
            signal_events_count = conn.execute("SELECT COUNT(*) FROM signal_events").fetchone()[0]
            audit_log_count = conn.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0]
            integrity_rows = conn.execute("PRAGMA integrity_check").fetchall()

        assert lane_metrics_count == expected_lane_metric_rows
        assert violations_count == ops_per_writer
        assert signal_events_count == ops_per_writer
        assert audit_log_count == ops_per_writer

        # Database API read methods reflect exact conserved totals.
        final_summary = db.summary(hours=24)
        assert final_summary["violations"] == ops_per_writer
        assert final_summary["signal_changes"] == ops_per_writer
        assert db.violation_count(hours=24) == ops_per_writer
        assert set(final_summary["average_lane_counts"].keys()) == set(LANES)
        assert len(db.recent_violations(limit=ops_per_writer + 10)) == ops_per_writer
        assert len(db.recent_signals(limit=ops_per_writer + 10)) == ops_per_writer
        assert len(db.recent_audit(limit=ops_per_writer + 10)) == ops_per_writer

        # SQLite integrity check must return ok.
        assert [row[0] for row in integrity_rows] == ["ok"]
    finally:
        db.close()


def test_signal_controller_concurrent_updates_overrides_and_reads() -> None:
    """Concurrent update(), force_green(), emergency calls, and reads must preserve single-green safety."""
    events: list[tuple[str, str, str, str, float | None]] = []
    events_lock = threading.Lock()

    def on_change(lane: str, previous: str, new: str, reason: str, duration: float | None) -> None:
        with events_lock:
            events.append((lane, previous, new, reason, duration))

    controller = _make_controller(on_change=on_change)
    controller.update({"lane_counts": {"north": 5, "east": 2, "south": 1, "west": 0}})
    _assert_signal_safety_invariant(controller.get_signal_status())

    num_threads = 5
    barrier = threading.Barrier(num_threads)
    errors: list[BaseException] = []
    errors_lock = threading.Lock()
    snapshots_checked = 0
    snapshots_lock = threading.Lock()

    def record_error(exc: BaseException) -> None:
        with errors_lock:
            errors.append(exc)

    def adaptive_updater() -> None:
        try:
            barrier.wait(timeout=5.0)
            for i in range(60):
                counts = {lane: (i * 3 + idx * 2) % 14 for idx, lane in enumerate(LANES)}
                controller.update({"lane_counts": counts})
                time.sleep(0.002)
        except BaseException as exc:  # pragma: no cover
            record_error(exc)

    def force_green_driver() -> None:
        try:
            barrier.wait(timeout=5.0)
            for i in range(30):
                lane = LANES[i % len(LANES)]
                controller.force_green(lane, duration=1.0, reason=f"operator-{i}")
                time.sleep(0.003)
        except BaseException as exc:  # pragma: no cover
            record_error(exc)

    def emergency_driver() -> None:
        try:
            barrier.wait(timeout=5.0)
            for i in range(30):
                lane = LANES[(i + 2) % len(LANES)]
                controller.handle_emergency_vehicle(lane, "AMBULANCE", duration=1.0)
                time.sleep(0.002)
                controller.clear_emergency()
                time.sleep(0.002)
        except BaseException as exc:  # pragma: no cover
            record_error(exc)

    def status_reader() -> None:
        nonlocal snapshots_checked
        try:
            barrier.wait(timeout=5.0)
            local_count = 0
            for _ in range(100):
                snap = controller.get_signal_status()
                _assert_signal_safety_invariant(snap)
                _ = controller.emergency_active
                local_count += 1
                time.sleep(0.001)
            with snapshots_lock:
                snapshots_checked += local_count
        except BaseException as exc:  # pragma: no cover
            record_error(exc)

    threads = [
        threading.Thread(target=adaptive_updater, name="sig-adaptive-updater"),
        threading.Thread(target=force_green_driver, name="sig-force-green"),
        threading.Thread(target=emergency_driver, name="sig-emergency"),
        threading.Thread(target=status_reader, name="sig-reader-1"),
        threading.Thread(target=status_reader, name="sig-reader-2"),
    ]

    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10.0)
        assert not t.is_alive(), f"thread {t.name} did not finish within timeout"

    assert not errors, f"Uncaught signal controller thread error(s): {errors}"
    assert snapshots_checked == 200
    assert len(events) > 0
    _assert_signal_safety_invariant(controller.get_signal_status())


def test_signal_controller_on_change_persisting_to_wal_db_under_concurrency(tmp_path) -> None:
    """SignalController on_change -> WAL Database writes must not deadlock or drop events under concurrency."""
    db = Database(tmp_path / "signal_soak.db", summary_cache_ttl=0.02)
    callback_count = 0
    callback_lock = threading.Lock()
    errors: list[BaseException] = []
    errors_lock = threading.Lock()

    def record_error(exc: BaseException) -> None:
        with errors_lock:
            errors.append(exc)

    def persist_transition(
        lane: str, previous: str, new: str, reason: str, duration: float | None
    ) -> None:
        nonlocal callback_count
        try:
            db.log_signal_event(
                lane,
                new,
                previous_state=previous,
                reason=reason,
                duration=duration,
            )
            with callback_lock:
                callback_count += 1
        except BaseException as exc:  # pragma: no cover
            record_error(exc)

    try:
        controller = _make_controller(on_change=persist_transition)
        barrier = threading.Barrier(4)

        def controller_updater() -> None:
            try:
                barrier.wait(timeout=5.0)
                for i in range(25):
                    controller.update({"lane_counts": {lane: (i + idx) % 10 for idx, lane in enumerate(LANES)}})
                    time.sleep(0.002)
            except BaseException as exc:  # pragma: no cover
                record_error(exc)

        def controller_overrider() -> None:
            try:
                barrier.wait(timeout=5.0)
                for i in range(15):
                    controller.force_green(LANES[i % len(LANES)], duration=1.0, reason="soak-override")
                    if i % 2 == 1:
                        controller.clear_emergency()
                    time.sleep(0.003)
            except BaseException as exc:  # pragma: no cover
                record_error(exc)

        def controller_reader() -> None:
            try:
                barrier.wait(timeout=5.0)
                for _ in range(50):
                    _assert_signal_safety_invariant(controller.get_signal_status())
                    time.sleep(0.001)
            except BaseException as exc:  # pragma: no cover
                record_error(exc)

        def db_reader() -> None:
            try:
                barrier.wait(timeout=5.0)
                for _ in range(40):
                    recent = db.recent_signals(limit=25)
                    summary = db.summary(hours=24)
                    assert isinstance(recent, list)
                    assert summary["signal_changes"] >= 0
                    time.sleep(0.001)
            except BaseException as exc:  # pragma: no cover
                record_error(exc)

        threads = [
            threading.Thread(target=controller_updater, name="int-updater"),
            threading.Thread(target=controller_overrider, name="int-overrider"),
            threading.Thread(target=controller_reader, name="int-sig-reader"),
            threading.Thread(target=db_reader, name="int-db-reader"),
        ]

        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10.0)
            assert not t.is_alive(), f"thread {t.name} did not finish within timeout"

        assert not errors, f"Uncaught integrated soak error(s): {errors}"
        assert callback_count > 0

        with db._connect() as conn:
            persisted_count = conn.execute("SELECT COUNT(*) FROM signal_events").fetchone()[0]
            integrity_rows = conn.execute("PRAGMA integrity_check").fetchall()

        assert persisted_count == callback_count
        assert db.summary(hours=24)["signal_changes"] == callback_count
        assert [row[0] for row in integrity_rows] == ["ok"]
    finally:
        db.close()
