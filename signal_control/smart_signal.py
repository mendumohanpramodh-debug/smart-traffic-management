"""Adaptive, time-based traffic signal controller.

The controller runs a real phase state machine:

    GREEN(min_green..max_green) -> YELLOW -> ALL_RED -> next GREEN

The green lane is chosen from the current demand (vehicles per lane).  A lane
with heavy demand is allowed to keep the green up to ``max_green``; an empty
lane yields after ``min_green``.  Emergency priority overrides the cycle for a
bounded duration and then hands control back to the adaptive scheduler.
"""

from __future__ import annotations

import logging
import math
import threading
import time
from datetime import datetime, timezone

logger = logging.getLogger("traffic.signal")


class SmartSignalController:
    def __init__(self, config: dict | None = None, on_change=None, lock: threading.RLock | None = None):
        cfg = config or {}
        signal_cfg = cfg.get("signal", cfg)
        lanes_raw = cfg.get("lanes", ["north", "east", "south", "west"])
        if isinstance(lanes_raw, dict):
            self.lanes = list(lanes_raw.keys())
        elif isinstance(lanes_raw, list) and lanes_raw:
            self.lanes = list(lanes_raw)
        else:
            self.lanes = ["north", "east", "south", "west"]

        self.min_green = float(signal_cfg.get("min_green", 8))
        self.max_green = float(signal_cfg.get("max_green", 45))
        self.yellow = float(signal_cfg.get("yellow", 3))
        self.all_red = float(signal_cfg.get("all_red", 1))
        self.adaptive = bool(signal_cfg.get("adaptive", True))
        self.on_change = on_change
        self._lock = lock if lock is not None else threading.RLock()
        self._pending_events: list[tuple[str, str, str, str, float | None]] = []

        self.state = {lane: {"state": "RED", "remaining": 0.0} for lane in self.lanes}
        self.demand = {lane: 0 for lane in self.lanes}
        self.green_lane: str | None = None
        self.phase_state = "ALL_RED"
        self.phase_started = 0.0
        self.phase_until = 0.0
        self._last_index = -1
        self._emergency_lane: str | None = None
        self._emergency_until = 0.0
        self._emergency_duration = 0.0
        self._emergency_reason: str | None = None
        self._initialized = False

    # ------------------------------------------------------------------
    def _now(self, now: float | None) -> float:
        return time.monotonic() if now is None else now

    def _emit(self, lane: str, previous: str, new: str, reason: str, duration: float | None = None) -> None:
        if previous == new:
            return
        self._pending_events.append((lane, previous, new, reason, duration))

    def _drain_events(self) -> list[tuple[str, str, str, str, float | None]]:
        events = self._pending_events
        self._pending_events = []
        return events

    def _dispatch_events(self, events: list[tuple[str, str, str, str, float | None]]) -> None:
        if not events or not self.on_change:
            return
        for lane, previous, new, reason, duration in events:
            try:
                self.on_change(lane, previous, new, reason, duration)
            except Exception as exc:  # pragma: no cover - persistence must not break control
                logger.warning("signal change callback failed: %s", exc)

    def _set_lane(self, lane: str, new_state: str, remaining: float, reason: str) -> None:
        previous = self.state[lane]["state"]
        self.state[lane] = {"state": new_state, "remaining": max(0.0, remaining)}
        self._emit(lane, previous, new_state, reason, remaining)

    def _set_all_red(self) -> None:
        for lane in self.lanes:
            self._set_lane(lane, "RED", 0.0, "all-red clearance")

    # ------------------------------------------------------------------
    def _start_phase(self, lane: str, now: float, reason: str, duration: float | None = None) -> None:
        phase_duration = self.min_green if duration is None else max(1.0, float(duration))
        self.green_lane = lane
        self.phase_state = "GREEN"
        self.phase_started = now
        self.phase_until = now + phase_duration
        for other in self.lanes:
            if other != lane:
                self._set_lane(other, "RED", 0.0, reason)
        self._set_lane(lane, "GREEN", phase_duration, reason)
        logger.info("green phase -> %s (%s)", lane, reason)

    def _to_yellow(self, now: float) -> None:
        if not self.green_lane:
            return
        self.phase_state = "YELLOW"
        self.phase_started = now
        self.phase_until = now + self.yellow
        self._set_lane(self.green_lane, "YELLOW", self.yellow, "green expired")

    def _to_all_red(self, now: float) -> None:
        self.phase_state = "ALL_RED"
        self.phase_started = now
        self.phase_until = now + self.all_red
        self._set_all_red()

    def _pick_next(self, now: float) -> None:
        candidates = [lane for lane in self.lanes if lane != self.green_lane]
        if not candidates:
            candidates = list(self.lanes)
        if self.adaptive:
            # Highest demand first; tie-break round-robin for fairness.
            best_demand = max(self.demand.get(lane, 0) for lane in candidates)
            shortlist = [lane for lane in candidates if self.demand.get(lane, 0) == best_demand]
        else:
            shortlist = candidates
        if not shortlist:
            shortlist = candidates
        # round-robin among the shortlist
        indexed = sorted(shortlist, key=lambda lane: self.lanes.index(lane))
        next_lane = indexed[(self._last_index + 1) % len(indexed)]
        self._last_index = self.lanes.index(next_lane)
        self._start_phase(next_lane, now, "adaptive demand" if self.adaptive else "round-robin")

    # ------------------------------------------------------------------
    def _update_locked(self, density_analysis: dict | None = None, now: float | None = None) -> None:
        now = self._now(now)
        if density_analysis:
            counts = density_analysis.get("lane_counts")
            if isinstance(counts, dict):
                for lane in self.lanes:
                    self.demand[lane] = int(counts.get(lane, self.demand.get(lane, 0)))

        if not self._initialized:
            self._initialized = True
            self._pick_next(now)
            return

        # Emergency priority
        if self._emergency_lane and now < self._emergency_until:
            remaining = self._emergency_until - now
            if self.phase_state != "GREEN" or self.green_lane != self._emergency_lane:
                self._start_phase(
                    self._emergency_lane,
                    now,
                    self._emergency_reason or "emergency priority",
                    duration=remaining,
                )
            self.phase_until = self._emergency_until
            self.state[self._emergency_lane]["remaining"] = remaining
            return
        if self._emergency_lane and now >= self._emergency_until:
            logger.info("emergency priority ended for %s", self._emergency_lane)
            self._emergency_lane = None
            self._emergency_until = 0.0
            self._emergency_duration = 0.0
            self._emergency_reason = None
            self._to_yellow(now)
            return

        if self.phase_state == "GREEN":
            remaining = self.phase_until - now
            # Extend a busy lane while it is under max_green.
            if self.adaptive and self.demand.get(self.green_lane, 0) >= 6:
                elapsed = now - self.phase_started
                if elapsed < self.max_green and remaining < 2.0:
                    extension = min(self.max_green - elapsed, 5.0)
                    if extension > 0:
                        self.phase_until += extension
                        remaining = self.phase_until - now
            self.state[self.green_lane]["remaining"] = max(0.0, remaining)
            if remaining <= 0:
                self._to_yellow(now)
            return

        if self.phase_state == "YELLOW":
            remaining = self.phase_until - now
            if self.green_lane:
                self.state[self.green_lane]["remaining"] = max(0.0, remaining)
            if remaining <= 0:
                self._to_all_red(now)
            return

        if self.phase_state == "ALL_RED":
            if now >= self.phase_until:
                self._pick_next(now)

    def update(self, density_analysis: dict | None = None, now: float | None = None) -> None:
        with self._lock:
            try:
                self._update_locked(density_analysis, now)
            finally:
                events = self._drain_events()
        self._dispatch_events(events)

    # ------------------------------------------------------------------
    def force_green(
        self,
        lane: str,
        duration: float = 30.0,
        reason: str = "manual override",
        now: float | None = None,
    ) -> None:
        with self._lock:
            if lane not in self.lanes:
                raise ValueError(f"unknown lane {lane!r}")
            now = time.monotonic() if now is None else now
            bounded_duration = max(1.0, float(duration))
            try:
                self._initialized = True
                self._emergency_lane = lane
                self._emergency_duration = bounded_duration
                self._emergency_reason = reason
                self._emergency_until = now + bounded_duration
                self._start_phase(lane, now, reason, duration=bounded_duration)
            finally:
                events = self._drain_events()
        logger.info("priority green forced for %s for %.0fs", lane, bounded_duration)
        self._dispatch_events(events)

    def handle_emergency_vehicle(
        self,
        lane: str,
        vehicle_type: str = "EMERGENCY",
        duration: float = 30.0,
        now: float | None = None,
    ) -> None:
        self.force_green(lane, duration, reason=f"emergency: {vehicle_type}", now=now)

    def clear_emergency(self, now: float | None = None) -> None:
        events: list[tuple[str, str, str, str, float | None]] = []
        with self._lock:
            if self._emergency_lane:
                logger.info("emergency priority cleared by operator")
                try:
                    self._emergency_lane = None
                    self._emergency_until = 0.0
                    self._emergency_duration = 0.0
                    self._emergency_reason = None
                    self._to_yellow(time.monotonic() if now is None else now)
                finally:
                    events = self._drain_events()
        self._dispatch_events(events)

    @property
    def emergency_active(self) -> bool:
        with self._lock:
            return bool(self._emergency_lane and time.monotonic() < self._emergency_until)

    # ------------------------------------------------------------------
    def get_signal_status(self, now: float | None = None) -> dict:
        with self._lock:
            now = time.monotonic() if now is None else now
            emergency = bool(self._emergency_lane and now < self._emergency_until)
            emergency_remaining = round(max(0.0, self._emergency_until - now), 1) if emergency else 0.0
            signals = {}
            for lane, info in self.state.items():
                remaining = info["remaining"]
                if emergency and lane == self._emergency_lane and self.phase_state == "GREEN":
                    remaining = max(0.0, self._emergency_until - now)
                elif lane == self.green_lane and self.phase_state in ("GREEN", "YELLOW"):
                    remaining = max(0.0, self.phase_until - now)
                signals[lane] = {
                    "state": info["state"],
                    "remaining": round(float(remaining), 1),
                    "demand": self.demand.get(lane, 0),
                }
            emergency_info = {
                "active": emergency,
                "lane": self._emergency_lane if emergency else None,
                "remaining": emergency_remaining,
                "duration": round(float(self._emergency_duration), 1) if emergency else 0.0,
                "reason": self._emergency_reason if emergency else None,
            }
            return {
                "signals": signals,
                "green_lane": self.green_lane,
                "phase": self.phase_state,
                "emergency": emergency,
                "emergency_lane": self._emergency_lane if emergency else None,
                "emergency_info": emergency_info,
                "min_green": self.min_green,
                "max_green": self.max_green,
                "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            }

    def draw_signal_status(self, frame):
        import cv2

        with self._lock:
            snapshot = [(lane, info["state"], info["remaining"]) for lane, info in self.state.items()]

        y = 24
        for lane, state, remaining_val in snapshot:
            color = {"GREEN": (0, 220, 0), "YELLOW": (0, 220, 255), "RED": (0, 0, 255)}.get(state, (200, 200, 200))
            remaining = int(math.ceil(remaining_val))
            cv2.putText(
                frame,
                f"{lane.upper():5s} {state:6s} {remaining:02d}s",
                (10, y),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.55,
                color,
                2,
                cv2.LINE_AA,
            )
            y += 24
        return frame
