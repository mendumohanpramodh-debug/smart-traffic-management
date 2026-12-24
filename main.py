"""Smart Traffic Management System - orchestrator.

Coordinates detection, tracking, density analysis, violation detection,
emergency handling, adaptive signals and persistence.  The same class powers
the CLI viewer and the Flask dashboard, so behaviour cannot drift between the
two.
"""

from __future__ import annotations

import copy
import json
import logging
import os
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import cv2

from core.config import load_config, project_path, redact_source
from core.db import Database
from core.logging_setup import setup_logging
from core.persistence import (
    DEFAULT_QUEUE_SIZE,
    AsyncPersistenceWriter,
    LaneMetricsEvent,
    SignalEvent,
    SnapshotWriteEvent,
    ViolationRecordEvent,
)
from detection.emergency import EmergencyAccidentDetector
from detection.tracker import SimpleTracker
from detection.traffic_density import TrafficDensityDetector
from detection.violations import ViolationDetector
from signal_control.smart_signal import SmartSignalController

logger = logging.getLogger("traffic.main")


@dataclass(frozen=True, slots=True)
class PublishedSnapshot:
    """Immutable live read state published atomically at the end of each frame."""

    results: dict[str, Any]
    stats: dict[str, Any]
    frame_jpeg: bytes | None


