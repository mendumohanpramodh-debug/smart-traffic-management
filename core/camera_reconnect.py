"""Production-grade camera/RTSP stream reconnection manager.

Provides bounded exponential backoff with injectable jitter, a three-state
circuit breaker (``closed``, ``open``, ``half_open``), credential redaction for
diagnostic error messages, and an interruptible ``read_with_reconnect`` helper.
"""

from __future__ import annotations

import logging
import math
import random
import re
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from enum import Enum
from typing import Any
from urllib.parse import urlsplit, urlunsplit

logger = logging.getLogger("traffic.camera_reconnect")

try:
    from core.config import redact_source as _config_redact_source
except Exception:  # pragma: no cover - defensive fallback when core.config is unavailable
    _config_redact_source = None

_URL_RE = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://[^\s'\"<>]+")
_TRAILING_PUNCT = ".,;:)"


class CircuitState(str, Enum):
    """Circuit breaker states for camera reconnection."""

    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


def _fallback_redact_source(source: Any) -> Any:
    """Fallback URL credential redactor used when ``core.config.redact_source`` is unavailable."""
    if not isinstance(source, str) or "://" not in source:
        return source
    parsed = urlsplit(source)
    if not parsed.scheme:
        return source

    def _mask(userinfo: str) -> str:
        if ":" in userinfo:
            username, _, _ = userinfo.partition(":")
            if username:
                return f"{username}:***"
        return "***"

    if "@" in parsed.netloc:
        userinfo, hostport = parsed.netloc.rsplit("@", 1)
        return urlunsplit((parsed.scheme, f"{_mask(userinfo)}@{hostport}", parsed.path, parsed.query, parsed.fragment))

    if ":" in parsed.netloc and "@" in parsed.path:
        invalid_port = False
        try:
            _ = parsed.port
        except ValueError:
            invalid_port = True
        if invalid_port:
            combined = f"{parsed.netloc}{parsed.path}"
            userinfo, rest = combined.rsplit("@", 1)
            hostport, sep, path_tail = rest.partition("/")
            new_path = f"/{path_tail}" if sep else ""
            return urlunsplit((parsed.scheme, f"{_mask(userinfo)}@{hostport}", new_path, parsed.query, parsed.fragment))

    return source


def _redact_url(value: Any) -> Any:
    """Redact a single camera source/URL using ``core.config.redact_source`` if available."""
    redactor = _config_redact_source if _config_redact_source is not None else _fallback_redact_source
    return redactor(value)


def redact_error_text(error: BaseException | str | None) -> str | None:
    """Convert an error to a string with any embedded URL credentials redacted."""
    if error is None:
        return None
    if isinstance(error, BaseException):
        text = str(error).strip() or type(error).__name__
    else:
        text = str(error)

    def _replace(match: re.Match[str]) -> str:
        token = match.group(0)
        stripped = token.rstrip(_TRAILING_PUNCT)
        suffix = token[len(stripped):]
        return f"{_redact_url(stripped)}{suffix}"

    return _URL_RE.sub(_replace, text)


@dataclass(frozen=True)
class ReconnectPolicy:
    """Configuration policy for exponential backoff, jitter, and circuit breaking."""

    initial_delay: float = 0.5
    max_delay: float = 30.0
    multiplier: float = 2.0
    jitter: float = 0.2
    max_retries: int | None = None
    circuit_open_after: int = 10
    circuit_reset_seconds: float = 60.0

    def __post_init__(self) -> None:
        for name in ("initial_delay", "max_delay", "multiplier", "jitter", "circuit_reset_seconds"):
            value = getattr(self, name)
            if not isinstance(value, (int, float)) or not math.isfinite(value):
                raise ValueError(f"{name} must be a finite number")
        if self.initial_delay < 0.0:
            raise ValueError("initial_delay must be >= 0.0")
        if self.max_delay < self.initial_delay:
            raise ValueError("max_delay must be >= initial_delay")
        if self.multiplier < 1.0:
            raise ValueError("multiplier must be >= 1.0")
        if not (0.0 <= self.jitter <= 1.0):
            raise ValueError("jitter must be within [0.0, 1.0]")
        if self.max_retries is not None and self.max_retries < 0:
            raise ValueError("max_retries must be >= 0 or None")
        if self.circuit_open_after < 0:
            raise ValueError("circuit_open_after must be >= 0")
        if self.circuit_reset_seconds < 0.0:
            raise ValueError("circuit_reset_seconds must be >= 0.0")


