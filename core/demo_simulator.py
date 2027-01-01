"""Deterministic synthetic traffic simulator for turnkey demos and tests.

Generates realistic multi-lane traffic states (vehicle counts, density scores
and levels, adaptive signal phase countdowns, occasional emergency vehicle
priority events, and sample violations) without requiring a physical camera,
GPU, or downloaded YOLO weights.

When ``cv2`` and ``numpy`` are installed, ``SyntheticTrafficSimulator`` also
synthesizes a clean annotated intersection JPEG frame suitable for the
dashboard MJPEG ``/stream`` and ``/snapshot.jpg`` endpoints.  If either library
is unavailable, frame synthesis gracefully degrades to ``None``.
"""

from __future__ import annotations

import copy
import math
import random
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from core.config import load_config
from core.db import Database
from signal_control.smart_signal import SmartSignalController

DENSITY_COLORS: dict[str, tuple[int, int, int]] = {
    "CLEAR": (80, 200, 120),
    "LIGHT": (80, 200, 220),
    "MODERATE": (0, 200, 255),
    "HEAVY": (0, 140, 255),
    "CONGESTED": (60, 60, 230),
}

VEHICLE_CLASSES: tuple[str, ...] = ("car", "car", "car", "motorcycle", "bus", "truck", "bicycle")
EMERGENCY_TYPES: tuple[str, ...] = ("AMBULANCE", "FIRE_TRUCK", "POLICE")
DEFAULT_BASE_UTC = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)


def categorize_density(count: int) -> str:
    """Map a lane vehicle count to the standard five-tier density level."""
    if count <= 3:
        return "CLEAR"
    if count <= 8:
        return "LIGHT"
    if count <= 15:
        return "MODERATE"
    if count <= 25:
        return "HEAVY"
    return "CONGESTED"


def density_score(count: int, max_capacity: int = 30) -> float:
    """Compute a normalized density score in ``[0.0, 1.0]`` for a lane count."""
    capacity = max(1, int(max_capacity))
    return round(min(1.0, max(0.0, float(count) / capacity)), 3)


def _import_cv_stack() -> tuple[Any, Any] | tuple[None, None]:
    """Lazily import ``cv2`` and ``numpy``; return ``(None, None)`` if absent."""
    try:
        import cv2
        import numpy as np

        return cv2, np
    except Exception:
        return None, None


class _SyntheticDetectorInfo:
    """Lightweight detector facade matching ``BaseDetector`` for the dashboard."""

    def __init__(self, classes: list[str] | None = None):
        self.available = True
        self.model_name = "synthetic-demo"
        self.load_error = ""
        self._classes = sorted(classes or ["bicycle", "bus", "car", "motorcycle", "truck"])

    def model_info(self) -> dict[str, Any]:
        return {
            "available": True,
            "name": self.model_name,
            "path": None,
            "error": "",
            "confidence": 0.9,
            "imgsz": 640,
            "device": "cpu (synthetic)",
            "classes": list(self._classes),
        }


