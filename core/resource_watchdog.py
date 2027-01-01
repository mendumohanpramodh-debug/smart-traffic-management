"""Process memory, file descriptor, and thread-count watchdog monitor.

Stdlib-only observability utility for long-running services. Samples process
RSS memory, open file descriptors, and active thread count, checks absolute
thresholds and monotonic RSS growth trends, and supports an optional daemon
monitoring loop with alert callbacks.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
import os
import sys
import threading
import time
from typing import Any

try:
    import resource
except ImportError:  # pragma: no cover - non-POSIX platforms (e.g. Windows)
    resource = None  # type: ignore[assignment]

_PROC_STATUS_PATH = "/proc/self/status"
_PROC_FD_PATH = "/proc/self/fd"


@dataclass(frozen=True)
class ResourceSnapshot:
    """Point-in-time snapshot of current process resource consumption."""

    timestamp: float
    rss_mb: float
    open_fds: int
    thread_count: int

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation."""
        return {
            "timestamp": float(self.timestamp),
            "rss_mb": float(self.rss_mb),
            "open_fds": int(self.open_fds),
            "thread_count": int(self.thread_count),
        }


@dataclass(frozen=True)
class WatchdogThresholds:
    """Alert thresholds for the process resource watchdog."""

    max_rss_mb: float = 1024.0
    max_open_fds: int = 512
    max_threads: int = 128
    growth_window: int = 5
    rss_growth_mb_threshold: float = 100.0

    def __post_init__(self) -> None:
        if isinstance(self.max_rss_mb, bool) or not (self.max_rss_mb > 0):
            raise ValueError("max_rss_mb must be a positive number")
        if isinstance(self.max_open_fds, bool) or self.max_open_fds <= 0:
            raise ValueError("max_open_fds must be a positive integer")
        if isinstance(self.max_threads, bool) or self.max_threads <= 0:
            raise ValueError("max_threads must be a positive integer")
        if isinstance(self.growth_window, bool) or self.growth_window < 2:
            raise ValueError("growth_window must be at least 2")
        if isinstance(self.rss_growth_mb_threshold, bool) or not (
            self.rss_growth_mb_threshold > 0
        ):
            raise ValueError("rss_growth_mb_threshold must be a positive number")

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary of threshold settings."""
        return {
            "max_rss_mb": float(self.max_rss_mb),
            "max_open_fds": int(self.max_open_fds),
            "max_threads": int(self.max_threads),
            "growth_window": int(self.growth_window),
            "rss_growth_mb_threshold": float(self.rss_growth_mb_threshold),
        }


def _read_rss_mb() -> float:
    """Read current resident set size (RSS) in megabytes.

    On Linux, prefers current VmRSS from ``/proc/self/status`` because
    ``resource.getrusage`` only reports peak RSS. Falls back to
    ``resource.getrusage`` when ``/proc/self/status`` is unavailable.
    """
    try:
        with open(_PROC_STATUS_PATH, "r", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("VmRSS:"):
                    parts = line.split()
                    if len(parts) >= 2:
                        rss_kb = float(parts[1])
                        return rss_kb / 1024.0
    except (OSError, ValueError):
        pass

    if resource is not None:
        try:
            ru_maxrss = float(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
            if sys.platform == "darwin":
                return ru_maxrss / (1024.0 * 1024.0)
            return ru_maxrss / 1024.0
        except (OSError, AttributeError, ValueError):
            pass

    return 0.0


def _count_open_fds() -> int:
    """Count open file descriptors from ``/proc/self/fd``, or return -1."""
    try:
        return len(os.listdir(_PROC_FD_PATH))
    except OSError:
        return -1


def sample_process_resources() -> ResourceSnapshot:
    """Collect a live ``ResourceSnapshot`` for the current Python process."""
    return ResourceSnapshot(
        timestamp=time.time(),
        rss_mb=_read_rss_mb(),
        open_fds=_count_open_fds(),
        thread_count=threading.active_count(),
    )


class ResourceWatchdog:
    """Monitor process RSS, open file descriptors, thread count, and RSS leaks."""

    def __init__(
        self,
        thresholds: WatchdogThresholds | None = None,
        sampler: Callable[[], ResourceSnapshot] | None = None,
        on_alert: Callable[[dict[str, Any]], None] | None = None,
        history_size: int = 60,
    ) -> None:
        if isinstance(history_size, bool) or history_size < 1:
            raise ValueError("history_size must be at least 1")

        self._thresholds = thresholds if thresholds is not None else WatchdogThresholds()
        self._sampler = sampler if sampler is not None else sample_process_resources
        self._on_alert = on_alert
        self._history_size = int(history_size)

        self._lock = threading.Lock()
        self._history: deque[ResourceSnapshot] = deque(maxlen=self._history_size)
        self._last_result: dict[str, Any] | None = None
        self._total_checks: int = 0
        self._total_alerts: int = 0

        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._interval_s: float | None = None

    @property
    def thresholds(self) -> WatchdogThresholds:
        """Return the configured watchdog thresholds."""
        return self._thresholds

    @property
    def is_running(self) -> bool:
        """Return True if the background monitoring thread is currently alive."""
        with self._lock:
            return self._thread is not None and self._thread.is_alive()

    def _evaluate_alerts_locked(
        self, snapshot: ResourceSnapshot
    ) -> list[dict[str, Any]]:
        """Evaluate threshold and monotonic RSS growth alerts (caller holds lock)."""
        alerts: list[dict[str, Any]] = []
        t = self._thresholds

        if snapshot.rss_mb > t.max_rss_mb:
            alerts.append(
                {
                    "kind": "rss_threshold",
                    "metric": "rss_mb",
                    "value": float(snapshot.rss_mb),
                    "threshold": float(t.max_rss_mb),
                    "message": (
                        f"RSS {snapshot.rss_mb:.1f} MB exceeds "
                        f"threshold {t.max_rss_mb:.1f} MB"
                    ),
                }
            )

        if snapshot.open_fds >= 0 and snapshot.open_fds > t.max_open_fds:
            alerts.append(
                {
                    "kind": "open_fds_threshold",
                    "metric": "open_fds",
                    "value": int(snapshot.open_fds),
                    "threshold": int(t.max_open_fds),
                    "message": (
                        f"Open FDs {snapshot.open_fds} exceeds "
                        f"threshold {t.max_open_fds}"
                    ),
                }
            )

        if snapshot.thread_count > t.max_threads:
            alerts.append(
                {
                    "kind": "thread_count_threshold",
                    "metric": "thread_count",
                    "value": int(snapshot.thread_count),
                    "threshold": int(t.max_threads),
                    "message": (
                        f"Thread count {snapshot.thread_count} exceeds "
                        f"threshold {t.max_threads}"
                    ),
                }
            )

        if len(self._history) >= t.growth_window:
            window = list(self._history)[-t.growth_window :]
            is_monotonic_increase = all(
                window[i].rss_mb < window[i + 1].rss_mb
                for i in range(len(window) - 1)
            )
            if is_monotonic_increase:
                growth_mb = window[-1].rss_mb - window[0].rss_mb
                if growth_mb >= t.rss_growth_mb_threshold:
                    alerts.append(
                        {
                            "kind": "rss_leak_trend",
                            "metric": "rss_mb",
                            "value": round(float(growth_mb), 3),
                            "threshold": float(t.rss_growth_mb_threshold),
                            "window": int(t.growth_window),
                            "message": (
                                f"Monotonic RSS growth of {growth_mb:.1f} MB over "
                                f"{t.growth_window} samples exceeds "
                                f"threshold {t.rss_growth_mb_threshold:.1f} MB"
                            ),
                        }
                    )

        return alerts

    def check_once(self) -> dict[str, Any]:
        """Run a single resource check, record history, and invoke alert callback."""
        snapshot = self._sampler()

        with self._lock:
            self._history.append(snapshot)
            alerts = self._evaluate_alerts_locked(snapshot)
            result: dict[str, Any] = {
                "healthy": len(alerts) == 0,
                "snapshot": snapshot.to_dict(),
                "alerts": alerts,
            }
            self._last_result = {
                "healthy": result["healthy"],
                "snapshot": dict(result["snapshot"]),
                "alerts": [dict(a) for a in alerts],
            }
            self._total_checks += 1
            self._total_alerts += len(alerts)

        if alerts and self._on_alert is not None:
            self._on_alert(result)

        return result

    def get_history(self) -> list[dict[str, Any]]:
        """Return a thread-safe copy of recorded resource snapshots."""
        with self._lock:
            return [snap.to_dict() for snap in self._history]

    def get_status(self) -> dict[str, Any]:
        """Return a thread-safe summary of current watchdog state."""
        with self._lock:
            last_result_copy: dict[str, Any] | None = None
            if self._last_result is not None:
                last_result_copy = {
                    "healthy": self._last_result["healthy"],
                    "snapshot": dict(self._last_result["snapshot"]),
                    "alerts": [dict(a) for a in self._last_result["alerts"]],
                }
            return {
                "running": self._thread is not None and self._thread.is_alive(),
                "interval_s": self._interval_s,
                "total_checks": self._total_checks,
                "total_alerts": self._total_alerts,
                "history_count": len(self._history),
                "history_size": self._history_size,
                "thresholds": self._thresholds.to_dict(),
                "last_result": last_result_copy,
            }

    def start(self, interval_s: float = 30.0) -> None:
        """Start the background daemon monitoring loop."""
        if isinstance(interval_s, bool) or not (interval_s > 0):
            raise ValueError("interval_s must be a positive number")

        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._interval_s = float(interval_s)
            self._stop_event.clear()
            thread = threading.Thread(
                target=self._run_loop,
                args=(self._interval_s,),
                name="resource-watchdog",
                daemon=True,
            )
            self._thread = thread
            thread.start()

    def _run_loop(self, interval_s: float) -> None:
        """Background daemon loop executing periodic checks until stopped."""
        while not self._stop_event.is_set():
            try:
                self.check_once()
            except Exception:
                # Keep the daemon loop resilient against transient sampler/callback errors.
                pass
            self._stop_event.wait(interval_s)

    def stop(self, timeout: float = 5.0) -> None:
        """Signal the background daemon loop to stop and wait for exit."""
        self._stop_event.set()
        with self._lock:
            thread = self._thread

        if (
            thread is not None
            and thread.is_alive()
            and thread is not threading.current_thread()
        ):
            thread.join(timeout=timeout)

        with self._lock:
            if self._thread is thread and (thread is None or not thread.is_alive()):
                self._thread = None