class SmartTrafficManagementSystem:
    """Main orchestrator for the complete smart traffic management system."""

    def __init__(
        self,
        config_file: str | os.PathLike | None = None,
        config: dict | None = None,
        *,
        setup_logs: bool = True,
        persist: bool = True,
        async_persist: bool = True,
        persistence_queue_size: int | None = None,
        density_detector: TrafficDensityDetector | None = None,
        emergency_detector: EmergencyAccidentDetector | None = None,
        db: Database | None = None,
    ):
        self.config = config if config is not None else load_config(config_file)
        if setup_logs:
            setup_logging(self.config.get("logging", {}).get("level", "INFO"), self.config.get("logging", {}).get("dir", "logs"))

        self.persist = persist
        self.async_persist = bool(async_persist)
        if db is not None:
            self.db = db
        else:
            db_path = project_path(self.config.get("database", {}).get("path", "data/traffic.db"))
            self.db = Database(db_path)

        queue_size = (
            persistence_queue_size
            if persistence_queue_size is not None
            else int(self.config.get("persistence", {}).get("queue_size", DEFAULT_QUEUE_SIZE))
        )
        self._writer: AsyncPersistenceWriter | None = (
            AsyncPersistenceWriter(self.db, max_queue_size=queue_size)
            if (self.persist and self.async_persist)
            else None
        )

        # _process_lock serializes concurrent process_frame() calls without ever
        # blocking snapshot()/stats()/stream readers. _publish_lock is held only
        # for microsecond reference swaps of _published and counter increments.
        self._process_lock = threading.RLock()
        self._publish_lock = threading.Lock()
        self._signal_changes = 0

        self.signal_controller = SmartSignalController(self.config, on_change=self._on_signal_change)
        self.density_detector = density_detector if density_detector is not None else TrafficDensityDetector(self.config)
        self.violation_detector = ViolationDetector(self.config, snapshot_dir=project_path("data/violations"))
        self.emergency_detector = (
            emergency_detector if emergency_detector is not None else EmergencyAccidentDetector(self.config)
        )
        self.tracker = SimpleTracker()

        self.running = False
        self.frame_count = 0
        self.frames_processed = 0
        self._frame_cond = threading.Condition()
        self._frame_seq: int = 0
        self._last_metrics = 0.0
        self._unique_tracks: set[int] = set()
        self._stats = {
            "start_time": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "frames_processed": 0,
            "total_vehicles_detected": 0,
            "unique_vehicles": 0,
            "total_violations": 0,
            "emergency_events": 0,
            "signal_changes": 0,
            "current_vehicles": 0,
            "fps": 0.0,
        }
        self._published = PublishedSnapshot(
            results={},
            stats=dict(self._stats),
            frame_jpeg=None,
        )
        self._fps_window: list[float] = []
        if density_detector is None:
            logger.info("system initialised (detector=%s, available=%s)", self.density_detector.model_name or "none", self.density_detector.available)

    # ------------------------------------------------------------------
    @property
    def latest_results(self) -> dict[str, Any]:
        return self._published.results

    @property
    def system_stats(self) -> dict[str, Any]:
        return self._published.stats

    @property
    def latest_frame_jpeg(self) -> bytes | None:
        return self._published.frame_jpeg

    @latest_frame_jpeg.setter
    def latest_frame_jpeg(self, jpeg: bytes | None) -> None:
        self.set_latest_jpeg(jpeg)

    @property
    def persistence_writer(self) -> AsyncPersistenceWriter | None:
        return self._writer

    # ------------------------------------------------------------------
    def _on_signal_change(self, lane: str, previous: str, new: str, reason: str, duration: float | None) -> None:
        with self._publish_lock:
            self._signal_changes += 1
        if not self.persist:
            return
        if self._writer is not None:
            self._writer.enqueue(
                SignalEvent(
                    lane_id=lane,
                    new_state=new,
                    previous_state=previous,
                    reason=reason,
                    duration=duration,
                )
            )
            return
        try:
            self.db.log_signal_event(lane, new, previous_state=previous, reason=reason, duration=duration)
        except Exception as exc:  # pragma: no cover
            logger.warning("failed to persist signal event: %s", exc)

    def _lane_for_point(self, frame, point):
        height, width = frame.shape[:2]
        return self.density_detector.lane_for_point(point, width, height)

    # ------------------------------------------------------------------
    def process_frame(self, frame, now: float | None = None, *, persist: bool = True) -> dict:
        """Run the full pipeline on one frame and return structured results."""
        if frame is None:
            return {}
        should_persist = bool(self.persist and persist)
        with self._process_lock:
            self.frame_count += 1
            self.frames_processed += 1
            started = time.perf_counter()

            detections = self.density_detector.detect(frame)
            tracks = self.tracker.update(detections)
            for track in tracks:
                self._unique_tracks.add(track.track_id)
            unique_vehicles = len(self._unique_tracks)

            density = self.density_detector.process_frame(frame, detections)
            emergency = self.emergency_detector.analyze_emergency_situation(frame)

            signal_status = self.signal_controller.get_signal_status()
            signal_states = {lane: info["state"] for lane, info in signal_status["signals"].items()}
            violations = self.violation_detector.analyze(
                frame,
                tracks,
                signal_states,
                lane_for_point=lambda point: self._lane_for_point(frame, point),
                now=now,
                defer_snapshots=True,
                capture_snapshots=should_persist,
            )
            pending_snapshots = violations.pop("pending_snapshots", [])

            if emergency.get("emergency_vehicles"):
                first = emergency["emergency_vehicles"][0]
                lane = self._lane_for_point(frame, first["center"]) or self.signal_controller.green_lane or self.signal_controller.lanes[0]
                self.signal_controller.handle_emergency_vehicle(lane, first["type"])
                self._stats["emergency_events"] += 1
            else:
                self.signal_controller.update(density, now=now)

            signals = self.signal_controller.get_signal_status()
            with self._publish_lock:
                signal_changes = self._signal_changes
            self._stats["frames_processed"] = self.frames_processed
            self._stats["total_vehicles_detected"] += density.get("total_vehicles", 0)
            self._stats["unique_vehicles"] = unique_vehicles
            self._stats["current_vehicles"] = density.get("total_vehicles", 0)
            self._stats["total_violations"] += violations.get("total_violations", 0)
            self._stats["signal_changes"] = signal_changes
            elapsed = time.perf_counter() - started
            self._fps_window.append(elapsed)
            if len(self._fps_window) > 30:
                self._fps_window.pop(0)
            avg = sum(self._fps_window) / len(self._fps_window)
            self._stats["fps"] = round(1.0 / avg, 1) if avg > 0 else 0.0

            stats_snapshot = dict(self._stats)
            results = {
                "timestamp": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "frame_number": self.frame_count,
                "detections": detections,
                "tracks": [
                    {"id": t.track_id, "bbox": t.bbox, "name": t.name, "confidence": round(t.confidence, 3)}
                    for t in tracks
                ],
                "density": density,
                "violations": violations,
                "emergencies": emergency,
                "signals": signals,
                "stats": stats_snapshot,
                "detector": self.density_detector.model_info(),
            }

            with self._publish_lock:
                self._published = PublishedSnapshot(
                    results=results,
                    stats=stats_snapshot,
                    frame_jpeg=self._published.frame_jpeg,
                )

            if should_persist:
                self._persist(results, pending_snapshots=pending_snapshots, now=now)
            return results

    def _persist(
        self,
        results: dict,
        *,
        pending_snapshots: list[tuple[str, Any]] | None = None,
        now: float | None = None,
    ) -> None:
        if not self.persist:
            return
        density = results.get("density", {})
        violations = results.get("violations", {})
        current = time.monotonic() if now is None else now
        emit_metrics = current - self._last_metrics >= 5.0
        if emit_metrics:
            self._last_metrics = current
            levels = {lane: info.get("level", "") for lane, info in density.get("density_levels", {}).items()}
            lane_counts = dict(density.get("lane_counts", {}))
        else:
            levels = {}
            lane_counts = {}

        if self._writer is not None:
            for path, frame_copy in pending_snapshots or ():
                self._writer.enqueue(SnapshotWriteEvent(path=path, frame=frame_copy))
            for item in violations.get("red_light_violations", []):
                self._writer.enqueue(
                    ViolationRecordEvent(
                        violation_type="RED_LIGHT",
                        lane_id=item.get("lane_id"),
                        vehicle_class=item.get("vehicle_class"),
                        confidence=item.get("confidence"),
                        bbox=list(item["bbox"]) if item.get("bbox") is not None else None,
                        details={"track_id": item.get("track_id")},
                        snapshot=item.get("snapshot"),
                    )
                )
            for item in violations.get("footpath_violations", []):
                self._writer.enqueue(
                    ViolationRecordEvent(
                        violation_type="FOOTPATH",
                        lane_id=item.get("lane_id"),
                        vehicle_class=item.get("vehicle_class"),
                        confidence=item.get("confidence"),
                        bbox=list(item["bbox"]) if item.get("bbox") is not None else None,
                        details={"track_id": item.get("track_id")},
                        snapshot=item.get("snapshot"),
                    )
                )
            if emit_metrics:
                self._writer.enqueue(LaneMetricsEvent(lane_counts=lane_counts, levels=levels))
            return

        try:
            for path, frame_copy in pending_snapshots or ():
                ViolationDetector.write_snapshot(path, frame_copy)
            for item in violations.get("red_light_violations", []):
                self.db.log_violation(
                    "RED_LIGHT",
                    lane_id=item.get("lane_id"),
                    vehicle_class=item.get("vehicle_class"),
                    confidence=item.get("confidence"),
                    bbox=item.get("bbox"),
                    details={"track_id": item.get("track_id")},
                    snapshot=item.get("snapshot"),
                )
            for item in violations.get("footpath_violations", []):
                self.db.log_violation(
                    "FOOTPATH",
                    lane_id=item.get("lane_id"),
                    vehicle_class=item.get("vehicle_class"),
                    confidence=item.get("confidence"),
                    bbox=item.get("bbox"),
                    details={"track_id": item.get("track_id")},
                    snapshot=item.get("snapshot"),
                )
            if emit_metrics:
                self.db.log_lane_metrics(lane_counts, levels)
        except Exception as exc:  # pragma: no cover - never break the pipeline
            logger.warning("persistence failed: %s", exc)

    # ------------------------------------------------------------------
    def draw_complete_analysis(self, frame, results: dict):
        if not results:
            return frame
        frame = self.density_detector.draw_detections(frame, results.get("density", {}), results.get("detections"))
        frame = self.violation_detector.draw_violations(frame, results.get("violations", {}))
        frame = self.emergency_detector.draw_emergency_analysis(frame, results.get("emergencies", {}))
        frame = self.signal_controller.draw_signal_status(frame)

        stats = results.get("stats", {})
        lines = [
            f"Frame {results.get('frame_number', 0)} | {stats.get('fps', 0)} fps | detector: {results.get('detector', {}).get('name') or 'unavailable'}",
            f"Vehicles now: {stats.get('current_vehicles', 0)} | unique: {stats.get('unique_vehicles', 0)}",
            f"Violations: {stats.get('total_violations', 0)} | signals: {stats.get('signal_changes', 0)}",
        ]
        y = frame.shape[0] - 18 * len(lines) - 8
        for line in lines:
            cv2.putText(frame, line, (10, y), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (0, 0, 0), 3, cv2.LINE_AA)
            cv2.putText(frame, line, (10, y), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (255, 255, 255), 1, cv2.LINE_AA)
            y += 18
        return frame

    def process_and_render(self, frame, now: float | None = None, *, persist: bool = True):
        results = self.process_frame(frame, now=now, persist=persist)
        return results, self.draw_complete_analysis(frame, results)

    # ------------------------------------------------------------------
    def process_video_file(
        self,
        video_path: str,
        output_path: str | None = None,
        *,
        max_frames: int | None = None,
        detection_interval: int | None = None,
    ) -> dict:
        """Process a video offline with a fresh pipeline (does not disturb live state)."""
        cap = cv2.VideoCapture(video_path)
        if not cap.isOpened():
            return {"error": f"could not open video: {video_path}"}

        # Offline analysis reuses loaded read-only detector weights while keeping
        # per-job tracker, violation, and signal state isolated from live metrics.
        worker = SmartTrafficManagementSystem(
            config=copy.deepcopy(self.config),
            setup_logs=False,
            persist=False,
            density_detector=self.density_detector,
            emergency_detector=self.emergency_detector,
            db=self.db,
        )
        raw_fps = cap.get(cv2.CAP_PROP_FPS)
        fps = float(raw_fps) if raw_fps and raw_fps > 0 else float(self.config.get("fps", 25))
        width = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH)) or self.config["resolution"][0]
        height = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT)) or self.config["resolution"][1]
        writer = None
        if output_path:
            Path(output_path).parent.mkdir(parents=True, exist_ok=True)
            writer = cv2.VideoWriter(str(output_path), cv2.VideoWriter_fourcc(*"mp4v"), fps, (width, height))

        if max_frames is None:
            configured_max = self.config.get("uploads", {}).get("max_frames")
            effective_max_frames = int(configured_max) if configured_max and int(configured_max) > 0 else None
        else:
            effective_max_frames = int(max_frames) if int(max_frames) > 0 else None

        frame_total = 0
        processed = 0
        detections = 0
        violations = 0
        peak = {lane: 0 for lane in worker.signal_controller.lanes}
        interval = max(1, int(detection_interval or self.config.get("uploads", {}).get("detection_interval", 1)))
        last_results = None
        try:
            while True:
                ok, frame = cap.read()
                if not ok:
                    break
                frame_total += 1
                if frame_total % interval == 0:
                    last_results, annotated = worker.process_and_render(frame)
                    processed += 1
                    detections += last_results.get("density", {}).get("total_vehicles", 0)
                    violations += last_results.get("violations", {}).get("total_violations", 0)
                    for lane, count in last_results.get("density", {}).get("lane_counts", {}).items():
                        peak[lane] = max(peak.get(lane, 0), count)
                    frame = annotated
                if writer:
                    writer.write(frame)
                if effective_max_frames and frame_total >= effective_max_frames:
                    break
        finally:
            cap.release()
            if writer:
                writer.release()

        summary = {
            "frames_total": frame_total,
            "frames_processed": processed,
            "detections_total": detections,
            "violations_total": violations,
            "peak_lane_counts": peak,
            "output_path": output_path,
            "detector": worker.density_detector.model_info(),
            "last_results": last_results or {},
        }
        logger.info(
            "process_video_file: %s frames, %s processed, %s vehicle detections, %s violations, output=%s",
            frame_total,
            processed,
            detections,
            violations,
            output_path,
        )
        return summary

    # ------------------------------------------------------------------
    def snapshot(self, *, copy_data: bool = False) -> dict:
        results = self._published.results
        if copy_data:
            return copy.deepcopy(results)
        return dict(results)

    def stats(self) -> dict:
        return dict(self._published.stats)

    def set_latest_jpeg(self, jpeg: bytes | None) -> None:
        with self._frame_cond:
            with self._publish_lock:
                current = self._published
                self._published = PublishedSnapshot(
                    results=current.results,
                    stats=current.stats,
                    frame_jpeg=jpeg,
                )
            self._frame_seq += 1
            self._frame_cond.notify_all()

    def wait_for_frame(self, last_seq: int, timeout: float = 1.0) -> tuple[int, bytes | None]:
        with self._frame_cond:
            self._frame_cond.wait_for(lambda: self._frame_seq != last_seq, timeout=timeout)
            return self._frame_seq, self.latest_frame_jpeg

    def flush(self, timeout: float = 5.0) -> bool:
        """Wait for all queued async persistence writes to finish."""
        if self._writer is None:
            return True
        return self._writer.flush(timeout=timeout)

    def close(self, timeout: float = 5.0) -> bool:
        """Drain queued persistence writes and stop the background writer thread."""
        if self._writer is None:
            return True
        return self._writer.close(timeout=timeout)

    # ------------------------------------------------------------------
    def run_system(self, video_source: str | None = None) -> None:
        """Interactive/headless CLI loop over a camera or video file."""
        raw_source = video_source or self.config.get("camera_source", 0)
        source_label = redact_source(raw_source)
        source = raw_source
        if isinstance(source, str) and source not in ("0", "") and "://" not in source:
            source = str(project_path(source))
        cap = cv2.VideoCapture(source)
        if not cap.isOpened():
            logger.error("failed to open video source: %s", source_label)
            return

        width, height = self.config.get("resolution", [1280, 720])
        cap.set(cv2.CAP_PROP_FRAME_WIDTH, width)
        cap.set(cv2.CAP_PROP_FRAME_HEIGHT, height)
        show = bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))
        if not show:
            logger.warning("no display detected; running headless (use the dashboard for live view)")
        self.running = True
        interval = int(self.config.get("detection_interval", 1))
        loop = bool(self.config.get("loop_video", True))
        read_index = 0
        try:
            while self.running:
                ok, frame = cap.read()
                if not ok:
                    if loop and isinstance(source, str):
                        cap.set(cv2.CAP_PROP_POS_FRAMES, 0)
                        continue
                    break
                read_index += 1
                if read_index % interval == 0:
                    _, annotated = self.process_and_render(frame)
                else:
                    annotated = frame
                if show:
                    cv2.imshow("Smart Traffic Management System", annotated)
                    key = cv2.waitKey(1) & 0xFF
                    if key == ord("q"):
                        break
                    if key == ord("s"):
                        path = project_path(f"screenshots/system_{datetime.now().strftime('%Y%m%d_%H%M%S')}.jpg")
                        path.parent.mkdir(parents=True, exist_ok=True)
                        cv2.imwrite(str(path), annotated)
                        logger.info("screenshot saved: %s", path)
                    if key == ord("e"):
                        lane = self.signal_controller.green_lane or self.signal_controller.lanes[0]
                        self.signal_controller.handle_emergency_vehicle(lane, "AMBULANCE")
                else:
                    time.sleep(max(0.0, 1.0 / self.config.get("fps", 25) - 0.005))
        except KeyboardInterrupt:
            logger.info("stopped by user")
        finally:
            self.running = False
            cap.release()
            if show:
                cv2.destroyAllWindows()
            self.close()
            self.save_final_statistics()

    def save_final_statistics(self) -> None:
        stats = self.stats()
        stats["end_time"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        out = project_path("output") / f"system_stats_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(stats, indent=2, default=str), encoding="utf-8")
        logger.info("final statistics saved: %s", out)


# Compatibility alias used by the dashboard and older tests.
SmartTrafficApp = SmartTrafficManagementSystem


def main() -> None:
    print("SMART TRAFFIC MANAGEMENT SYSTEM")
    print("=" * 50)
    print("Adaptive traffic control, violation detection and live analytics")
    system = SmartTrafficManagementSystem()
    system.run_system()


if __name__ == "__main__":
    main()
