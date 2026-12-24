"""Standalone MJPEG/video stream bandwidth and FPS rate limiter.

Strictly stdlib-only controller designed to protect edge and CPU-bound
deployments from viewer overload by enforcing:
- Maximum concurrent client sessions (`max_clients`),
- Per-client minimum frame interval (`1.0 / max_fps_per_client`), and
- Aggregate token-bucket byte rate (`max_total_bytes_per_sec`, `burst_bytes`).
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
import math
import threading
import time
from typing import Any

__all__ = [
    "StreamCapacityError",
    "StreamQuota",
    "StreamClientLimiter",
]

_FPS_EPSILON = 1e-12
_TOKEN_EPSILON = 1e-9


class StreamCapacityError(RuntimeError):
    """Raised when a stream client cannot be admitted because capacity is full."""


def _validate_positive_int(name: str, value: Any) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{name} must be a positive integer, got {value!r}")


def _validate_positive_float(name: str, value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a positive finite number, got {value!r}")
    numeric = float(value)
    if not math.isfinite(numeric) or numeric <= 0.0:
        raise ValueError(f"{name} must be a positive finite number, got {value!r}")
    return numeric


def _validate_client_id(client_id: Any) -> str:
    if not isinstance(client_id, str) or not client_id.strip():
        raise ValueError(f"client_id must be a non-empty string, got {client_id!r}")
    return client_id


@dataclass(frozen=True)
class StreamQuota:
    """Immutable streaming quota configuration."""

    max_clients: int = 8
    max_fps_per_client: float = 15.0
    max_total_bytes_per_sec: int = 4_000_000
    burst_bytes: int = 1_000_000

    def __post_init__(self) -> None:
        _validate_positive_int("max_clients", self.max_clients)
        fps = _validate_positive_float("max_fps_per_client", self.max_fps_per_client)
        object.__setattr__(self, "max_fps_per_client", fps)
        _validate_positive_int("max_total_bytes_per_sec", self.max_total_bytes_per_sec)
        _validate_positive_int("burst_bytes", self.burst_bytes)

    @property
    def min_frame_interval_sec(self) -> float:
        """Minimum allowed interval in seconds between frames for a single client."""
        return 1.0 / self.max_fps_per_client


class StreamClientLimiter:
    """Thread-safe MJPEG/video stream client, FPS, and aggregate bandwidth limiter."""

    def __init__(
        self,
        quota: StreamQuota | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if quota is None:
            quota = StreamQuota()
        elif not isinstance(quota, StreamQuota):
            raise TypeError(f"quota must be a StreamQuota instance or None, got {type(quota).__name__}")
        if not callable(clock):
            raise TypeError("clock must be callable")

        self._quota = quota
        self._clock = clock
        self._min_interval = quota.min_frame_interval_sec
        self._lock = threading.Lock()

        # Maps active client_id -> timestamp of last allowed frame (or None before first frame).
        self._clients: dict[str, float | None] = {}

        # Aggregate token bucket initialized full at burst_bytes.
        self._tokens: float = float(quota.burst_bytes)
        self._last_refill: float = self._read_clock(None)

        # Accounting counters.
        self._frames_sent: int = 0
        self._frames_dropped_fps: int = 0
        self._frames_dropped_bandwidth: int = 0
        self._bytes_sent: int = 0

    @property
    def quota(self) -> StreamQuota:
        """Return the immutable quota governing this limiter."""
        return self._quota

    def _read_clock(self, now: float | None) -> float:
        raw = self._clock() if now is None else now
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            raise ValueError(f"timestamp must be a finite number, got {raw!r}")
        ts = float(raw)
        if not math.isfinite(ts):
            raise ValueError(f"timestamp must be finite, got {raw!r}")
        return ts

    def _refill_locked(self, now: float) -> None:
        elapsed = now - self._last_refill
        if elapsed > 0.0:
            refilled = self._tokens + elapsed * self._quota.max_total_bytes_per_sec
            self._tokens = min(float(self._quota.burst_bytes), refilled)
            self._last_refill = now

    def acquire_client(self, client_id: str) -> bool:
        """Register a stream client if capacity permits.

        Idempotent for an already-registered ``client_id`` (returns ``True``).
        Returns ``False`` when ``max_clients`` active clients are already registered.
        """
        _validate_client_id(client_id)
        with self._lock:
            if client_id in self._clients:
                return True
            if len(self._clients) >= self._quota.max_clients:
                return False
            self._clients[client_id] = None
            return True

    def release_client(self, client_id: str) -> bool:
        """Unregister a stream client.

        Returns ``True`` if the client was active and removed, ``False`` otherwise.
        """
        with self._lock:
            if client_id in self._clients:
                del self._clients[client_id]
                return True
            return False

    @contextmanager
    def client_session(self, client_id: str) -> Iterator[str]:
        """Context manager acquiring a client slot and guaranteeing cleanup on exit.

        Raises :class:`StreamCapacityError` when the limiter is at full capacity.
        """
        if not self.acquire_client(client_id):
            raise StreamCapacityError(
                f"Stream capacity reached ({self._quota.max_clients} active clients); "
                f"cannot admit client {client_id!r}"
            )
        try:
            yield client_id
        finally:
            self.release_client(client_id)

    def should_send_frame(
        self,
        client_id: str,
        frame_bytes: int,
        *,
        now: float | None = None,
    ) -> tuple[bool, float]:
        """Evaluate whether a frame of size ``frame_bytes`` may be sent to ``client_id``.

        Non-blocking: checks per-client minimum frame interval first, then the
        aggregate token bucket. Returns ``(True, 0.0)`` when allowed, or
        ``(False, wait_seconds)`` when throttled.
        """
        _validate_client_id(client_id)
        if isinstance(frame_bytes, bool) or not isinstance(frame_bytes, int) or frame_bytes < 0:
            raise ValueError(f"frame_bytes must be a non-negative integer, got {frame_bytes!r}")

        with self._lock:
            if client_id not in self._clients:
                raise KeyError(f"Client {client_id!r} is not registered")

            ts = self._read_clock(now)
            self._refill_locked(ts)

            # 1. Per-client FPS pacing check.
            last_sent = self._clients[client_id]
            if last_sent is not None:
                elapsed = ts - last_sent
                wait_fps = self._min_interval - elapsed
                if wait_fps > _FPS_EPSILON:
                    self._frames_dropped_fps += 1
                    return False, wait_fps

            # 2. Aggregate token-bucket bandwidth check.
            deficit = float(frame_bytes) - self._tokens
            if deficit > _TOKEN_EPSILON:
                wait_bw = deficit / self._quota.max_total_bytes_per_sec
                self._frames_dropped_bandwidth += 1
                return False, wait_bw

            # 3. Admit frame and update state.
            self._tokens = max(0.0, self._tokens - float(frame_bytes))
            self._clients[client_id] = ts
            self._frames_sent += 1
            self._bytes_sent += frame_bytes
            return True, 0.0

    def stats(self, now: float | None = None) -> dict[str, int | float]:
        """Return a JSON-serializable snapshot of limiter state and counters."""
        with self._lock:
            ts = self._read_clock(now)
            self._refill_locked(ts)
            return {
                "active_clients": len(self._clients),
                "max_clients": self._quota.max_clients,
                "frames_sent": self._frames_sent,
                "frames_dropped_fps": self._frames_dropped_fps,
                "frames_dropped_bandwidth": self._frames_dropped_bandwidth,
                "bytes_sent": self._bytes_sent,
                "available_tokens_bytes": round(self._tokens, 6),
            }
