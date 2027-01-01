"""Smart Traffic Management System - orchestrator.

Coordinates detection, tracking, density analysis, violation detection,
emergency handling, adaptive signals and persistence.  The same class powers
the CLI viewer and the Flask dashboard, so behaviour cannot drift between the
two.
"""

from __future__ import annotations

import copy
import inspect
import json
import logging
import math
import os
import shutil
import subprocess
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

import cv2

from core.config import load_config, project_path, redact_source
from core.db import Database
from core.logging_setup import setup_logging
from detection.emergency import EmergencyAccidentDetector
from detection.tracker import SimpleTracker
from detection.traffic_density import TrafficDensityDetector
from detection.violations import ViolationDetector
from signal_control.smart_signal import SmartSignalController

logger = logging.getLogger("traffic.main")


class SmartTrafficManagementSystem:
    """Main orchestrator for the complete smart traffic management system."""

    def __init__(
        self,
        config_file: str | os.PathLike | None = None,
        config: dict | None = None,
        *,
        setup_logs: bool = True,
        persist: bool = True,
        density_detector: TrafficDensityDetector | None = None,
        emergency_detector: EmergencyAccidentDetector | None = None,
        db: Database | None = None,
        alert_dispatcher=None,
    ):
        self.config = config if config is not None else load_config(config_file)
        if setup_logs:
            setup_logging(self.config.get("logging", {}).get("level", "INFO"), self.config.get("logging", {}).get("dir", "logs"))

        self.persist = persist
        self.alert_dispatcher = alert_dispatcher
        if db is not None:
            self.db = db
        else:
            db_path = project_path(self.config.get("database", {}).get("path", "data/traffic.db"))
            self.db = Database(db_path)

        self._lock = threading.RLock()
        self._pipeline_lock = threading.Lock()
        self._defer_signal_persistence = False
        self._deferred_signal_events: list[tuple[str, str, str, str, float | None]] = []

        self.signal_controller = SmartSignalController(
            self.config,
            on_change=self._on_signal_change,
            lock=self._lock,
        )
        self.density_detector = density_detector if density_detector is not None else TrafficDensityDetector(self.config)
        self.violation_detector = ViolationDetector(self.config, snapshot_dir=project_path("data/violations"))
        self.emergency_detector = (
            emergency_detector if emergency_detector is not None else EmergencyAccidentDetector(self.config)
        )
        self.tracker = SimpleTracker()

        self.running = False
        self.frame_count = 0
        self.frames_processed = 0
        self.latest_results: dict = {}
        self.latest_frame_jpeg: bytes | None = None
        self._frame_cond = threading.Condition()
        self._frame_seq: int = 0
        self._last_metrics = 0.0
        self._signal_changes = 0
        self._highest_track_id = 0
        self._unique_vehicle_count = 0
        self.system_stats = {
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
        self._fps_window: list[float] = []
        if density_detector is None:
            logger.info("system initialised (detector=%s, available=%s)", self.density_detector.model_name or "none", self.density_detector.available)

    # ------------------------------------------------------------------
    def _persist_signal_events(self, events: list[tuple[str, str, str, str, float | None]]) -> None:
        if not self.persist:
            return
        for lane, previous, new, reason, duration in events:
            try:
                self.db.log_signal_event(lane, new, previous_state=previous, reason=reason, duration=duration)
            except Exception as exc:  # pragma: no cover
                logger.warning("failed to persist signal event: %s", exc)

    def _on_signal_change(self, lane: str, previous: str, new: str, reason: str, duration: float | None) -> None:
        with self._lock:
            self._signal_changes += 1
            self.system_stats["signal_changes"] = self._signal_changes
            if self._defer_signal_persistence:
                self._deferred_signal_events.append((lane, previous, new, reason, duration))
                return
        self._persist_signal_events([(lane, previous, new, reason, duration)])

    def _lane_for_point(self, frame, point):
        height, width = frame.shape[:2]
        return self.density_detector.lane_for_point(point, width, height)

    # ------------------------------------------------------------------
    def process_frame(self, frame, now: float | None = None, *, persist: bool = True) -> dict:
        """Run the full pipeline on one frame and return structured results."""
        if frame is None:
            return {}
        with self._pipeline_lock:
            started = time.perf_counter()

            detections = self.density_detector.detect(frame)
            tracks = self.tracker.update(detections)
            prev_highest = self._highest_track_id
            highest = prev_highest
            for track in tracks:
                if track.track_id > prev_highest:
                    self._unique_vehicle_count += 1
                    if track.track_id > highest:
                        highest = track.track_id
            self._highest_track_id = highest
            unique_vehicles = self._unique_vehicle_count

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
            )

            emergency_vehicles = emergency.get("emergency_vehicles")
            emergency_lane = None
            emergency_type = None
            if emergency_vehicles:
                first = emergency_vehicles[0]
                emergency_lane = self._lane_for_point(frame, first["center"])
                emergency_type = first["type"]

            tracks_payload = [
                {"id": t.track_id, "bbox": t.bbox, "name": t.name, "confidence": round(t.confidence, 3)}
                for t in tracks
            ]
            detector_info = self.density_detector.model_info()

            pending_signal_events: list[tuple[str, str, str, str, float | None]] = []
            emitted_emergency: dict | None = None
            with self._lock:
                self._defer_signal_persistence = True
                try:
                    if emergency_vehicles:
                        lane = emergency_lane or self.signal_controller.green_lane or self.signal_controller.lanes[0]
                        self.signal_controller.handle_emergency_vehicle(lane, emergency_type)
                        self.system_stats["emergency_events"] += 1
                        emitted_emergency = {
                            "lane_id": lane,
                            "vehicle_type": emergency_type,
                            "count": len(emergency_vehicles),
                            "frame_number": self.frame_count + 1,
                        }
                    else:
                        self.signal_controller.update(density, now=now)
                finally:
                    self._defer_signal_persistence = False
                    if self._deferred_signal_events:
                        pending_signal_events = self._deferred_signal_events
                        self._deferred_signal_events = []

                signals = self.signal_controller.get_signal_status()
                self.frame_count += 1
                self.frames_processed += 1
                self.system_stats["frames_processed"] = self.frames_processed
                self.system_stats["total_vehicles_detected"] += density.get("total_vehicles", 0)
                self.system_stats["unique_vehicles"] = unique_vehicles
                self.system_stats["current_vehicles"] = density.get("total_vehicles", 0)
                self.system_stats["total_violations"] += violations.get("total_violations", 0)
                self.system_stats["signal_changes"] = self._signal_changes
                if self.density_detector.available:
                    elapsed = time.perf_counter() - started
                    self._fps_window.append(elapsed)
                    if len(self._fps_window) > 30:
                        self._fps_window.pop(0)
                    avg = sum(self._fps_window) / len(self._fps_window)
                    self.system_stats["fps"] = round(1.0 / avg, 1) if avg > 0 else 0.0
                else:
                    self._fps_window.clear()
                    self.system_stats["fps"] = 0.0

                results = {
                    "timestamp": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    "frame_number": self.frame_count,
                    "detections": detections,
                    "tracks": tracks_payload,
                    "density": density,
                    "violations": violations,
                    "emergencies": emergency,
                    "signals": signals,
                    "stats": copy.deepcopy(self.system_stats),
                    "detector": detector_info,
                }
                self.latest_results = results

            if pending_signal_events:
                self._persist_signal_events(pending_signal_events)
            if emitted_emergency and persist and self.persist and self.alert_dispatcher is not None:
                self.alert_dispatcher.emit("emergency_preemption", emitted_emergency)
            if persist:
                self._persist(results, now=now)
            return results

    def _persist(self, results: dict, now: float | None = None) -> None:
        if not self.persist:
            return
        try:
            density = results.get("density", {})
            violations = results.get("violations", {})
            for item in violations.get("red_light_violations", []):
                violation_id = self.db.log_violation(
                    "RED_LIGHT",
                    lane_id=item.get("lane_id"),
                    vehicle_class=item.get("vehicle_class"),
                    confidence=item.get("confidence"),
                    bbox=item.get("bbox"),
                    details={"track_id": item.get("track_id")},
                    snapshot=item.get("snapshot"),
                )
                if self.alert_dispatcher is not None:
                    self.alert_dispatcher.emit(
                        "red_light_violation",
                        {
                            "violation_id": violation_id,
                            "lane_id": item.get("lane_id"),
                            "vehicle_class": item.get("vehicle_class"),
                            "confidence": item.get("confidence"),
                            "track_id": item.get("track_id"),
                            "snapshot": item.get("snapshot"),
                        },
                    )
            for item in violations.get("footpath_violations", []):
                violation_id = self.db.log_violation(
                    "FOOTPATH",
                    lane_id=item.get("lane_id"),
                    vehicle_class=item.get("vehicle_class"),
                    confidence=item.get("confidence"),
                    bbox=item.get("bbox"),
                    details={"track_id": item.get("track_id")},
                    snapshot=item.get("snapshot"),
                )
                if self.alert_dispatcher is not None:
                    self.alert_dispatcher.emit(
                        "footpath_violation",
                        {
                            "violation_id": violation_id,
                            "lane_id": item.get("lane_id"),
                            "vehicle_class": item.get("vehicle_class"),
                            "confidence": item.get("confidence"),
                            "track_id": item.get("track_id"),
                            "snapshot": item.get("snapshot"),
                        },
                    )
            current = time.monotonic() if now is None else now
            if current - self._last_metrics >= 5.0:
                self._last_metrics = current
                levels = {lane: info.get("level", "") for lane, info in density.get("density_levels", {}).items()}
                self.db.log_lane_metrics(density.get("lane_counts", {}), levels)
        except Exception as exc:  # pragma: no cover - never break the pipeline
            logger.warning("persistence failed: %s", exc)

    # ------------------------------------------------------------------
    def draw_complete_analysis(self, frame, results: dict, include_hud: bool = True):
        if not results:
            return frame
        frame = self.density_detector.draw_detections(frame, results.get("density", {}), results.get("detections"))
        frame = self.violation_detector.draw_violations(frame, results.get("violations", {}))
        frame = self.emergency_detector.draw_emergency_analysis(frame, results.get("emergencies", {}))
        frame = self.signal_controller.draw_signal_status(frame)

        if not include_hud:
            return frame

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
    @staticmethod
    def _open_output_writer(output_path: Path, fps: float, size: tuple[int, int]) -> tuple[cv2.VideoWriter, str]:
        """Prefer H.264 (avc1) via OpenCV; fall back to mp4v if avc1 is unavailable."""
        output_path.parent.mkdir(parents=True, exist_ok=True)
        for codec in ("avc1", "mp4v"):
            writer = cv2.VideoWriter(str(output_path), cv2.VideoWriter_fourcc(*codec), fps, size)
            if writer.isOpened():
                return writer, codec
            writer.release()
        return cv2.VideoWriter(str(output_path), cv2.VideoWriter_fourcc(*"mp4v"), fps, size), "mp4v"

    @staticmethod
    def _transcode_to_h264(mp4_path: Path) -> tuple[str, bool, str | None]:
        """Transcode an mp4v file to browser-playable H.264 when ffmpeg is available."""
        ffmpeg_bin = shutil.which("ffmpeg")
        if not ffmpeg_bin:
            return (
                "mp4v",
                False,
                "H.264 encoder unavailable; saved as mp4v which may not play inline in all browsers.",
            )
        tmp_out = mp4_path.with_name(f".{mp4_path.stem}_h264.mp4")
        cmd = [
            ffmpeg_bin,
            "-y",
            "-i",
            str(mp4_path),
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-movflags",
            "+faststart",
            str(tmp_out),
        ]
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
            if proc.returncode == 0 and tmp_out.exists() and tmp_out.stat().st_size > 0:
                tmp_out.replace(mp4_path)
                return "h264", True, None
            logger.warning("ffmpeg H.264 transcode failed (rc=%s): %s", proc.returncode, (proc.stderr or "")[-400:])
        except Exception as exc:
            logger.warning("ffmpeg H.264 transcode error: %s", exc)
        finally:
            tmp_out.unlink(missing_ok=True)
        return (
            "mp4v",
            False,
            "H.264 transcode failed; saved as mp4v which may not play inline in all browsers.",
        )

    @staticmethod
    def _progress_callback_arity(callback: Callable[..., None] | None) -> int:
        if callback is None:
            return 0
        try:
            sig = inspect.signature(callback)
        except (TypeError, ValueError):
            return 3
        if any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in sig.parameters.values()):
            return 3
        positional = [
            p
            for p in sig.parameters.values()
            if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        ]
        return len(positional)

    def process_video_file(
        self,
        video_path: str,
        output_path: str | None = None,
        *,
        max_frames: int | None = None,
        detection_interval: int | None = None,
        progress_callback: Callable[..., None] | None = None,
        cancel_event: threading.Event | None = None,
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
            alert_dispatcher=None,
        )
        raw_fps = cap.get(cv2.CAP_PROP_FPS)
        fps = float(raw_fps) if raw_fps and raw_fps > 0 else float(self.config.get("fps", 25))
        width = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH)) or self.config["resolution"][0]
        height = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT)) or self.config["resolution"][1]
        if max_frames is None:
            configured_max = self.config.get("uploads", {}).get("max_frames")
            effective_max_frames = int(configured_max) if configured_max and int(configured_max) > 0 else None
        else:
            effective_max_frames = int(max_frames) if int(max_frames) > 0 else None

        raw_count = cap.get(cv2.CAP_PROP_FRAME_COUNT)
        expected_total: int | None = None
        if raw_count is not None and math.isfinite(raw_count) and int(raw_count) > 0:
            expected_total = int(raw_count)
            if effective_max_frames:
                expected_total = min(expected_total, effective_max_frames)
        elif max_frames and int(max_frames) > 0:
            expected_total = int(max_frames)

        out_path_obj = Path(output_path) if output_path else None
        writer = None
        codec = "avc1"
        browser_playable = True
        codec_warning: str | None = None
        if out_path_obj:
            writer, codec = self._open_output_writer(out_path_obj, fps, (width, height))

        frame_total = 0
        processed = 0
        detections = 0
        violations = 0
        peak = {lane: 0 for lane in worker.signal_controller.lanes}
        interval = max(1, int(detection_interval or self.config.get("uploads", {}).get("detection_interval", 1)))
        last_results = None
        cancelled = False
        cb_arity = self._progress_callback_arity(progress_callback)
        last_reported = -1

        def _emit_progress(done: int, proc: int) -> None:
            nonlocal last_reported
            if progress_callback is None:
                return
            last_reported = done
            if cb_arity >= 3:
                progress_callback(done, expected_total, proc)
            else:
                progress_callback(done, max(expected_total or 0, done))

        _emit_progress(0, 0)
        try:
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    cancelled = True
                    break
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
                if progress_callback is not None and frame_total % interval == 0:
                    _emit_progress(frame_total, processed)
                if effective_max_frames and frame_total >= effective_max_frames:
                    break
            if not cancelled and progress_callback is not None and frame_total != last_reported:
                _emit_progress(frame_total, processed)
        finally:
            cap.release()
            if writer:
                writer.release()

        if cancelled or (cancel_event is not None and cancel_event.is_set()):
            if out_path_obj:
                out_path_obj.unlink(missing_ok=True)
            logger.info("process_video_file: cancelled after %s frames", frame_total)
            return {
                "cancelled": True,
                "frames_total": frame_total,
                "frames_processed": processed,
                "detections_total": detections,
                "violations_total": violations,
                "peak_lane_counts": peak,
                "output_path": None,
            }

        if out_path_obj and out_path_obj.exists():
            if codec == "avc1":
                codec = "h264"
                browser_playable = True
                codec_warning = None
            else:
                codec, browser_playable, codec_warning = self._transcode_to_h264(out_path_obj)

        summary = {
            "frames_total": frame_total,
            "frames_processed": processed,
            "detections_total": detections,
            "violations_total": violations,
            "peak_lane_counts": peak,
            "output_path": output_path,
            "codec": codec,
            "browser_playable": browser_playable,
            "codec_warning": codec_warning,
            "detector": worker.density_detector.model_info(),
            "last_results": last_results or {},
        }
        logger.info(
            "process_video_file: %s frames, %s processed, %s vehicle detections, %s violations, codec=%s, output=%s",
            frame_total,
            processed,
            detections,
            violations,
            codec,
            output_path,
        )
        return summary

    # ------------------------------------------------------------------
    def snapshot(self) -> dict:
        with self._lock:
            latest = self.latest_results
        return copy.deepcopy(latest)

    def stats(self) -> dict:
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