class CameraReconnectManager:
    """Tracks reconnection attempts, backoff delays, and circuit-breaker state."""

    def __init__(
        self,
        policy: ReconnectPolicy | None = None,
        *,
        source: Any = None,
        clock: Callable[[], float] = time.monotonic,
        rng: Any = None,
    ) -> None:
        self._policy = policy if policy is not None else ReconnectPolicy()
        self._source = _redact_url(source)
        self._clock = clock
        self._rng = rng if rng is not None else random.Random()
        self._lock = threading.RLock()

        self._state: CircuitState = CircuitState.CLOSED
        self._consecutive_failures: int = 0
        self._total_failures: int = 0
        self._total_successes: int = 0
        self._total_reconnects: int = 0
        self._last_error: str | None = None
        self._last_delay: float = 0.0
        self._circuit_opened_at: float | None = None

    @property
    def policy(self) -> ReconnectPolicy:
        return self._policy

    @property
    def state(self) -> CircuitState:
        with self._lock:
            self._refresh_circuit_state_unlocked()
            return self._state

    @property
    def consecutive_failures(self) -> int:
        with self._lock:
            return self._consecutive_failures

    @property
    def last_error(self) -> str | None:
        with self._lock:
            return self._last_error

    @property
    def retries_exhausted(self) -> bool:
        with self._lock:
            return self._retries_exhausted_unlocked()

    def _retries_exhausted_unlocked(self) -> bool:
        return self._policy.max_retries is not None and self._consecutive_failures > self._policy.max_retries

    def _refresh_circuit_state_unlocked(self) -> None:
        if self._state is CircuitState.OPEN and self._circuit_opened_at is not None:
            elapsed = self._clock() - self._circuit_opened_at
            if elapsed >= self._policy.circuit_reset_seconds:
                self._state = CircuitState.HALF_OPEN

    def _circuit_retry_after_unlocked(self) -> float:
        self._refresh_circuit_state_unlocked()
        if self._state is not CircuitState.OPEN or self._circuit_opened_at is None:
            return 0.0
        remaining = self._policy.circuit_reset_seconds - (self._clock() - self._circuit_opened_at)
        return max(0.0, remaining)

    def _sample_jitter(self, delta: float) -> float:
        if hasattr(self._rng, "uniform") and callable(self._rng.uniform):
            return float(self._rng.uniform(-delta, delta))
        if callable(self._rng):
            sample = float(self._rng())
            return (2.0 * sample - 1.0) * delta
        raise TypeError("rng must provide a .uniform(a, b) method or be callable")

    def compute_delay(self, attempt: int | None = None) -> float:
        """Compute bounded exponential backoff with jitter for a 1-indexed attempt."""
        with self._lock:
            effective_attempt = max(1, self._consecutive_failures) if attempt is None else attempt
            if effective_attempt < 1:
                raise ValueError("attempt must be >= 1")

            if self._policy.initial_delay == 0.0:
                base = 0.0
            else:
                try:
                    raw = self._policy.initial_delay * (self._policy.multiplier ** (effective_attempt - 1))
                except OverflowError:
                    raw = self._policy.max_delay
                base = min(self._policy.max_delay, raw)

            if self._policy.jitter > 0.0 and base > 0.0:
                delta = base * self._policy.jitter
                delay = base + self._sample_jitter(delta)
            else:
                delay = base

            return max(0.0, min(self._policy.max_delay, delay))

    def can_attempt(self) -> bool:
        """Return True if a connection/read attempt is currently permitted."""
        with self._lock:
            self._refresh_circuit_state_unlocked()
            if self._retries_exhausted_unlocked():
                return False
            return self._state is not CircuitState.OPEN

    def circuit_retry_after(self) -> float:
        """Return seconds remaining until an open circuit transitions to ``half_open``."""
        with self._lock:
            return self._circuit_retry_after_unlocked()

    def record_failure(self, error: BaseException | str | None = None) -> float:
        """Record a failed open/read attempt, update circuit state, and return backoff delay."""
        with self._lock:
            self._refresh_circuit_state_unlocked()
            self._consecutive_failures += 1
            self._total_failures += 1
            if error is not None:
                self._last_error = redact_error_text(error)

            now = self._clock()
            if self._state is CircuitState.HALF_OPEN:
                self._state = CircuitState.OPEN
                self._circuit_opened_at = now
                logger.warning(
                    "camera reconnect circuit re-opened after half-open probe failure (source=%s, error=%s)",
                    self._source,
                    self._last_error,
                )
            elif (
                self._state is CircuitState.CLOSED
                and self._policy.circuit_open_after > 0
                and self._consecutive_failures >= self._policy.circuit_open_after
            ):
                self._state = CircuitState.OPEN
                self._circuit_opened_at = now
                logger.warning(
                    "camera reconnect circuit opened after %d consecutive failures (source=%s, error=%s)",
                    self._consecutive_failures,
                    self._source,
                    self._last_error,
                )
            elif self._state is CircuitState.OPEN:
                self._circuit_opened_at = now

            delay = self.compute_delay(self._consecutive_failures)
            self._last_delay = delay
            return delay

    def record_success(self) -> None:
        """Record a successful frame read, resetting failure counters and closing the circuit."""
        with self._lock:
            if self._consecutive_failures > 0 or self._state is not CircuitState.CLOSED:
                self._total_reconnects += 1
            self._total_successes += 1
            self._consecutive_failures = 0
            self._last_error = None
            self._last_delay = 0.0
            self._state = CircuitState.CLOSED
            self._circuit_opened_at = None

    def reset(self) -> None:
        """Reset failure tracking and circuit-breaker state back to initial ``closed`` state."""
        with self._lock:
            self._state = CircuitState.CLOSED
            self._consecutive_failures = 0
            self._last_error = None
            self._last_delay = 0.0
            self._circuit_opened_at = None

    def snapshot(self) -> dict[str, Any]:
        """Return a JSON-serializable diagnostics snapshot of manager state."""
        with self._lock:
            self._refresh_circuit_state_unlocked()
            return {
                "source": self._source,
                "state": self._state.value,
                "consecutive_failures": self._consecutive_failures,
                "total_failures": self._total_failures,
                "total_successes": self._total_successes,
                "total_reconnects": self._total_reconnects,
                "last_error": self._last_error,
                "last_delay": self._last_delay,
                "circuit_retry_after": self._circuit_retry_after_unlocked(),
                "retries_exhausted": self._retries_exhausted_unlocked(),
                "policy": {
                    "initial_delay": self._policy.initial_delay,
                    "max_delay": self._policy.max_delay,
                    "multiplier": self._policy.multiplier,
                    "jitter": self._policy.jitter,
                    "max_retries": self._policy.max_retries,
                    "circuit_open_after": self._policy.circuit_open_after,
                    "circuit_reset_seconds": self._policy.circuit_reset_seconds,
                },
            }


