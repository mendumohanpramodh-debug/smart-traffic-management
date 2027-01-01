"""Deterministic unit tests for detection.stream_failover."""

from __future__ import annotations

import importlib.util
import json
import math
import sys
import threading
from collections import deque
from dataclasses import FrozenInstanceError
from pathlib import Path
from typing import Any

import pytest

try:
    from detection.stream_failover import (
        FailoverConfig,
        FailoverState,
        StreamFailoverManager,
        StreamSource,
    )
except ModuleNotFoundError:  # pragma: no cover - stdlib-only env without detection/__init__ deps
    _MOD_PATH = Path(__file__).resolve().parent.parent / "detection" / "stream_failover.py"
    _SPEC = importlib.util.spec_from_file_location("detection.stream_failover", _MOD_PATH)
    assert _SPEC is not None and _SPEC.loader is not None
    _MOD = importlib.util.module_from_spec(_SPEC)
    sys.modules["detection.stream_failover"] = _MOD
    _SPEC.loader.exec_module(_MOD)
    FailoverConfig = _MOD.FailoverConfig
    FailoverState = _MOD.FailoverState
    StreamFailoverManager = _MOD.StreamFailoverManager
    StreamSource = _MOD.StreamSource


class FakeClock:
    """Deterministic injectable monotonic clock."""

    def __init__(self, start: float = 100.0) -> None:
        self.now = float(start)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += seconds
        return self.now


class FakeStreamSource:
    """Scripted fake StreamSource supporting frames, failures, and exceptions."""

    def __init__(
        self,
        outcomes: list[Any],
        *,
        default: Any = (False, None),
        close_error: Exception | None = None,
    ) -> None:
        self._outcomes: deque[Any] = deque(outcomes)
        self._default = default
        self._close_error = close_error
        self.read_calls = 0
        self.close_calls = 0

    def read(self) -> tuple[bool, Any]:
        self.read_calls += 1
        item = self._outcomes.popleft() if self._outcomes else self._default
        if isinstance(item, BaseException):
            raise item
        return item

    def close(self) -> None:
        self.close_calls += 1
        if self._close_error is not None:
            raise self._close_error


def test_failover_config_defaults_and_immutability() -> None:
    cfg = FailoverConfig()
    assert cfg.failure_threshold == 3
    assert cfg.primary_retry_interval_s == 30.0
    assert cfg.cooldown_s == 5.0
    with pytest.raises(FrozenInstanceError):
        cfg.failure_threshold = 5  # type: ignore[misc]


