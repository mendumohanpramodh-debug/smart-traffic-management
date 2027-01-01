"""Deterministic injectable clock abstraction.

Provides a lightweight, 100% stdlib clock interface (`Clock`) with a
production implementation (`SystemClock`) and a thread-safe deterministic
test clock (`FrozenClock`) for zero-flake time-dependent tests, signal
controllers, and rate limiters.
"""

from __future__ import annotations

import math
import threading
import time
from datetime import datetime, timezone
from typing import Protocol, runtime_checkable

__all__ = [
    "Clock",
    "FrozenClock",
    "SystemClock",
    "parse_utc_iso",
]


def _validate_finite(value: float, name: str) -> float:
    """Validate that ``value`` is a finite real number (excluding ``bool``)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be a finite int or float, got {type(value).__name__}")
    result = float(value)
    if not math.isfinite(result):
        raise ValueError(f"{name} must be finite, got {value!r}")
    return result


def _validate_non_negative_finite(value: float, name: str) -> float:
    """Validate that ``value`` is a finite real number >= 0."""
    result = _validate_finite(value, name)
    if result < 0.0:
        raise ValueError(f"{name} must be >= 0, got {value!r}")
    return result


def _format_utc_iso(dt: datetime) -> str:
    """Format a timezone-aware datetime as an ISO-8601 UTC string ending in ``Z``."""
    utc_dt = dt.astimezone(timezone.utc)
    return utc_dt.isoformat(timespec="seconds").replace("+00:00", "Z")


@runtime_checkable
class Clock(Protocol):
    """Protocol defining wall-clock, monotonic, and UTC time accessors."""

    def now(self) -> float:
        """Return the current Unix epoch timestamp in seconds."""
        ...

    def monotonic(self) -> float:
        """Return a monotonic clock reading in seconds."""
        ...

    def utc_now(self) -> datetime:
        """Return the current timezone-aware UTC ``datetime``."""
        ...

    def utc_now_iso(self) -> str:
        """Return the current UTC time as an ISO-8601 string ending in ``Z``."""
        ...


class SystemClock:
    """Production ``Clock`` backed by the OS wall and monotonic clocks."""

    def now(self) -> float:
        return time.time()

    def monotonic(self) -> float:
        return time.monotonic()

    def utc_now(self) -> datetime:
        return datetime.now(timezone.utc)

    def utc_now_iso(self) -> str:
        return _format_utc_iso(self.utc_now())


class FrozenClock:
    """Thread-safe deterministic ``Clock`` for repeatable tests and simulations."""

    def __init__(
        self,
        epoch: float = 1700000000.0,
        monotonic_start: float = 0.0,
    ) -> None:
        self._epoch: float = _validate_finite(epoch, "epoch")
        self._monotonic: float = _validate_finite(monotonic_start, "monotonic_start")
        self._lock = threading.Lock()

    def now(self) -> float:
        with self._lock:
            return self._epoch

    def monotonic(self) -> float:
        with self._lock:
            return self._monotonic

    def utc_now(self) -> datetime:
        with self._lock:
            epoch = self._epoch
        return datetime.fromtimestamp(epoch, tz=timezone.utc)

    def utc_now_iso(self) -> str:
        return _format_utc_iso(self.utc_now())

    def advance(self, seconds: float) -> float:
        """Atomically advance both epoch and monotonic clocks by ``seconds``.

        Returns the updated epoch timestamp.
        """
        delta = _validate_non_negative_finite(seconds, "seconds")
        with self._lock:
            self._epoch += delta
            self._monotonic += delta
            return self._epoch

    def set_epoch(self, epoch: float) -> None:
        """Set the epoch clock directly without modifying the monotonic clock."""
        new_epoch = _validate_finite(epoch, "epoch")
        with self._lock:
            self._epoch = new_epoch

    def sleep(self, seconds: float) -> None:
        """Advance the virtual clock by ``seconds`` without blocking wall time."""
        self.advance(seconds)


def parse_utc_iso(value: str) -> datetime:
    """Parse an ISO-8601 timestamp with ``Z`` or offset and normalize to UTC.

    Supports trailing ``Z``/``z`` as well as explicit offsets such as ``+00:00``
    or ``+05:30``. Naive timestamps without timezone information are rejected.
    """
    if not isinstance(value, str):
        raise TypeError(f"value must be a str, got {type(value).__name__}")
    raw = value.strip()
    if not raw:
        raise ValueError("ISO-8601 timestamp must not be empty")

    if raw.endswith(("Z", "z")):
        normalized = f"{raw[:-1]}+00:00"
    else:
        normalized = raw

    parsed = datetime.fromisoformat(normalized)
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(f"ISO-8601 timestamp must include timezone info: {value!r}")
    return parsed.astimezone(timezone.utc)