def _safe_close(handle: Any, close_fn: Callable[[Any], Any] | None = None) -> None:
    if handle is None:
        return
    try:
        if close_fn is not None:
            close_fn(handle)
        elif hasattr(handle, "release") and callable(handle.release):
            handle.release()
        elif hasattr(handle, "close") and callable(handle.close):
            handle.close()
    except Exception:  # pragma: no cover - best-effort cleanup
        logger.debug("ignoring error while closing camera handle", exc_info=True)


def _interruptible_sleep(
    seconds: float,
    stop_event: threading.Event,
    sleep_fn: Callable[[float], Any] | None,
) -> None:
    if seconds <= 0.0 or stop_event.is_set():
        return
    if sleep_fn is None:
        stop_event.wait(seconds)
    else:
        sleep_fn(seconds)


def read_with_reconnect(
    open_fn: Callable[[], Any],
    read_fn: Callable[[Any], Any],
    stop_event: threading.Event | None = None,
    sleep_fn: Callable[[float], Any] | None = None,
    *,
    manager: CameraReconnectManager | None = None,
    policy: ReconnectPolicy | None = None,
    close_fn: Callable[[Any], Any] | None = None,
) -> Iterator[Any]:
    """Yield frames from a camera source, reconnecting cleanly on transient failures.

    Parameters
    ----------
    open_fn:
        Zero-argument callable that opens and returns a camera capture handle.
    read_fn:
        Callable taking the capture handle and returning either an OpenCV-style
        ``(ok, frame)`` tuple or a frame object directly (``None`` signals failure).
    stop_event:
        Optional :class:`threading.Event`. When set, the generator exits
        immediately without performing additional reconnect attempts or sleeps.
    sleep_fn:
        Optional callable accepting a delay in seconds. When omitted, defaults
        to ``stop_event.wait`` so backoff sleeps wake up immediately on stop.
    manager:
        Optional :class:`CameraReconnectManager` instance to reuse for tracking
        and diagnostics. If omitted, a new manager is created with ``policy``.
    policy:
        Optional :class:`ReconnectPolicy` used when ``manager`` is not provided.
    close_fn:
        Optional cleanup callable invoked on stale handles before reconnecting
        and on exit. Defaults to calling ``.release()`` or ``.close()`` if present.
    """
    stop = stop_event if stop_event is not None else threading.Event()
    mgr = manager if manager is not None else CameraReconnectManager(policy=policy)
    handle: Any = None

    try:
        while not stop.is_set():
            if not mgr.can_attempt():
                if mgr.retries_exhausted:
                    break
                wait_s = mgr.circuit_retry_after()
                if wait_s > 0.0:
                    _interruptible_sleep(wait_s, stop, sleep_fn)
                    if stop.is_set():
                        break
                continue

            if handle is None:
                try:
                    candidate = open_fn()
                    if candidate is None or (
                        hasattr(candidate, "isOpened")
                        and callable(candidate.isOpened)
                        and not candidate.isOpened()
                    ):
                        _safe_close(candidate, close_fn)
                        raise RuntimeError("camera source failed to open")
                    handle = candidate
                except Exception as exc:
                    delay = mgr.record_failure(exc)
                    if mgr.retries_exhausted or stop.is_set():
                        break
                    wait_s = mgr.circuit_retry_after() if mgr.state is CircuitState.OPEN else delay
                    _interruptible_sleep(wait_s, stop, sleep_fn)
                    continue

            try:
                result = read_fn(handle)
                if isinstance(result, tuple) and len(result) == 2 and isinstance(result[0], bool):
                    ok, frame = result
                    if not ok or frame is None:
                        raise RuntimeError("camera frame read returned empty frame")
                else:
                    if result is None:
                        raise RuntimeError("camera frame read returned None")
                    frame = result
            except Exception as exc:
                _safe_close(handle, close_fn)
                handle = None
                delay = mgr.record_failure(exc)
                if mgr.retries_exhausted or stop.is_set():
                    break
                wait_s = mgr.circuit_retry_after() if mgr.state is CircuitState.OPEN else delay
                _interruptible_sleep(wait_s, stop, sleep_fn)
                continue

            mgr.record_success()
            if stop.is_set():
                break
            yield frame
    finally:
        _safe_close(handle, close_fn)
