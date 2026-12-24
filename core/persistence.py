"""Bounded asynchronous persistence writer for disk snapshots and SQLite rows.

A single dedicated daemon thread drains a bounded ``queue.Queue`` so live frame
processing and signal transitions never block on ``cv2.imwrite`` or SQLite
commits.  SQLite stays in WAL mode so concurrent Flask readers do not block the
writer thread.
"""

from __future__ import annotations

import logging
import queue
import threading
import time
from dataclasses import dataclass
from typing import Any

from core.db import Database
from detection.violations import ViolationDetector

logger = logging.getLogger("traffic.persistence")

DEFAULT_QUEUE_SIZE = 256


@dataclass(frozen=True, slots=True)
class SnapshotWriteEvent:
    path: str
    frame: Any


@dataclass(frozen=True, slots=True)
class ViolationRecordEvent:
    violation_type: str
    lane_id: str | None = None
    vehicle_class: str | None = None
    confidence: float | None = None
    bbox: list | None = None
    details: dict | None = None
    snapshot: str | None = None


@dataclass(frozen=True, slots=True)
class SignalEvent:
    lane_id: str
    new_state: str
    previous_state: str | None = None
    reason: str = ""
    duration: float | None = None


@dataclass(frozen=True, slots=True)
class LaneMetricsEvent:
    lane_counts: dict[str, int]
    levels: dict[str, str]


PersistenceEvent = SnapshotWriteEvent | ViolationRecordEvent | SignalEvent | LaneMetricsEvent


class AsyncPersistenceWriter:
    """Single-thread bounded queue writer for violation JPEGs and SQLite rows."""

    def __init__(self, db: Database, *, max_queue_size: int = DEFAULT_QUEUE_SIZE):
        self.db = db
        self.max_queue_size = max(1, int(max_queue_size))
        self._queue: queue.Queue[PersistenceEvent] = queue.Queue(maxsize=self.max_queue_size)
        self._enqueue_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._closed = False
        self._dropped_events = 0
        self._processed_events = 0
        self._thread = threading.Thread(
            target=self._run,
            name="traffic-persistence-writer",
            daemon=True,
        )
        self._thread.start()

    @property
    def dropped_events(self) -> int:
        return self._dropped_events

    @property
    def processed_events(self) -> int:
        return self._processed_events

    @property
    def queue_depth(self) -> int:
        return self._queue.qsize()

    @property
    def closed(self) -> bool:
        return self._closed

    def enqueue(self, event: PersistenceEvent) -> bool:
        """Enqueue an event without blocking. Returns False if closed or full."""
        with self._enqueue_lock:
            if self._closed:
                return False
            try:
                self._queue.put_nowait(event)
                return True
            except queue.Full:
                self._dropped_events += 1
                logger.warning(
                    "persistence queue full (maxsize=%d, dropped=%d); dropping %s",
                    self.max_queue_size,
                    self._dropped_events,
                    type(event).__name__,
                )
                return False

    def flush(self, timeout: float = 5.0) -> bool:
        """Wait until all currently queued events have been written."""
        deadline = time.monotonic() + max(0.0, float(timeout))
        with self._queue.all_tasks_done:
            while self._queue.unfinished_tasks:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._queue.all_tasks_done.wait(timeout=remaining)
            return True

    def close(self, timeout: float = 5.0) -> bool:
        """Stop accepting new events, drain pending writes, and stop the thread."""
        with self._enqueue_lock:
            self._closed = True
            self._stop_event.set()
        if self._thread.is_alive():
            self._thread.join(timeout=max(0.0, float(timeout)))
        return not self._thread.is_alive()

    def _run(self) -> None:
        while not self._stop_event.is_set() or not self._queue.empty():
            try:
                event = self._queue.get(timeout=0.05)
            except queue.Empty:
                continue
            try:
                self._handle(event)
                self._processed_events += 1
            except Exception as exc:  # pragma: no cover - writer thread must never crash
                logger.warning("async persistence failed for %s: %s", type(event).__name__, exc)
            finally:
                self._queue.task_done()

    def _handle(self, event: PersistenceEvent) -> None:
        if isinstance(event, SnapshotWriteEvent):
            ViolationDetector.write_snapshot(event.path, event.frame)
        elif isinstance(event, ViolationRecordEvent):
            self.db.log_violation(
                event.violation_type,
                lane_id=event.lane_id,
                vehicle_class=event.vehicle_class,
                confidence=event.confidence,
                bbox=event.bbox,
                details=event.details,
                snapshot=event.snapshot,
            )
        elif isinstance(event, SignalEvent):
            self.db.log_signal_event(
                event.lane_id,
                event.new_state,
                previous_state=event.previous_state,
                reason=event.reason,
                duration=event.duration,
            )
        elif isinstance(event, LaneMetricsEvent):
            self.db.log_lane_metrics(event.lane_counts, event.levels)
