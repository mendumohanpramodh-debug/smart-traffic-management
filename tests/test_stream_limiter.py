"""Deterministic unit tests for detection.stream_limiter."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError
import importlib.util
import json
import math
from pathlib import Path
import sys
import threading

import pytest

try:
    from detection.stream_limiter import (
        StreamCapacityError,
        StreamClientLimiter,
        StreamQuota,
    )
except ModuleNotFoundError:
    # Allow running in minimal stdlib-only environments where detection/__init__.py
    # cannot import optional ML/geometry dependencies (e.g. shapely, cv2).
    _MODULE_PATH = Path(__file__).resolve().parent.parent / "detection" / "stream_limiter.py"
    _SPEC = importlib.util.spec_from_file_location("detection.stream_limiter", _MODULE_PATH)
    assert _SPEC is not None and _SPEC.loader is not None
    _MOD = importlib.util.module_from_spec(_SPEC)
    sys.modules["detection.stream_limiter"] = _MOD
    _SPEC.loader.exec_module(_MOD)
    StreamCapacityError = _MOD.StreamCapacityError
    StreamClientLimiter = _MOD.StreamClientLimiter
    StreamQuota = _MOD.StreamQuota


class FakeClock:
    """Deterministic monotonic clock for testing."""

    def __init__(self, start: float = 100.0) -> None:
        self._now = float(start)
        self._lock = threading.Lock()

    def __call__(self) -> float:
        with self._lock:
            return self._now

    def advance(self, seconds: float) -> float:
        with self._lock:
            self._now += float(seconds)
            return self._now


# ---------------------------------------------------------------------------
# StreamQuota validation & immutability
# ---------------------------------------------------------------------------


def test_stream_quota_defaults_and_frozen():
    quota = StreamQuota()
    assert quota.max_clients == 8
    assert quota.max_fps_per_client == 15.0
    assert quota.max_total_bytes_per_sec == 4_000_000
    assert quota.burst_bytes == 1_000_000
    assert quota.min_frame_interval_sec == pytest.approx(1.0 / 15.0)

    with pytest.raises(FrozenInstanceError):
        quota.max_clients = 16  # type: ignore[misc]


@pytest.mark.parametrize(
    "kwargs",
    [
        {"max_clients": 0},
        {"max_clients": -2},
        {"max_clients": True},
        {"max_clients": 2.5},
        {"max_fps_per_client": 0.0},
        {"max_fps_per_client": -5.0},
        {"max_fps_per_client": math.nan},
        {"max_fps_per_client": math.inf},
        {"max_fps_per_client": False},
        {"max_fps_per_client": "15"},
        {"max_total_bytes_per_sec": 0},
        {"max_total_bytes_per_sec": -100},
        {"max_total_bytes_per_sec": True},
        {"max_total_bytes_per_sec": 1000.5},
        {"burst_bytes": 0},
        {"burst_bytes": -1},
        {"burst_bytes": False},
        {"burst_bytes": 512.25},
    ],
)
def test_stream_quota_rejects_invalid_values(kwargs):
    with pytest.raises(ValueError):
        StreamQuota(**kwargs)


def test_limiter_constructor_validation():
    with pytest.raises(TypeError):
        StreamClientLimiter(quota="not-a-quota")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        StreamClientLimiter(clock="not-callable")  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# Client capacity & client_session lifecycle
# ---------------------------------------------------------------------------


def test_client_capacity_idempotency_and_release():
    clock = FakeClock()
    limiter = StreamClientLimiter(StreamQuota(max_clients=2), clock=clock)

    assert limiter.acquire_client("c1") is True
    # Idempotent re-acquire for already-registered client does not consume a second slot.
    assert limiter.acquire_client("c1") is True
    assert limiter.acquire_client("c2") is True
    assert limiter.acquire_client("c3") is False
    assert limiter.stats()["active_clients"] == 2

    # Already-registered client remains idempotent even when at full capacity.
    assert limiter.acquire_client("c2") is True

    # Releasing unknown client returns False; releasing active client frees slot.
    assert limiter.release_client("unknown") is False
    assert limiter.release_client("c1") is True
    assert limiter.release_client("c1") is False
    assert limiter.stats()["active_clients"] == 1

    assert limiter.acquire_client("c3") is True
    assert limiter.stats()["active_clients"] == 2


def test_client_session_cleanup_normal_and_on_exception():
    clock = FakeClock()
    limiter = StreamClientLimiter(StreamQuota(max_clients=1), clock=clock)

    with limiter.client_session("viewer-1") as cid:
        assert cid == "viewer-1"
        assert limiter.stats()["active_clients"] == 1
        with pytest.raises(StreamCapacityError):
            with limiter.client_session("viewer-2"):
                pass

    # Slot released on normal exit.
    assert limiter.stats()["active_clients"] == 0

    # Slot released even when an exception escapes the context block.
    with pytest.raises(ValueError, match="boom"):
        with limiter.client_session("viewer-2"):
            assert limiter.stats()["active_clients"] == 1
            raise ValueError("boom")

    assert limiter.stats()["active_clients"] == 0
    assert limiter.acquire_client("viewer-3") is True


def test_invalid_client_id_and_frame_bytes_validation():
    clock = FakeClock()
    limiter = StreamClientLimiter(clock=clock)

    for bad_id in ("", "   ", None, 123):
        with pytest.raises(ValueError):
            limiter.acquire_client(bad_id)  # type: ignore[arg-type]

    limiter.acquire_client("c1")

    with pytest.raises(KeyError):
        limiter.should_send_frame("unregistered", 1000)

    for bad_bytes in (-1, True, False, 12.5, "100"):
        with pytest.raises(ValueError):
            limiter.should_send_frame("c1", bad_bytes)  # type: ignore[arg-type]

    for bad_now in (math.nan, math.inf, -math.inf, True, "now"):
        with pytest.raises(ValueError):
            limiter.should_send_frame("c1", 100, now=bad_now)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# Per-client FPS pacing
# ---------------------------------------------------------------------------


def test_per_client_fps_pacing_and_independent_clients():
    clock = FakeClock(start=100.0)
    quota = StreamQuota(
        max_clients=4,
        max_fps_per_client=10.0,  # min interval = 0.1s
        max_total_bytes_per_sec=10_000_000,
        burst_bytes=10_000_000,
    )
    limiter = StreamClientLimiter(quota, clock=clock)
    limiter.acquire_client("c1")
    limiter.acquire_client("c2")

    # First frame is always allowed immediately.
    allowed, wait = limiter.should_send_frame("c1", 10_000)
    assert allowed is True
    assert wait == 0.0

    # Too soon for c1 (0.04s < 0.1s), but c2 is unaffected.
    clock.advance(0.04)
    allowed, wait = limiter.should_send_frame("c1", 10_000)
    assert allowed is False
    assert wait == pytest.approx(0.06, abs=1e-9)

    allowed, wait = limiter.should_send_frame("c2", 10_000)
    assert allowed is True
    assert wait == 0.0

    # Advance remaining 0.06s -> c1 reaches exact 0.1s interval.
    clock.advance(0.06)
    allowed, wait = limiter.should_send_frame("c1", 10_000)
    assert allowed is True
    assert wait == 0.0

    # Repeated exact-interval advances remain stable despite IEEE-754 addition drift.
    for _ in range(10):
        clock.advance(0.1)
        allowed, wait = limiter.should_send_frame("c1", 10_000)
        assert allowed is True
        assert wait == 0.0

    snap = limiter.stats()
    assert snap["frames_sent"] == 13
    assert snap["frames_dropped_fps"] == 1
    assert snap["frames_dropped_bandwidth"] == 0


# ---------------------------------------------------------------------------
# Aggregate token-bucket bandwidth exhaustion & refill
# ---------------------------------------------------------------------------


def test_token_bucket_exhaustion_refill_and_burst_cap():
    clock = FakeClock(start=10.0)
    quota = StreamQuota(
        max_clients=4,
        max_fps_per_client=1000.0,  # high FPS so bandwidth governs
        max_total_bytes_per_sec=100_000,
        burst_bytes=200_000,
    )
    limiter = StreamClientLimiter(quota, clock=clock)
    limiter.acquire_client("c1")
    limiter.acquire_client("c2")

    # Consume entire 200 KB burst across two clients.
    assert limiter.should_send_frame("c1", 120_000) == (True, 0.0)
    assert limiter.should_send_frame("c2", 80_000) == (True, 0.0)
    assert limiter.stats()["available_tokens_bytes"] == pytest.approx(0.0)

    # Next 50 KB frame must wait 0.5s at 100 KB/s.
    clock.advance(0.01)  # refills 1_000 bytes -> deficit 49_000 bytes -> wait 0.49s
    allowed, wait = limiter.should_send_frame("c1", 50_000)
    assert allowed is False
    assert wait == pytest.approx(0.49, abs=1e-9)

    # Advance by wait time -> frame is now allowed.
    clock.advance(0.49)
    allowed, wait = limiter.should_send_frame("c1", 50_000)
    assert allowed is True
    assert wait == 0.0
    assert limiter.stats()["available_tokens_bytes"] == pytest.approx(0.0)

    # Long idle period refills tokens, capped strictly at burst_bytes.
    clock.advance(60.0)
    assert limiter.stats()["available_tokens_bytes"] == pytest.approx(200_000.0)

    # Single frame larger than burst_bytes is rejected without consuming tokens.
    allowed, wait = limiter.should_send_frame("c1", 250_000)
    assert allowed is False
    assert wait == pytest.approx(0.5, abs=1e-9)
    assert limiter.stats()["available_tokens_bytes"] == pytest.approx(200_000.0)


def test_zero_byte_frame_and_explicit_now_parameter():
    clock = FakeClock(start=50.0)
    quota = StreamQuota(
        max_clients=2,
        max_fps_per_client=20.0,
        max_total_bytes_per_sec=10_000,
        burst_bytes=10_000,
    )
    limiter = StreamClientLimiter(quota, clock=clock)
    limiter.acquire_client("c1")

    # Exhaust tokens at t=50.0 via explicit now=.
    assert limiter.should_send_frame("c1", 10_000, now=50.0) == (True, 0.0)
    assert limiter.stats(now=50.0)["available_tokens_bytes"] == pytest.approx(0.0)

    # Zero-byte frame still obeys FPS pacing, then succeeds even at 0 tokens.
    allowed, wait = limiter.should_send_frame("c1", 0, now=50.01)
    assert allowed is False
    assert wait == pytest.approx(0.04, abs=1e-9)

    # Explicit now=50.5 refills 5_000 tokens.
    assert limiter.stats(now=50.5)["available_tokens_bytes"] == pytest.approx(5_000.0)
    assert limiter.should_send_frame("c1", 0, now=50.5) == (True, 0.0)

    # Non-monotonic now earlier than last refill does not alter tokens and is FPS-throttled.
    assert limiter.stats(now=49.0)["available_tokens_bytes"] == pytest.approx(5_000.0)
    allowed, wait = limiter.should_send_frame("c1", 100, now=49.0)
    assert allowed is False
    assert wait > 0.0
    assert limiter.release_client("c1") is True
    assert limiter.release_client("c1") is False


# ---------------------------------------------------------------------------
# stats() accounting & JSON serializability
# ---------------------------------------------------------------------------


def test_stats_accounting_and_json_serializable():
    clock = FakeClock(start=0.0)
    quota = StreamQuota(
        max_clients=3,
        max_fps_per_client=10.0,
        max_total_bytes_per_sec=50_000,
        burst_bytes=100_000,
    )
    limiter = StreamClientLimiter(quota, clock=clock)
    limiter.acquire_client("c1")
    limiter.acquire_client("c2")

    assert limiter.should_send_frame("c1", 60_000) == (True, 0.0)
    # FPS drop on c1 (same timestamp).
    assert limiter.should_send_frame("c1", 10_000)[0] is False
    # Bandwidth drop on c2 (only 40_000 tokens left, requesting 50_000).
    assert limiter.should_send_frame("c2", 50_000)[0] is False
    # Allowed on c2 with 40_000 bytes.
    assert limiter.should_send_frame("c2", 40_000) == (True, 0.0)

    clock.advance(0.5)  # +25_000 tokens
    snap = limiter.stats()
    assert set(snap.keys()) == {
        "active_clients",
        "max_clients",
        "frames_sent",
        "frames_dropped_fps",
        "frames_dropped_bandwidth",
        "bytes_sent",
        "available_tokens_bytes",
    }
    assert snap["active_clients"] == 2
    assert snap["max_clients"] == 3
    assert snap["frames_sent"] == 2
    assert snap["frames_dropped_fps"] == 1
    assert snap["frames_dropped_bandwidth"] == 1
    assert snap["bytes_sent"] == 100_000
    assert snap["available_tokens_bytes"] == pytest.approx(25_000.0)

    # Must be strictly JSON-serializable.
    encoded = json.dumps(snap)
    assert json.loads(encoded) == snap


# ---------------------------------------------------------------------------
# Thread safety
# ---------------------------------------------------------------------------


def test_thread_safety_capacity_and_bandwidth_budget():
    clock = FakeClock(start=1000.0)
    quota = StreamQuota(
        max_clients=4,
        max_fps_per_client=1000.0,
        max_total_bytes_per_sec=100_000,
        burst_bytes=200_000,
    )
    limiter = StreamClientLimiter(quota, clock=clock)

    # 1. Concurrent client_session admission must never exceed max_clients.
    barrier = threading.Barrier(12)
    admitted = []
    rejected = []
    record_lock = threading.Lock()

    def try_admit(idx: int) -> None:
        barrier.wait()
        cid = f"client-{idx}"
        try:
            with limiter.client_session(cid):
                with record_lock:
                    admitted.append(cid)
                    assert limiter.stats()["active_clients"] <= quota.max_clients
                # Hold slot briefly while peers contend.
                threading.Event().wait(0.02)
        except StreamCapacityError:
            with record_lock:
                rejected.append(cid)

    with ThreadPoolExecutor(max_workers=12) as pool:
        futures = [pool.submit(try_admit, i) for i in range(12)]
        for fut in futures:
            fut.result()

    assert len(admitted) + len(rejected) == 12
    assert len(admitted) >= quota.max_clients
    assert limiter.stats()["active_clients"] == 0

    # 2. Concurrent frame sends at a fixed timestamp cannot exceed burst_bytes.
    for i in range(4):
        assert limiter.acquire_client(f"sender-{i}") is True

    send_barrier = threading.Barrier(4)
    allowed_counts = [0] * 4

    def send_frames(worker_idx: int) -> None:
        cid = f"sender-{worker_idx}"
        send_barrier.wait()
        for _ in range(50):
            ok, _ = limiter.should_send_frame(cid, 10_000)
            if ok:
                allowed_counts[worker_idx] += 1

    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = [pool.submit(send_frames, i) for i in range(4)]
        for fut in futures:
            fut.result()

    snap = limiter.stats()
    assert snap["frames_sent"] == sum(allowed_counts)
    # At fixed t=1000.0, each of the 4 clients can send at most 1 frame (FPS)
    # and total bytes cannot exceed burst_bytes (200_000).
    assert snap["frames_sent"] == 4
    assert snap["bytes_sent"] == 40_000
    assert snap["frames_sent"] + snap["frames_dropped_fps"] + snap["frames_dropped_bandwidth"] == 200
    assert snap["bytes_sent"] <= quota.burst_bytes