@pytest.mark.parametrize(
    "kwargs",
    [
        {"failure_threshold": 0},
        {"failure_threshold": -1},
        {"failure_threshold": True},
        {"failure_threshold": 2.5},
        {"primary_retry_interval_s": 0.0},
        {"primary_retry_interval_s": -5.0},
        {"primary_retry_interval_s": math.nan},
        {"primary_retry_interval_s": math.inf},
        {"primary_retry_interval_s": False},
        {"cooldown_s": -0.1},
        {"cooldown_s": math.nan},
        {"cooldown_s": math.inf},
        {"cooldown_s": True},
    ],
)
def test_failover_config_validation_rejects_invalid_values(kwargs: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        FailoverConfig(**kwargs)


def test_manager_constructor_validation() -> None:
    src_factory = lambda: FakeStreamSource([(True, "f")])  # noqa: E731
    with pytest.raises(TypeError):
        StreamFailoverManager("not-callable")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        StreamFailoverManager(src_factory, "not-callable")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        StreamFailoverManager(src_factory, config={"failure_threshold": 3})  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        StreamFailoverManager(src_factory, clock="not-callable")  # type: ignore[arg-type]


def test_stream_source_protocol_conformance() -> None:
    fake = FakeStreamSource([(True, "frame")])
    assert isinstance(fake, StreamSource)


def test_steady_primary_reads() -> None:
    clock = FakeClock(10.0)
    primary = FakeStreamSource([(True, "p1"), (True, "p2"), (True, "p3")])
    fallback_opened = 0

    def make_fallback() -> FakeStreamSource:
        nonlocal fallback_opened
        fallback_opened += 1
        return FakeStreamSource([(True, "fb1")])

    mgr = StreamFailoverManager(lambda: primary, make_fallback, clock=clock)

    assert mgr.read() == (True, "p1")
    assert mgr.read() == (True, "p2")
    assert mgr.read() == (True, "p3")

    assert mgr.state == FailoverState.PRIMARY
    assert fallback_opened == 0
    assert primary.close_calls == 0

    st = mgr.status()
    assert st["state"] == "PRIMARY"
    assert st["active_source"] == "primary"
    assert st["failover_count"] == 0
    assert st["failback_count"] == 0
    assert st["consecutive_failures"] == 0
    assert st["last_transition_timestamp"] is None
    assert st["next_primary_probe_in_s"] is None
    assert st["closed"] is False


def test_transient_failures_below_threshold_do_not_failover() -> None:
    clock = FakeClock(50.0)
    primary = FakeStreamSource(
        [
            (True, "p1"),
            (False, None),
            (False, None),
            (True, "p2"),
            RuntimeError("brief glitch"),
            (False, None),
            (True, "p3"),
        ]
    )
    fallback_opened = 0

    def make_fallback() -> FakeStreamSource:
        nonlocal fallback_opened
        fallback_opened += 1
        return FakeStreamSource([(True, "fb")])

    cfg = FailoverConfig(failure_threshold=3)
    mgr = StreamFailoverManager(lambda: primary, make_fallback, config=cfg, clock=clock)

    assert mgr.read() == (True, "p1")
    assert mgr.read() == (False, None)
    assert mgr.status()["consecutive_failures"] == 1
    assert mgr.read() == (False, None)
    assert mgr.status()["consecutive_failures"] == 2
    assert mgr.state == FailoverState.PRIMARY

    # Healthy read resets consecutive failure counter
    assert mgr.read() == (True, "p2")
    assert mgr.status()["consecutive_failures"] == 0

    # Two more failures (exception + False) still below threshold of 3
    assert mgr.read() == (False, None)
    assert mgr.read() == (False, None)
    assert mgr.state == FailoverState.PRIMARY
    assert mgr.read() == (True, "p3")
    assert mgr.status()["consecutive_failures"] == 0
    assert fallback_opened == 0
    assert primary.close_calls == 0


def test_failover_to_secondary_on_threshold_breach() -> None:
    clock = FakeClock(100.0)
    primary = FakeStreamSource([(False, None), (False, None), (False, None)])
    fallback = FakeStreamSource([(True, "fb1"), (True, "fb2")])

    cfg = FailoverConfig(failure_threshold=3, primary_retry_interval_s=30.0, cooldown_s=5.0)
    mgr = StreamFailoverManager(lambda: primary, lambda: fallback, config=cfg, clock=clock)

    assert mgr.read() == (False, None)
    assert mgr.state == FailoverState.PRIMARY
    assert mgr.read() == (False, None)
    assert mgr.state == FailoverState.PRIMARY

    # Third consecutive failure closes primary and switches cleanly to fallback
    clock.advance(2.0)
    assert mgr.read() == (True, "fb1")
    assert mgr.state == FailoverState.FALLBACK
    assert primary.close_calls == 1
    assert mgr.read() == (True, "fb2")

    st = mgr.status()
    assert st["state"] == "FALLBACK"
    assert st["active_source"] == "fallback"
    assert st["failover_count"] == 1
    assert st["failback_count"] == 0
    assert st["consecutive_failures"] == 0
    assert st["last_transition_timestamp"] == 102.0
    assert st["next_primary_probe_in_s"] == 30.0


def test_automatic_primary_recovery_failback_after_retry_interval() -> None:
    clock = FakeClock(200.0)
    primary_1 = FakeStreamSource([(False, None), (False, None)])
    primary_2_unhealthy = FakeStreamSource([(False, None)])
    primary_3_healthy = FakeStreamSource([(True, "p-recovered-1"), (True, "p-recovered-2")])
    primary_queue = deque([primary_1, primary_2_unhealthy, primary_3_healthy])

    fallback = FakeStreamSource([], default=(True, "fb-frame"))

    cfg = FailoverConfig(failure_threshold=2, primary_retry_interval_s=30.0, cooldown_s=5.0)
    mgr = StreamFailoverManager(
        lambda: primary_queue.popleft(),
        lambda: fallback,
        config=cfg,
        clock=clock,
    )

    # Trigger failover at t=200.0
    assert mgr.read() == (False, None)
    assert mgr.read() == (True, "fb-frame")
    assert mgr.state == FailoverState.FALLBACK
    assert primary_1.close_calls == 1

    # Before 30s elapsed: no primary probe yet
    clock.advance(29.9)
    assert mgr.read() == (True, "fb-frame")
    assert len(primary_queue) == 2  # primary_2_unhealthy not yet probed

    # At t=230.0: first probe fails, candidate closed, fallback continues smoothly
    clock.advance(0.1)
    assert mgr.read() == (True, "fb-frame")
    assert mgr.state == FailoverState.FALLBACK
    assert primary_2_unhealthy.close_calls == 1
    assert fallback.close_calls == 0
    assert mgr.status()["consecutive_failures"] == 0

    # At t=260.0: second probe succeeds, fallback closed, automatic failback to PRIMARY
    clock.advance(30.0)
    assert mgr.read() == (True, "p-recovered-1")
    assert mgr.state == FailoverState.PRIMARY
    assert fallback.close_calls == 1
    assert mgr.read() == (True, "p-recovered-2")

    st = mgr.status()
    assert st["state"] == "PRIMARY"
    assert st["active_source"] == "primary"
    assert st["failover_count"] == 1
    assert st["failback_count"] == 1
    assert st["last_transition_timestamp"] == 260.0
    assert st["next_primary_probe_in_s"] is None


def test_cooldown_prevents_early_probe_when_cooldown_exceeds_retry_interval() -> None:
    clock = FakeClock(0.0)
    primary_1 = FakeStreamSource([(False, None)])
    primary_2 = FakeStreamSource([(True, "p-back")])
    primaries = deque([primary_1, primary_2])
    fallback = FakeStreamSource([], default=(True, "fb"))

    cfg = FailoverConfig(failure_threshold=1, primary_retry_interval_s=2.0, cooldown_s=10.0)
    mgr = StreamFailoverManager(
        lambda: primaries.popleft(),
        lambda: fallback,
        config=cfg,
        clock=clock,
    )

    assert mgr.read() == (True, "fb")
    assert mgr.state == FailoverState.FALLBACK

    # After retry interval (2s) but before cooldown (10s): still no probe
    clock.advance(5.0)
    assert mgr.read() == (True, "fb")
    assert len(primaries) == 1
    assert mgr.status()["next_primary_probe_in_s"] == pytest.approx(5.0)

    # Once cooldown (10s) elapses: probe succeeds and fails back
    clock.advance(5.0)
    assert mgr.read() == (True, "p-back")
    assert mgr.state == FailoverState.PRIMARY


def test_double_failure_transitions_to_degraded_offline_and_recovers() -> None:
    clock = FakeClock(500.0)
    primary_1 = FakeStreamSource([(False, None), (False, None)])
    primary_2 = FakeStreamSource([(True, "p-restored")])
    primaries = deque([primary_1, primary_2])
    fallback = FakeStreamSource([(False, None), (False, None)])

    cfg = FailoverConfig(failure_threshold=2, primary_retry_interval_s=15.0, cooldown_s=5.0)
    mgr = StreamFailoverManager(
        lambda: primaries.popleft(),
        lambda: fallback,
        config=cfg,
        clock=clock,
    )

    # Primary failure 1
    assert mgr.read() == (False, None)
    assert mgr.state == FailoverState.PRIMARY

    # Primary failure 2 -> switches to fallback, which immediately fails (fallback failure 1)
    assert mgr.read() == (False, None)
    assert mgr.state == FailoverState.FALLBACK
    assert primary_1.close_calls == 1

    # Fallback failure 2 -> transitions to DEGRADED_OFFLINE
    clock.advance(1.0)
    assert mgr.read() == (False, None)
    assert mgr.state == FailoverState.DEGRADED_OFFLINE
    assert fallback.close_calls == 1

    # Subsequent reads in DEGRADED_OFFLINE return (False, None) without crashing
    clock.advance(5.0)
    assert mgr.read() == (False, None)
    assert mgr.state == FailoverState.DEGRADED_OFFLINE

    st = mgr.status()
    assert st["state"] == "DEGRADED_OFFLINE"
    assert st["active_source"] is None
    assert st["failover_count"] == 1
    assert st["failback_count"] == 0
    assert st["last_transition_timestamp"] == 501.0

    # After primary_retry_interval_s from transition (501 + 15 = 516), primary recovers
    clock.advance(10.0)
    assert mgr.read() == (True, "p-restored")
    assert mgr.state == FailoverState.PRIMARY
    assert mgr.status()["failback_count"] == 1


def test_no_fallback_transitions_directly_to_degraded_offline() -> None:
    clock = FakeClock(10.0)
    primary_1 = FakeStreamSource([(False, None), (False, None)])
    primary_2 = FakeStreamSource([(True, "p-up")])
    primaries = deque([primary_1, primary_2])

    cfg = FailoverConfig(failure_threshold=2, primary_retry_interval_s=10.0, cooldown_s=0.0)
    mgr = StreamFailoverManager(lambda: primaries.popleft(), None, config=cfg, clock=clock)

    assert mgr.read() == (False, None)
    assert mgr.state == FailoverState.PRIMARY
    assert mgr.read() == (False, None)
    assert mgr.state == FailoverState.DEGRADED_OFFLINE
    assert primary_1.close_calls == 1
    assert mgr.status()["has_fallback"] is False

    clock.advance(10.0)
    assert mgr.read() == (True, "p-up")
    assert mgr.state == FailoverState.PRIMARY


def test_exception_resilience_in_factories_reads_and_close() -> None:
    clock = FakeClock(1000.0)
    primary_factory_calls = 0

    def flaky_primary_factory() -> FakeStreamSource:
        nonlocal primary_factory_calls
        primary_factory_calls += 1
        if primary_factory_calls == 1:
            raise ConnectionError("rtsp handshake failed")
        if primary_factory_calls == 2:
            return FakeStreamSource(
                [TimeoutError("read timed out")],
                close_error=OSError("close failed"),
            )
        return FakeStreamSource([(True, "p-ok")])

    fallback_calls = 0

    def flaky_fallback_factory() -> FakeStreamSource:
        nonlocal fallback_calls
        fallback_calls += 1
        if fallback_calls == 1:
            raise RuntimeError("fallback unavailable")
        return FakeStreamSource(
            [(True, "fb-ok")],
            close_error=RuntimeError("fallback close boom"),
        )

    cfg = FailoverConfig(failure_threshold=2, primary_retry_interval_s=20.0, cooldown_s=2.0)
    mgr = StreamFailoverManager(
        flaky_primary_factory,
        flaky_fallback_factory,
        config=cfg,
        clock=clock,
    )

    # Primary failure 1: factory raises ConnectionError
    assert mgr.read() == (False, None)
    assert mgr.state == FailoverState.PRIMARY
    assert "ConnectionError" in (mgr.status()["last_error"] or "")

    # Primary failure 2: read raises TimeoutError -> close() raises OSError (suppressed) ->
    # switches to FALLBACK -> fallback factory raises RuntimeError (fallback failure 1)
    assert mgr.read() == (False, None)
    assert mgr.state == FailoverState.FALLBACK
    assert "RuntimeError" in (mgr.status()["last_error"] or "")

    # Next read opens fallback successfully
    assert mgr.read() == (True, "fb-ok")
    assert mgr.state == FailoverState.FALLBACK

    # Probe primary after 20s -> succeeds and suppresses fallback close error
    clock.advance(20.0)
    assert mgr.read() == (True, "p-ok")
    assert mgr.state == FailoverState.PRIMARY


def test_close_cleanup_idempotency_and_context_manager() -> None:
    clock = FakeClock(1.0)
    primary = FakeStreamSource([(True, "f1"), (True, "f2")])

    with StreamFailoverManager(lambda: primary, clock=clock) as mgr:
        assert mgr.read() == (True, "f1")
        assert mgr.closed is False

    assert mgr.closed is True
    assert primary.close_calls == 1

    # Idempotent close and safe post-close reads
    mgr.close()
    assert primary.close_calls == 1
    assert mgr.read() == (False, None)
    assert mgr.status()["closed"] is True
    assert mgr.status()["active_source"] is None


def test_status_is_json_serializable_with_explicit_now() -> None:
    clock = FakeClock(10.0)
    primary = FakeStreamSource([(False, None)])
    fallback = FakeStreamSource([(True, "fb")])

    cfg = FailoverConfig(failure_threshold=1, primary_retry_interval_s=30.0, cooldown_s=5.0)
    mgr = StreamFailoverManager(lambda: primary, lambda: fallback, config=cfg, clock=clock)

    initial_json = json.dumps(mgr.status(now=10.0))
    initial = json.loads(initial_json)
    assert initial["state"] == "PRIMARY"
    assert initial["failover_count"] == 0
    assert initial["failback_count"] == 0
    assert initial["last_transition_timestamp"] is None

    assert mgr.read(now=12.0) == (True, "fb")
    after_failover_json = json.dumps(mgr.status(now=22.0))
    after_failover = json.loads(after_failover_json)
    assert after_failover["state"] == "FALLBACK"
    assert after_failover["failover_count"] == 1
    assert after_failover["failback_count"] == 0
    assert after_failover["consecutive_failures"] == 0
    assert after_failover["last_transition_timestamp"] == 12.0
    assert after_failover["seconds_since_transition"] == pytest.approx(10.0)
    assert after_failover["next_primary_probe_in_s"] == pytest.approx(20.0)
    assert after_failover["config"] == {
        "failure_threshold": 1,
        "primary_retry_interval_s": 30.0,
        "cooldown_s": 5.0,
    }


def test_thread_safety_concurrent_reads_and_status() -> None:
    clock = FakeClock(0.0)
    counter = 0
    counter_lock = threading.Lock()

    class ThreadSafeFakeSource:
        def read(self) -> tuple[bool, Any]:
            nonlocal counter
            with counter_lock:
                counter += 1
                return True, f"frame-{counter}"

        def close(self) -> None:
            pass

    mgr = StreamFailoverManager(ThreadSafeFakeSource, clock=clock)
    errors: list[BaseException] = []
    frames: list[str] = []
    frames_lock = threading.Lock()

    def worker() -> None:
        try:
            for _ in range(50):
                ok, frame = mgr.read()
                assert ok is True
                with frames_lock:
                    frames.append(frame)
                json.dumps(mgr.status())
        except BaseException as exc:  # pragma: no cover - failure path
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == []
    assert len(frames) == 200
    assert len(set(frames)) == 200
    mgr.close()
