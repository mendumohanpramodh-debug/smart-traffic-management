"""Standalone, stdlib-only camera stream failover manager.

Provides resilient multi-source video ingestion by monitoring a primary
``StreamSource``, failing over cleanly to a secondary fallback source after
consecutive failures or exceptions, transitioning to ``DEGRADED_OFFLINE`` when
no healthy source is available, and periodically probing the primary source to
automatically fail back once recovered.
"""

from __future__ import annotations

import math
import threading
import time
from dataclasses import dataclass
from enum import Enum
from typing import Any, Callable, Protocol, runtime_checkable

__all__ = [
    "FailoverConfig",
    "FailoverState",
    "StreamSource",
    "StreamFailoverManager",
]


def _validate_real_number(name: str, value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite real number, got {type(value).__name__}")
    numeric = float(value)
    if not math.isfinite(numeric):
        raise ValueError(f"{name} must be finite, got {value!r}")
    return numeric


@dataclass(frozen=True)
class FailoverConfig:
    """Configuration for :class:`StreamFailoverManager`."""

    failure_threshold: int = 3
    primary_retry_interval_s: float = 30.0
    cooldown_s: float = 5.0

    def __post_init__(self) -> None:
        if isinstance(self.failure_threshold, bool) or not isinstance(self.failure_threshold, int):
            raise ValueError(
                f"failure_threshold must be an integer >= 1, got {self.failure_threshold!r}"
            )
        if self.failure_threshold < 1:
            raise ValueError(
                f"failure_threshold must be >= 1, got {self.failure_threshold!r}"
            )

        retry_interval = _validate_real_number(
            "primary_retry_interval_s", self.primary_retry_interval_s
        )
        if retry_interval <= 0.0:
            raise ValueError(
                f"primary_retry_interval_s must be > 0, got {self.primary_retry_interval_s!r}"
            )

        cooldown = _validate_real_number("cooldown_s", self.cooldown_s)
        if cooldown < 0.0:
            raise ValueError(f"cooldown_s must be >= 0, got {self.cooldown_s!r}")


class FailoverState(str, Enum):
    """Active operational state of a :class:`StreamFailoverManager`."""

    PRIMARY = "PRIMARY"
    FALLBACK = "FALLBACK"
    DEGRADED_OFFLINE = "DEGRADED_OFFLINE"


@runtime_checkable
class StreamSource(Protocol):
    """Minimal protocol for a readable, closeable frame/stream source."""

    def read(self) -> tuple[bool, Any]:
        """Return ``(ok, frame)`` for the next frame."""
        ...

    def close(self) -> None:
        """Release any resources held by this stream source."""
        ...


class StreamFailoverManager:
    """Thread-safe stream failover and automatic primary recovery manager."""

    def __init__(
        self,
        primary_factory: Callable[[], StreamSource],
        fallback_factory: Callable[[], StreamSource] | None = None,
        *,
        config: FailoverConfig | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if not callable(primary_factory):
            raise TypeError("primary_factory must be callable")
        if fallback_factory is not None and not callable(fallback_factory):
            raise TypeError("fallback_factory must be callable or None")
        if config is not None and not isinstance(config, FailoverConfig):
            raise TypeError("config must be a FailoverConfig instance or None")
        if not callable(clock):
            raise TypeError("clock must be callable")

        self._primary_factory = primary_factory
        self._fallback_factory = fallback_factory
        self._config = config if config is not None else FailoverConfig()
        self._clock = clock

        self._lock = threading.RLock()
        self._state: FailoverState = FailoverState.PRIMARY
        self._active_source: StreamSource | None = None
        self._consecutive_failures: int = 0
        self._failover_count: int = 0
        self._failback_count: int = 0
        self._last_transition_ts: float | None = None
        self._last_primary_probe_ts: float | None = None
        self._last_error: str | None = None
        self._closed: bool = False

    @property
    def state(self) -> FailoverState:
        with self._lock:
            return self._state

    @property
    def config(self) -> FailoverConfig:
        return self._config

    @property
    def closed(self) -> bool:
        with self._lock:
            return self._closed

    def __enter__(self) -> StreamFailoverManager:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def _resolve_now(self, now: float | None) -> float:
        raw = self._clock() if now is None else now
        return _validate_real_number("now", raw)

    @staticmethod
    def _safe_close(source: StreamSource | None) -> None:
        if source is None:
            return
        try:
            source.close()
        except Exception:
            pass

    @staticmethod
    def _try_open(
        factory: Callable[[], StreamSource],
    ) -> tuple[StreamSource | None, str | None]:
        try:
            source = factory()
        except Exception as exc:
            return None, f"{type(exc).__name__}: {exc}"
        if source is None:
            return None, "source factory returned None"
        return source, None

    @staticmethod
    def _try_read(source: StreamSource) -> tuple[bool, Any, str | None]:
        try:
            result = source.read()
        except Exception as exc:
            return False, None, f"{type(exc).__name__}: {exc}"

        if not isinstance(result, tuple) or len(result) != 2:
            return False, None, f"invalid read result: {result!r}"

        ok, frame = result
        if bool(ok):
            return True, frame, None
        return False, None, "source read returned False"

    def _should_probe_primary(self, ts: float) -> bool:
        probe_elapsed = (
            self._last_primary_probe_ts is None
            or (ts - self._last_primary_probe_ts) >= self._config.primary_retry_interval_s
        )
        cooldown_elapsed = (
            self._last_transition_ts is None
            or (ts - self._last_transition_ts) >= self._config.cooldown_s
        )
        return probe_elapsed and cooldown_elapsed

    def _probe_primary(self, ts: float) -> tuple[bool, Any]:
        self._last_primary_probe_ts = ts
        candidate, open_err = self._try_open(self._primary_factory)
        if candidate is None:
            self._last_error = open_err
            return False, None

        ok, frame, read_err = self._try_read(candidate)
        if ok:
            self._safe_close(self._active_source)
            self._active_source = candidate
            self._state = FailoverState.PRIMARY
            self._consecutive_failures = 0
            self._failback_count += 1
            self._last_transition_ts = ts
            self._last_error = None
            return True, frame

        self._safe_close(candidate)
        self._last_error = read_err
        return False, None

    def _transition_to_degraded(self, ts: float) -> None:
        self._safe_close(self._active_source)
        self._active_source = None
        self._state = FailoverState.DEGRADED_OFFLINE
        self._consecutive_failures = 0
        self._last_transition_ts = ts
        self._last_primary_probe_ts = ts

    def _failover_from_primary(self, ts: float) -> tuple[bool, Any]:
        self._safe_close(self._active_source)
        self._active_source = None
        self._consecutive_failures = 0
        self._failover_count += 1
        self._last_transition_ts = ts
        self._last_primary_probe_ts = ts

        if self._fallback_factory is None:
            self._state = FailoverState.DEGRADED_OFFLINE
            return False, None

        self._state = FailoverState.FALLBACK
        return self._read_from_fallback(ts)

    def _read_from_primary(self, ts: float) -> tuple[bool, Any]:
        if self._active_source is None:
            source, open_err = self._try_open(self._primary_factory)
            if source is None:
                self._consecutive_failures += 1
                self._last_error = open_err
                if self._consecutive_failures >= self._config.failure_threshold:
                    return self._failover_from_primary(ts)
                return False, None
            self._active_source = source

        ok, frame, read_err = self._try_read(self._active_source)
        if ok:
            self._consecutive_failures = 0
            self._last_error = None
            return True, frame

        self._consecutive_failures += 1
        self._last_error = read_err
        if self._consecutive_failures >= self._config.failure_threshold:
            return self._failover_from_primary(ts)
        return False, None

    def _read_from_fallback(self, ts: float) -> tuple[bool, Any]:
        assert self._fallback_factory is not None
        if self._active_source is None:
            source, open_err = self._try_open(self._fallback_factory)
            if source is None:
                self._consecutive_failures += 1
                self._last_error = open_err
                if self._consecutive_failures >= self._config.failure_threshold:
                    self._transition_to_degraded(ts)
                return False, None
            self._active_source = source

        ok, frame, read_err = self._try_read(self._active_source)
        if ok:
            self._consecutive_failures = 0
            self._last_error = None
            return True, frame

        self._consecutive_failures += 1
        self._last_error = read_err
        if self._consecutive_failures >= self._config.failure_threshold:
            self._transition_to_degraded(ts)
        return False, None

    def read(self, now: float | None = None) -> tuple[bool, Any]:
        """Read the next frame, managing failover and automatic recovery."""
        with self._lock:
            if self._closed:
                return False, None

            ts = self._resolve_now(now)

            if self._state == FailoverState.PRIMARY:
                return self._read_from_primary(ts)

            if self._state == FailoverState.FALLBACK:
                if self._should_probe_primary(ts):
                    ok, frame = self._probe_primary(ts)
                    if ok:
                        return True, frame
                return self._read_from_fallback(ts)

            # FailoverState.DEGRADED_OFFLINE
            if self._should_probe_primary(ts):
                ok, frame = self._probe_primary(ts)
                if ok:
                    return True, frame
            return False, None

    def close(self) -> None:
        """Close any active stream source and prevent further reads."""
        with self._lock:
            self._closed = True
            source = self._active_source
            self._active_source = None
            self._safe_close(source)

    def status(self, now: float | None = None) -> dict[str, Any]:
        """Return a JSON-serializable snapshot of manager health and counters."""
        with self._lock:
            ts = self._resolve_now(now)

            if self._state == FailoverState.PRIMARY and self._active_source is not None:
                active_source: str | None = "primary"
            elif self._state == FailoverState.FALLBACK and self._active_source is not None:
                active_source = "fallback"
            else:
                active_source = None

            seconds_since_transition = (
                max(0.0, ts - self._last_transition_ts)
                if self._last_transition_ts is not None
                else None
            )

            next_probe_in_s: float | None = None
            if not self._closed and self._state in (
                FailoverState.FALLBACK,
                FailoverState.DEGRADED_OFFLINE,
            ):
                probe_due = (
                    self._last_primary_probe_ts + self._config.primary_retry_interval_s
                    if self._last_primary_probe_ts is not None
                    else ts
                )
                cooldown_due = (
                    self._last_transition_ts + self._config.cooldown_s
                    if self._last_transition_ts is not None
                    else ts
                )
                next_probe_in_s = max(0.0, max(probe_due, cooldown_due) - ts)

            return {
                "state": self._state.value,
                "active_source": active_source,
                "failover_count": self._failover_count,
                "failback_count": self._failback_count,
                "consecutive_failures": self._consecutive_failures,
                "last_transition_timestamp": self._last_transition_ts,
                "last_primary_probe_timestamp": self._last_primary_probe_ts,
                "seconds_since_transition": seconds_since_transition,
                "next_primary_probe_in_s": next_probe_in_s,
                "has_fallback": self._fallback_factory is not None,
                "closed": self._closed,
                "last_error": self._last_error,
                "config": {
                    "failure_threshold": self._config.failure_threshold,
                    "primary_retry_interval_s": float(self._config.primary_retry_interval_s),
                    "cooldown_s": float(self._config.cooldown_s),
                },
            }