class SyntheticTrafficSimulator:
    """Deterministic multi-lane traffic simulator compatible with the dashboard.

    Can be driven step-by-step in tests or CLI dry-runs (``realtime=False``) or
    passed directly as ``processor`` to ``dashboard.app.create_app(..., start_worker=False)``
    with a background ticker thread for a turnkey live demonstration.
    """

    def __init__(
        self,
        config: dict[str, Any] | None = None,
        *,
        db: Database | None = None,
        seed: int = 42,
        lanes: list[str] | None = None,
        max_lane_capacity: int = 30,
        emergency_probability: float = 0.06,
        emergency_duration: float = 10.0,
        violation_probability: float = 0.14,
        render_frames: bool = True,
        resolution: tuple[int, int] | None = None,
        start_time: float = 0.0,
        realtime: bool = False,
        base_utc: datetime = DEFAULT_BASE_UTC,
    ):
        self.config: dict[str, Any] = copy.deepcopy(config) if config is not None else load_config()
        if lanes:
            self.config["lanes"] = {
                lane: self.config.get("lanes", {}).get(
                    lane,
                    {"name": f"{lane.title()} approach", "region": [[0.0, 0.0], [0.5, 0.0], [0.5, 0.5], [0.0, 0.5]]},
                )
                for lane in lanes
            }

        self.db = db
        self.seed = int(seed)
        self._rng = random.Random(self.seed)
        self.max_lane_capacity = max(5, int(max_lane_capacity))
        self.emergency_probability = min(1.0, max(0.0, float(emergency_probability)))
        self.emergency_duration = max(2.0, float(emergency_duration))
        self.violation_probability = min(1.0, max(0.0, float(violation_probability)))
        self.render_frames = bool(render_frames)
        self.realtime = bool(realtime)
        self._base_utc = base_utc

        res = resolution or tuple(self.config.get("resolution", [960, 540]))
        self.width = max(320, int(res[0]))
        self.height = max(240, int(res[1]))

        self._lock = threading.RLock()
        self._frame_cond = threading.Condition()
        self._frame_seq = 0
        self.latest_frame_jpeg: bytes | None = None
        self.latest_results: dict[str, Any] = {}

        self._persist_active = False
        self._signal_changes = 0
        self.signal_controller = SmartSignalController(
            self.config,
            on_change=self._on_signal_change,
            lock=self._lock,
        )
        self.lanes: list[str] = list(self.signal_controller.lanes)
        self.density_detector = _SyntheticDetectorInfo(
            self.config.get("models", {}).get("vehicle_classes")
        )

        self.start_time = float(start_time)
        self.sim_time = float(start_time)
        self.step_index = 0
        self._next_track_id = 1
        self._active_emergency_type: str | None = None
        self._active_emergency_lane: str | None = None
        self._last_emergency_step: int = -10

        # Seed initial per-lane counts and wave phase offsets deterministically.
        self._lane_counts: dict[str, int] = {
            lane: self._rng.randint(2, 10) for lane in self.lanes
        }
        self._lane_phase_offset: dict[str, float] = {
            lane: self._rng.uniform(0.0, 2.0 * math.pi) for lane in self.lanes
        }

        start_iso = (
            datetime.now(timezone.utc).isoformat(timespec="seconds")
            if self.realtime
            else self._base_utc.isoformat(timespec="seconds")
        )
        self.system_stats: dict[str, Any] = {
            "start_time": start_iso,
            "frames_processed": 0,
            "total_vehicles_detected": 0,
            "unique_vehicles": 0,
            "total_violations": 0,
            "emergency_events": 0,
            "signal_changes": 0,
            "current_vehicles": sum(self._lane_counts.values()),
            "fps": 1.0,
        }

    # ------------------------------------------------------------------
    def _on_signal_change(
        self,
        lane: str,
        previous: str,
        new: str,
        reason: str,
        duration: float | None,
    ) -> None:
        self._signal_changes += 1
        self.system_stats["signal_changes"] = self._signal_changes
        if self.db is not None and self._persist_active:
            self.db.log_signal_event(
                lane,
                new,
                previous_state=previous,
                reason=reason,
                duration=duration,
            )

    def _timestamp_iso(self) -> str:
        if self.realtime:
            return datetime.now(timezone.utc).isoformat(timespec="seconds")
        elapsed = max(0.0, self.sim_time - self.start_time)
        return (self._base_utc + timedelta(seconds=elapsed)).isoformat(timespec="seconds")

    # ------------------------------------------------------------------
    def _advance_lane_counts(self, green_lane: str | None, phase: str) -> int:
        """Update per-lane vehicle counts and return newly arrived vehicle count."""
        arrivals_total = 0
        for lane in self.lanes:
            count = self._lane_counts[lane]
            wave = 1.0 + 0.5 * math.sin((self.step_index * 0.25) + self._lane_phase_offset[lane])
            arrivals = int(round(self._rng.uniform(0.0, 1.7) * wave))
            arrivals_total += arrivals

            if lane == green_lane and phase == "GREEN":
                discharged = self._rng.randint(2, 5)
            elif lane == green_lane and phase == "YELLOW":
                discharged = self._rng.randint(1, 2)
            else:
                discharged = 0

            updated = max(0, min(self.max_lane_capacity, count + arrivals - discharged))
            self._lane_counts[lane] = updated
        return arrivals_total

    def _maybe_trigger_emergency(self, now: float) -> dict[str, Any]:
        """Deterministically trigger or report active simulated emergency vehicles."""
        status = self.signal_controller.get_signal_status(now=now)
        emergency_vehicles: list[dict[str, Any]] = []

        if status["emergency"]:
            lane = status["emergency_lane"] or self._active_emergency_lane or self.lanes[0]
            etype = self._active_emergency_type or "AMBULANCE"
            emergency_vehicles.append(
                {
                    "type": etype,
                    "lane_id": lane,
                    "confidence": 0.94,
                    "center": self._lane_center(lane),
                }
            )
            return {"emergency_vehicles": emergency_vehicles, "_status": "active", "triggered": False}

        self._active_emergency_type = None
        self._active_emergency_lane = None

        cooldown_ok = (self.step_index - self._last_emergency_step) >= 3
        if cooldown_ok and self.emergency_probability > 0.0 and self._rng.random() < self.emergency_probability:
            candidates = [lane for lane in self.lanes if lane != status.get("green_lane")] or self.lanes
            lane = self._rng.choice(candidates)
            etype = self._rng.choice(EMERGENCY_TYPES)
            self.signal_controller.handle_emergency_vehicle(
                lane,
                etype,
                duration=self.emergency_duration,
                now=now,
            )
            self._active_emergency_type = etype
            self._active_emergency_lane = lane
            self._last_emergency_step = self.step_index
            self.system_stats["emergency_events"] += 1
            emergency_vehicles.append(
                {
                    "type": etype,
                    "lane_id": lane,
                    "confidence": round(self._rng.uniform(0.88, 0.98), 3),
                    "center": self._lane_center(lane),
                }
            )
            return {"emergency_vehicles": emergency_vehicles, "_status": "active", "triggered": True}

        return {"emergency_vehicles": [], "_status": "active", "triggered": False}

    def _maybe_generate_violations(self, signal_status: dict[str, Any], ts_iso: str) -> dict[str, Any]:
        """Generate realistic sample RED_LIGHT or FOOTPATH violations."""
        red_light: list[dict[str, Any]] = []
        footpath: list[dict[str, Any]] = []

        if self.violation_probability > 0.0 and self._rng.random() < self.violation_probability:
            signals = signal_status.get("signals", {})
            red_lanes = [
                lane for lane in self.lanes
                if signals.get(lane, {}).get("state") == "RED" and self._lane_counts.get(lane, 0) > 0
            ]
            if red_lanes and self._rng.random() < 0.7:
                lane = self._rng.choice(red_lanes)
                vclass = self._rng.choice(VEHICLE_CLASSES)
                cx, cy = self._lane_center(lane)
                track_id = self._next_track_id
                self._next_track_id += 1
                red_light.append(
                    {
                        "type": "RED_LIGHT",
                        "lane_id": lane,
                        "vehicle_class": vclass,
                        "confidence": round(self._rng.uniform(0.72, 0.96), 3),
                        "bbox": [max(0, cx - 28), max(0, cy - 18), min(self.width, cx + 28), min(self.height, cy + 18)],
                        "track_id": track_id,
                        "timestamp": ts_iso,
                        "snapshot": None,
                    }
                )
            else:
                busy_lanes = [lane for lane in self.lanes if self._lane_counts.get(lane, 0) > 0] or self.lanes
                lane = self._rng.choice(busy_lanes)
                vclass = self._rng.choice(("motorcycle", "bicycle", "car"))
                cx, cy = self._lane_center(lane)
                track_id = self._next_track_id
                self._next_track_id += 1
                footpath.append(
                    {
                        "type": "FOOTPATH",
                        "lane_id": lane,
                        "vehicle_class": vclass,
                        "confidence": round(self._rng.uniform(0.68, 0.94), 3),
                        "bbox": [max(0, cx - 22), max(0, cy - 15), min(self.width, cx + 22), min(self.height, cy + 15)],
                        "track_id": track_id,
                        "timestamp": ts_iso,
                        "snapshot": None,
                    }
                )

        return {
            "red_light_violations": red_light,
            "footpath_violations": footpath,
            "helmet_violations": [],
            "total_violations": len(red_light) + len(footpath),
        }

    def _lane_center(self, lane: str) -> tuple[int, int]:
        w, h = self.width, self.height
        presets = {
            "north": (int(w * 0.44), int(h * 0.24)),
            "south": (int(w * 0.56), int(h * 0.76)),
            "east": (int(w * 0.76), int(h * 0.44)),
            "west": (int(w * 0.24), int(h * 0.56)),
        }
        if lane in presets:
            return presets[lane]
        idx = self.lanes.index(lane) if lane in self.lanes else 0
        angle = (2.0 * math.pi * idx) / max(1, len(self.lanes))
        return (int(w * (0.5 + 0.26 * math.cos(angle))), int(h * (0.5 + 0.26 * math.sin(angle))))

    # ------------------------------------------------------------------
    def step(
        self,
        dt: float = 1.0,
        *,
        persist: bool = True,
        render: bool | None = None,
    ) -> dict[str, Any]:
        """Advance the simulation by ``dt`` seconds and return the state snapshot."""
        if dt <= 0:
            raise ValueError("dt must be positive")

        with self._lock:
            self.step_index += 1
            if self.step_index > 1:
                self.sim_time += float(dt)
            now = self.sim_time
            ts_iso = self._timestamp_iso()

            pre_status = self.signal_controller.get_signal_status(now=now)
            new_arrivals = self._advance_lane_counts(pre_status.get("green_lane"), pre_status.get("phase", "ALL_RED"))

            lane_counts = dict(self._lane_counts)
            scores = {lane: density_score(count, self.max_lane_capacity) for lane, count in lane_counts.items()}
            density_levels = {
                lane: {
                    "vehicle_count": count,
                    "level": categorize_density(count),
                    "score": scores[lane],
                }
                for lane, count in lane_counts.items()
            }
            density = {
                "timestamp": ts_iso,
                "total_vehicles": sum(lane_counts.values()),
                "lane_counts": lane_counts,
                "density_scores": scores,
                "density_levels": density_levels,
                "detector": self.density_detector.model_info(),
            }

            self._persist_active = bool(persist)
            try:
                self.signal_controller.update(density, now=now)
                emergencies = self._maybe_trigger_emergency(now=now)
            finally:
                self._persist_active = False

            signals = self.signal_controller.get_signal_status(now=now)
            if not self.realtime:
                signals["updated_at"] = ts_iso

            violations = self._maybe_generate_violations(signals, ts_iso)

            self.system_stats["frames_processed"] = self.step_index
            self.system_stats["total_vehicles_detected"] += density["total_vehicles"]
            self.system_stats["unique_vehicles"] += new_arrivals
            self.system_stats["current_vehicles"] = density["total_vehicles"]
            self.system_stats["total_violations"] += violations["total_violations"]
            self.system_stats["signal_changes"] = self._signal_changes
            self.system_stats["fps"] = round(1.0 / float(dt), 1)

            state: dict[str, Any] = {
                "step": self.step_index,
                "sim_time": round(self.sim_time, 3),
                "timestamp": ts_iso,
                "frame_number": self.step_index,
                "lane_counts": lane_counts,
                "density_scores": scores,
                "density": density,
                "signals": signals,
                "emergencies": emergencies,
                "violations": violations,
                "stats": copy.deepcopy(self.system_stats),
                "detector": self.density_detector.model_info(),
            }
            self.latest_results = state

        if persist and self.db is not None:
            self._persist_step(state)

        should_render = self.render_frames if render is None else bool(render)
        if should_render:
            jpeg = self.render_frame_jpeg(state)
            if jpeg is not None:
                self.set_latest_jpeg(jpeg)

        return copy.deepcopy(state)

    def run_steps(
        self,
        steps: int,
        dt: float = 1.0,
        *,
        persist: bool = True,
        render: bool | None = None,
    ) -> list[dict[str, Any]]:
        """Execute ``steps`` consecutive simulation steps and return their states."""
        if steps < 0:
            raise ValueError("steps must be non-negative")
        return [self.step(dt=dt, persist=persist, render=render) for _ in range(steps)]

    def _persist_step(self, state: dict[str, Any]) -> None:
        if self.db is None:
            return
        density = state["density"]
        levels = {lane: info["level"] for lane, info in density["density_levels"].items()}
        self.db.log_lane_metrics(density["lane_counts"], levels)

        violations = state["violations"]
        for item in violations.get("red_light_violations", []):
            self.db.log_violation(
                "RED_LIGHT",
                lane_id=item["lane_id"],
                vehicle_class=item["vehicle_class"],
                confidence=item["confidence"],
                bbox=item["bbox"],
                details={"track_id": item["track_id"], "synthetic": True},
                snapshot=item.get("snapshot"),
                camera_id="demo-sim",
            )
        for item in violations.get("footpath_violations", []):
            self.db.log_violation(
                "FOOTPATH",
                lane_id=item["lane_id"],
                vehicle_class=item["vehicle_class"],
                confidence=item["confidence"],
                bbox=item["bbox"],
                details={"track_id": item["track_id"], "synthetic": True},
                snapshot=item.get("snapshot"),
                camera_id="demo-sim",
            )

    # ------------------------------------------------------------------
    # Optional OpenCV/JPEG frame synthesis (gracefully degrades if absent)
    def render_frame(self, state: dict[str, Any] | None = None):
        """Render an annotated synthetic intersection frame as a BGR numpy array.

        Returns ``None`` if ``cv2`` or ``numpy`` are not available.
        """
        cv2, np = _import_cv_stack()
        if cv2 is None or np is None:
            return None

        snap = state if state is not None else self.snapshot()
        w, h = self.width, self.height
        frame = np.full((h, w, 3), (26, 30, 36), dtype=np.uint8)

        cx, cy = w // 2, h // 2
        road_w = max(140, int(w * 0.24))
        road_h = max(120, int(h * 0.30))

        # Draw crossroad asphalt.
        cv2.rectangle(frame, (cx - road_w // 2, 0), (cx + road_w // 2, h), (52, 56, 64), -1)
        cv2.rectangle(frame, (0, cy - road_h // 2), (w, cy + road_h // 2), (52, 56, 64), -1)

        # Center dashed lane dividers.
        for y in range(10, h, 28):
            if not (cy - road_h // 2 - 8 <= y <= cy + road_h // 2 + 8):
                cv2.line(frame, (cx, y), (cx, min(h, y + 14)), (210, 210, 210), 2)
        for x in range(10, w, 28):
            if not (cx - road_w // 2 - 8 <= x <= cx + road_w // 2 + 8):
                cv2.line(frame, (x, cy), (min(w, x + 14), cy), (210, 210, 210), 2)

        # Stop lines around intersection box.
        stop_color = (230, 230, 230)
        cv2.line(frame, (cx - road_w // 2, cy - road_h // 2), (cx, cy - road_h // 2), stop_color, 3)
        cv2.line(frame, (cx, cy + road_h // 2), (cx + road_w // 2, cy + road_h // 2), stop_color, 3)
        cv2.line(frame, (cx + road_w // 2, cy - road_h // 2), (cx + road_w // 2, cy), stop_color, 3)
        cv2.line(frame, (cx - road_w // 2, cy), (cx - road_w // 2, cy + road_h // 2), stop_color, 3)

        density = snap.get("density", {})
        lane_counts = density.get("lane_counts", {})
        density_levels = density.get("density_levels", {})
        signals = snap.get("signals", {})
        signal_map = signals.get("signals", {})

        # Lane regions for the four standard cardinal approaches.
        lane_boxes = {
            "north": (cx - road_w // 2 + 8, 12, cx - 8, cy - road_h // 2 - 12),
            "south": (cx + 8, cy + road_h // 2 + 12, cx + road_w // 2 - 8, h - 54),
            "east": (cx + road_w // 2 + 12, cy - road_h // 2 + 8, w - 12, cy - 8),
            "west": (12, cy + 8, cx - road_w // 2 - 12, cy + road_h // 2 - 8),
        }

        overlay = frame.copy()
        for lane in self.lanes:
            box = lane_boxes.get(lane)
            if box is None:
                continue
            level = density_levels.get(lane, {}).get("level", "CLEAR")
            color = DENSITY_COLORS.get(level, (180, 180, 180))
            cv2.rectangle(overlay, (box[0], box[1]), (box[2], box[3]), color, -1)
        cv2.addWeighted(overlay, 0.16, frame, 0.84, 0, frame)

        # Draw per-lane borders, synthetic vehicle boxes, and labels.
        for lane in self.lanes:
            box = lane_boxes.get(lane)
            if box is None:
                continue
            x1, y1, x2, y2 = box
            count = int(lane_counts.get(lane, 0))
            level = density_levels.get(lane, {}).get("level", "CLEAR")
            color = DENSITY_COLORS.get(level, (180, 180, 180))
            cv2.rectangle(frame, (x1, y1), (x2, y2), color, 2)

            # Draw up to 8 stylized vehicle markers inside the approach box.
            drawn = min(count, 8)
            cols = 2
            for idx in range(drawn):
                r_idx = idx // cols
                c_idx = idx % cols
                vx = x1 + 14 + c_idx * max(26, (x2 - x1 - 28) // cols)
                vy = y1 + 28 + r_idx * max(20, min(32, (y2 - y1 - 36) // 4))
                if vx + 22 < x2 and vy + 14 < y2:
                    cv2.rectangle(frame, (vx, vy), (vx + 22, vy + 14), (0, 220, 120), -1)
                    cv2.rectangle(frame, (vx, vy), (vx + 22, vy + 14), (20, 40, 20), 1)

            label = f"{lane.upper()} {count} {level}"
            cv2.putText(frame, label, (x1 + 5, y1 + 17), cv2.FONT_HERSHEY_SIMPLEX, 0.42, (0, 0, 0), 3, cv2.LINE_AA)
            cv2.putText(frame, label, (x1 + 5, y1 + 17), cv2.FONT_HERSHEY_SIMPLEX, 0.42, (240, 245, 250), 1, cv2.LINE_AA)

        # Top-left signal status panel.
        panel_h = 26 + 24 * len(self.lanes)
        cv2.rectangle(frame, (10, 10), (235, 10 + panel_h), (18, 22, 28), -1)
        cv2.rectangle(frame, (10, 10), (235, 10 + panel_h), (70, 80, 95), 1)
        y = 32
        for lane in self.lanes:
            info = signal_map.get(lane, {"state": "RED", "remaining": 0.0})
            st = info.get("state", "RED")
            rem = int(math.ceil(float(info.get("remaining", 0.0))))
            sig_color = {"GREEN": (60, 220, 90), "YELLOW": (0, 215, 255), "RED": (70, 70, 240)}.get(st, (200, 200, 200))
            cv2.circle(frame, (26, y - 5), 6, sig_color, -1)
            text = f"{lane.upper():5s} {st:6s} {rem:02d}s"
            cv2.putText(frame, text, (40, y), cv2.FONT_HERSHEY_SIMPLEX, 0.5, sig_color, 1, cv2.LINE_AA)
            y += 24

        # Top-right telemetry HUD card (avoids overlap with dashboard bottom video-meta bar).
        stats = snap.get("stats", self.stats())
        hud_x1 = max(250, w - 330)
        cv2.rectangle(frame, (hud_x1, 10), (w - 10, 82), (18, 22, 28), -1)
        cv2.rectangle(frame, (hud_x1, 10), (w - 10, 82), (70, 80, 95), 1)
        cv2.putText(
            frame,
            f"SYNTHETIC DEMO  |  Step {snap.get('frame_number', 0)}",
            (hud_x1 + 10, 30),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.46,
            (160, 215, 255),
            1,
            cv2.LINE_AA,
        )
        cv2.putText(
            frame,
            f"Vehicles: {stats.get('current_vehicles', 0)}  Unique: {stats.get('unique_vehicles', 0)}",
            (hud_x1 + 10, 52),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.46,
            (230, 235, 245),
            1,
            cv2.LINE_AA,
        )
        cv2.putText(
            frame,
            f"Violations: {stats.get('total_violations', 0)}  Signals: {stats.get('signal_changes', 0)}",
            (hud_x1 + 10, 72),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.46,
            (230, 235, 245),
            1,
            cv2.LINE_AA,
        )

        # Emergency banner if active.
        if signals.get("emergency"):
            em_lane = signals.get("emergency_lane") or signals.get("green_lane") or ""
            banner = f"EMERGENCY PRIORITY: {em_lane.upper()}"
            cv2.rectangle(frame, (hud_x1, 88), (w - 10, 122), (30, 30, 210), -1)
            cv2.putText(frame, banner, (hud_x1 + 10, 111), cv2.FONT_HERSHEY_SIMPLEX, 0.52, (255, 255, 255), 2, cv2.LINE_AA)

        return frame

    def render_frame_jpeg(self, state: dict[str, Any] | None = None, *, quality: int = 80) -> bytes | None:
        """Render the current or provided state to JPEG bytes, or ``None`` if unavailable."""
        cv2, _ = _import_cv_stack()
        if cv2 is None:
            return None
        frame = self.render_frame(state)
        if frame is None:
            return None
        ok, buf = cv2.imencode(".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), int(quality)])
        return buf.tobytes() if ok else None

    # ------------------------------------------------------------------
    # Dashboard / SmartTrafficManagementSystem compatibility surface
    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return copy.deepcopy(self.latest_results)

    def stats(self) -> dict[str, Any]:
        with self._lock:
            return copy.deepcopy(self.system_stats)

    def set_latest_jpeg(self, jpeg: bytes | None) -> None:
        with self._frame_cond:
            self.latest_frame_jpeg = jpeg
            self._frame_seq += 1
            self._frame_cond.notify_all()

    def wait_for_frame(self, last_seq: int, timeout: float = 1.0) -> tuple[int, bytes | None]:
        with self._frame_cond:
            self._frame_cond.wait_for(lambda: self._frame_seq != last_seq, timeout=timeout)
            return self._frame_seq, self.latest_frame_jpeg
