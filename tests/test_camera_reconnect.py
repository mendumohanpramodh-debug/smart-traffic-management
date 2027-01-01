from __future__ import annotations

import random
import threading
import time

import pytest

from core import camera_reconnect
from core.camera_reconnect import (
    CameraReconnectManager,
    CircuitState,
    ReconnectPolicy,
    read_with_reconnect,
    redact_error_text,
)


class FakeClock:
    def __init__(self, start: float = 100.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class FixedUniformRng:
    """Stub RNG returning a fixed fraction of the [a, b] interval."""

    def __init__(self, fraction: float) -> None:
        self.fraction = fraction

    def uniform(self, a: float, b: float) -> float:
        return a + (b - a) * self.fraction


class DummyCapture:
    def __init__(self, *, opened: bool = True) -> None:
        self._opened = opened
        self.released = False

    def isOpened(self) -> bool:
        return self._opened

    def release(self) -> None:
        self.released = True


def test_reconnect_policy_defaults():
    policy = ReconnectPolicy()
    assert policy.initial_delay == 0.5
    assert policy.max_delay == 30.0
    assert policy.multiplier == 2.0
    assert policy.jitter == 0.2
    assert policy.max_retries is None
    assert policy.circuit_open_after == 10
    assert policy.circuit_reset_seconds == 60.0


@pytest.mark.parametrize(
    "kwargs",
    [
        {"initial_delay": -0.1},
        {"initial_delay": 5.0, "max_delay": 4.0},
        {"multiplier": 0.9},
        {"jitter": -0.01},
        {"jitter": 1.01},
        {"max_retries": -1},
        {"circuit_open_after": -1},
        {"circuit_reset_seconds": -0.5},
        {"initial_delay": float("nan")},
        {"max_delay": float("inf")},
    ],
)
def test_reconnect_policy_validation(kwargs):
    with pytest.raises(ValueError):
        ReconnectPolicy(**kwargs)


def test_exponential_backoff_progression_without_jitter():
    policy = ReconnectPolicy(initial_delay=0.5, max_delay=30.0, multiplier=2.0, jitter=0.0)
    manager = CameraReconnectManager(policy)

    expected = [0.5, 1.0, 2.0, 4.0, 8.0, 16.0, 30.0, 30.0]
    actual = [manager.compute_delay(attempt) for attempt in range(1, len(expected) + 1)]
    assert actual == pytest.approx(expected)


def test_backoff_handles_huge_attempt_without_overflow():
    policy = ReconnectPolicy(initial_delay=0.5, max_delay=30.0, multiplier=2.0, jitter=0.0)
    manager = CameraReconnectManager(policy)
    assert manager.compute_delay(10_000) == pytest.approx(30.0)


def test_compute_delay_rejects_non_positive_attempt():
    manager = CameraReconnectManager()
    with pytest.raises(ValueError, match="attempt"):
        manager.compute_delay(0)


def test_jitter_bounds_and_determinism():
    policy = ReconnectPolicy(initial_delay=1.0, max_delay=10.0, multiplier=2.0, jitter=0.2)

    # Identical seeded RNGs must produce identical sequences.
    mgr_a = CameraReconnectManager(policy, rng=random.Random(12345))
    mgr_b = CameraReconnectManager(policy, rng=random.Random(12345))
    seq_a = [mgr_a.compute_delay(i) for i in range(1, 8)]
    seq_b = [mgr_b.compute_delay(i) for i in range(1, 8)]
    assert seq_a == seq_b

    # Extreme low and high jitter bounds for base < max_delay and base == max_delay.
    low_mgr = CameraReconnectManager(policy, rng=FixedUniformRng(0.0))
    high_mgr = CameraReconnectManager(policy, rng=FixedUniformRng(1.0))

    # Attempt 1: base = 1.0 -> [0.8, 1.2]
    assert low_mgr.compute_delay(1) == pytest.approx(0.8)
    assert high_mgr.compute_delay(1) == pytest.approx(1.2)

    # Attempt 3: base = 4.0 -> [3.2, 4.8]
    assert low_mgr.compute_delay(3) == pytest.approx(3.2)
    assert high_mgr.compute_delay(3) == pytest.approx(4.8)

    # Attempt 6: base = 10.0 (max_delay) -> [8.0, 10.0] (clamped at max_delay)
    assert low_mgr.compute_delay(6) == pytest.approx(8.0)
    assert high_mgr.compute_delay(6) == pytest.approx(10.0)

    # Sampled values stay within [base * (1 - jitter), min(max_delay, base * (1 + jitter))].
    seeded = CameraReconnectManager(policy, rng=random.Random(99))
    for attempt in range(1, 7):
        base = min(policy.max_delay, policy.initial_delay * (policy.multiplier ** (attempt - 1)))
        lo = base * (1.0 - policy.jitter)
        hi = min(policy.max_delay, base * (1.0 + policy.jitter))
        for _ in range(50):
            delay = seeded.compute_delay(attempt)
            assert lo <= delay <= hi


def test_callable_rng_injection():
    policy = ReconnectPolicy(initial_delay=2.0, max_delay=10.0, multiplier=2.0, jitter=0.25)
    # Callable returning 0.0 -> -delta, 1.0 -> +delta, 0.5 -> 0.0
    assert CameraReconnectManager(policy, rng=lambda: 0.0).compute_delay(1) == pytest.approx(1.5)
    assert CameraReconnectManager(policy, rng=lambda: 0.5).compute_delay(1) == pytest.approx(2.0)
    assert CameraReconnectManager(policy, rng=lambda: 1.0).compute_delay(1) == pytest.approx(2.5)


def test_circuit_breaker_open_half_open_close_transitions():
    clock = FakeClock(start=1000.0)
    policy = ReconnectPolicy(
        initial_delay=0.5,
        max_delay=5.0,
        multiplier=2.0,
        jitter=0.0,
        circuit_open_after=3,
        circuit_reset_seconds=60.0,
    )
    manager = CameraReconnectManager(policy, clock=clock)

    assert manager.state is CircuitState.CLOSED
    assert manager.can_attempt() is True

    # Failures 1 and 2 keep the circuit closed.
    manager.record_failure("timeout 1")
    manager.record_failure("timeout 2")
    assert manager.state is CircuitState.CLOSED
    assert manager.can_attempt() is True

    # Failure 3 opens the circuit.
    manager.record_failure("timeout 3")
    assert manager.state is CircuitState.OPEN
    assert manager.can_attempt() is False
    assert manager.circuit_retry_after() == pytest.approx(60.0)

    # Before reset window elapses, circuit stays open.
    clock.advance(59.5)
    assert manager.state is CircuitState.OPEN
    assert manager.can_attempt() is False
    assert manager.circuit_retry_after() == pytest.approx(0.5)

    # Once reset window elapses, circuit transitions to half_open.
    clock.advance(0.5)
    assert manager.state is CircuitState.HALF_OPEN
    assert manager.can_attempt() is True
    assert manager.circuit_retry_after() == pytest.approx(0.0)

    # A failed probe during half_open immediately re-opens the circuit.
    manager.record_failure("probe failed")
    assert manager.state is CircuitState.OPEN
    assert manager.can_attempt() is False
    assert manager.circuit_retry_after() == pytest.approx(60.0)

    # Advance again to half_open, then succeed to close the circuit.
    clock.advance(60.0)
    assert manager.state is CircuitState.HALF_OPEN
    manager.record_success()
    assert manager.state is CircuitState.CLOSED
    assert manager.can_attempt() is True
    assert manager.consecutive_failures == 0
    assert manager.last_error is None


def test_credential_redaction_in_last_error_and_snapshot():
    raw_url = "rtsp://camuser:s3cr3t!@10.0.0.5:554/live"
    manager = CameraReconnectManager(source=raw_url)

    manager.record_failure(RuntimeError(f"Failed to open {raw_url}: connection refused"))
    snap = manager.snapshot()

    assert snap["source"] == "rtsp://camuser:***@10.0.0.5:554/live"
    assert "s3cr3t!" not in snap["source"]
    assert snap["last_error"] == "Failed to open rtsp://camuser:***@10.0.0.5:554/live: connection refused"
    assert "s3cr3t!" not in snap["last_error"]

    # Standalone URL with slash in password and IPv6 host.
    assert redact_error_text("rtsp://admin:pa/ss@127.0.0.1:554/stream") == "rtsp://admin:***@127.0.0.1:554/stream"
    assert (
        redact_error_text("Could not reach (rtsp://admin:topsecret@[::1]:554/live).")
        == "Could not reach (rtsp://admin:***@[::1]:554/live)."
    )


def test_credential_redaction_fallback_when_config_redactor_unavailable(monkeypatch):
    monkeypatch.setattr(camera_reconnect, "_config_redact_source", None)
    manager = CameraReconnectManager(source="rtsp://user:hidden@192.168.1.10:554/h264")
    manager.record_failure("error connecting to rtsp://user:hidden@192.168.1.10:554/h264")

    snap = manager.snapshot()
    assert snap["source"] == "rtsp://user:***@192.168.1.10:554/h264"
    assert "hidden" not in snap["last_error"]
    assert "rtsp://user:***@192.168.1.10:554/h264" in snap["last_error"]


def test_snapshot_diagnostics_fields_and_reset():
    clock = FakeClock(start=50.0)
    policy = ReconnectPolicy(initial_delay=0.5, max_delay=4.0, multiplier=2.0, jitter=0.0, circuit_open_after=2)
    manager = CameraReconnectManager(policy, source="data/demo.mp4", clock=clock)

    manager.record_failure(ConnectionError("reset by peer"))
    snap = manager.snapshot()
    assert snap["source"] == "data/demo.mp4"
    assert snap["state"] == "closed"
    assert snap["consecutive_failures"] == 1
    assert snap["total_failures"] == 1
    assert snap["total_successes"] == 0
    assert snap["total_reconnects"] == 0
    assert snap["last_error"] == "reset by peer"
    assert snap["last_delay"] == pytest.approx(0.5)
    assert snap["retries_exhausted"] is False
    assert snap["policy"]["circuit_open_after"] == 2

    manager.record_success()
    snap = manager.snapshot()
    assert snap["state"] == "closed"
    assert snap["consecutive_failures"] == 0
    assert snap["total_successes"] == 1
    assert snap["total_reconnects"] == 1
    assert snap["last_error"] is None

    manager.record_failure(TimeoutError())
    assert manager.last_error == "TimeoutError"
    manager.reset()
    assert manager.state is CircuitState.CLOSED
    assert manager.consecutive_failures == 0
    assert manager.last_error is None


def test_read_with_reconnect_recovers_from_transient_open_and_read_failures():
    stop_event = threading.Event()
    sleeps: list[float] = []
    opened_handles: list[DummyCapture] = []
    open_calls = 0

    def open_fn():
        nonlocal open_calls
        open_calls += 1
        if open_calls == 1:
            raise ConnectionError("rtsp://admin:secret@10.0.0.1:554/live refused")
        cap = DummyCapture(opened=True)
        opened_handles.append(cap)
        return cap

    scripted_reads = [
        (True, "frame-1"),
        (False, None),  # transient empty frame -> close handle and reconnect
        RuntimeError("stream reset"),  # transient exception -> close handle and reconnect
        (True, "frame-2"),
        (True, "frame-3"),
    ]
    read_iter = iter(scripted_reads)

    def read_fn(_cap):
        item = next(read_iter)
        if isinstance(item, Exception):
            raise item
        return item

    policy = ReconnectPolicy(initial_delay=0.5, max_delay=10.0, multiplier=2.0, jitter=0.0)
    manager = CameraReconnectManager(policy)

    frames: list[str] = []
    for frame in read_with_reconnect(open_fn, read_fn, stop_event, sleeps.append, manager=manager):
        frames.append(frame)
        if len(frames) == 3:
            stop_event.set()

    assert frames == ["frame-1", "frame-2", "frame-3"]
    # Sleeps: open failure #1 (0.5s), then after frame-1 succeeded consecutive_failures reset to 0,
    # so empty frame (0.5s), then exception (1.0s).
    assert sleeps == pytest.approx([0.5, 0.5, 1.0])
    # All opened handles (stale ones on reconnect + active one on exit) were cleanly released.
    assert len(opened_handles) == 3
    assert all(cap.released for cap in opened_handles)
    snap = manager.snapshot()
    assert snap["state"] == "closed"
    assert snap["total_failures"] == 3
    assert snap["total_reconnects"] == 2
    assert snap["total_successes"] == 3


def test_read_with_reconnect_respects_max_retries():
    stop_event = threading.Event()
    sleeps: list[float] = []
    open_calls = 0

    def open_fn():
        nonlocal open_calls
        open_calls += 1
        return DummyCapture(opened=False)

    policy = ReconnectPolicy(initial_delay=0.25, max_delay=5.0, multiplier=2.0, jitter=0.0, max_retries=2)
    manager = CameraReconnectManager(policy)

    frames = list(read_with_reconnect(open_fn, lambda c: (True, "x"), stop_event, sleeps.append, manager=manager))
    assert frames == []
    # 1 initial attempt + 2 retries = 3 total attempts; only 2 sleeps between them.
    assert open_calls == 3
    assert sleeps == pytest.approx([0.25, 0.5])
    assert manager.retries_exhausted is True


def test_read_with_reconnect_waits_for_circuit_reset():
    clock = FakeClock(start=0.0)
    stop_event = threading.Event()
    sleeps: list[float] = []
    attempts = 0

    def open_fn():
        nonlocal attempts
        attempts += 1
        if attempts <= 2:
            raise OSError("camera unreachable")
        return DummyCapture(opened=True)

    def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        clock.advance(seconds)

    policy = ReconnectPolicy(
        initial_delay=0.5,
        max_delay=5.0,
        multiplier=2.0,
        jitter=0.0,
        circuit_open_after=2,
        circuit_reset_seconds=30.0,
    )
    manager = CameraReconnectManager(policy, clock=clock)

    frames = []
    for frame in read_with_reconnect(open_fn, lambda _: (True, "recovered"), stop_event, fake_sleep, manager=manager):
        frames.append(frame)
        stop_event.set()

    assert frames == ["recovered"]
    # Failure 1 sleeps 0.5s; failure 2 opens circuit so sleeps full 30.0s cooldown; attempt 3 recovers.
    assert sleeps == pytest.approx([0.5, 30.0])
    assert manager.state is CircuitState.CLOSED


def test_read_with_reconnect_exits_immediately_when_stop_event_already_set():
    stop_event = threading.Event()
    stop_event.set()
    called = False

    def open_fn():
        nonlocal called
        called = True
        return DummyCapture()

    frames = list(read_with_reconnect(open_fn, lambda _: (True, "frame"), stop_event, lambda _: None))
    assert frames == []
    assert called is False


def test_read_with_reconnect_exits_immediately_when_stop_event_set_during_sleep():
    stop_event = threading.Event()
    policy = ReconnectPolicy(initial_delay=10.0, max_delay=30.0, multiplier=2.0, jitter=0.0)
    manager = CameraReconnectManager(policy)

    def trigger_stop():
        time.sleep(0.05)
        stop_event.set()

    thread = threading.Thread(target=trigger_stop, daemon=True)
    started = time.monotonic()
    thread.start()

    # Using default sleep_fn (None -> stop_event.wait) must wake up immediately when stop_event is set.
    frames = list(
        read_with_reconnect(
            lambda: (_ for _ in ()).throw(ConnectionError("offline")),
            lambda _: (True, "frame"),
            stop_event,
            None,
            manager=manager,
        )
    )
    elapsed = time.monotonic() - started
    thread.join(timeout=1.0)

    assert frames == []
    assert elapsed < 1.0
    assert manager.consecutive_failures == 1
