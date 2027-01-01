"""Background video worker.

One worker owns the capture device and the detection pipeline; the web layer
only reads the latest JPEG and result snapshot.  This avoids running a separate
YOLO inference per browser tab (the original design) and keeps CPU use flat as
viewers are added.
"""

from __future__ import annotations

import logging
import threading
import time
from pathlib import Path

import cv2

from core.config import project_path, redact_source

logger = logging.getLogger("traffic.worker")


class LiveWorker:
    def __init__(
        self,
        system,
        *,
        source: str | int | None = None,
        max_process_fps: float = 3.0,
        stream_fps: float = 15.0,
        alert_dispatcher=None,
    ):
        self.system = system
        self.source = source if source is not None else system.config.get("camera_source", 0)
        self.max_process_fps = max(0.2, float(max_process_fps))
        self.stream_fps = max(1.0, float(stream_fps))
        self.alert_dispatcher = alert_dispatcher
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._viewer_lock = threading.Lock()
        self._active_viewers = 0
        self._viewer_wake = threading.Event()
        self._frame_lock = threading.Lock()
        self._latest_raw_frame = None
        self._latest_results = None
        self.running = False
        self.last_error = ""
        self.last_frame_at = 0.0
        self.frames_read = 0
        self.frames_processed = 0
        self.started_at = 0.0
        self.source_label = str(redact_source(self.source))
        self._stream_degraded = False

    def _emit_stream_alert(self, state: str, error: str = "") -> None:
        dispatcher = self.alert_dispatcher or getattr(self.system, "alert_dispatcher", None)
        if dispatcher is None:
            return
        dedup_key = f"camera_disconnect:{state}" if state == "recovered" else "camera_disconnect"
        dispatcher.emit(
            "camera_disconnect",
            {"state": state, "source": self.source_label, "error": error},
            source=self.source_label,
            dedup_key=dedup_key,
        )

    # ------------------------------------------------------------------
    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="traffic-live-worker", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=timeout)

    def add_viewer(self) -> int:
        with self._viewer_lock:
            self._active_viewers += 1
            count = self._active_viewers
        self._viewer_wake.set()
        return count

    def remove_viewer(self) -> int:
        with self._viewer_lock:
            if self._active_viewers > 0:
                self._active_viewers -= 1
            count = self._active_viewers
            if count == 0:
                self._viewer_wake.clear()
        return count

    @property
    def active_viewers(self) -> int:
        with self._viewer_lock:
            return self._active_viewers

    def _encode_frame(self, frame, results) -> bytes | None:
        annotated = (
            self.system.draw_complete_analysis(frame, results, include_hud=False)
            if results
            else frame
        )
        ok, buffer = cv2.imencode(".jpg", annotated, [int(cv2.IMWRITE_JPEG_QUALITY), 80])
        if not ok:
            return None
        return buffer.tobytes()

    def render_snapshot(self) -> bytes | None:
        with self._frame_lock:
            frame = self._latest_raw_frame
            results = self._latest_results
        if frame is None:
            return None
        jpeg = self._encode_frame(frame, results)
        if jpeg is None:
            return None
        self.system.set_latest_jpeg(jpeg)
        return jpeg

    def status(self) -> dict:
        return {
            "running": self.running,
            "source": self.source_label,
            "frames_read": self.frames_read,
            "frames_processed": self.frames_processed,
            "active_viewers": self.active_viewers,
            "last_frame_age_seconds": round(time.time() - self.last_frame_at, 2) if self.last_frame_at else None,
            "last_error": self.last_error,
            "uptime_seconds": round(time.time() - self.started_at, 1) if self.started_at else 0,
        }

    # ------------------------------------------------------------------
    def _open(self):
        source = self.source
        if isinstance(source, str) and source not in ("0", "") and "://" not in source:
            source = str(project_path(source))
        cap = cv2.VideoCapture(source)
        if not cap.isOpened():
            self.last_error = f"could not open video source: {self.source_label}"
            logger.error(self.last_error)
            self._stream_degraded = True
            self._emit_stream_alert("open_failed", self.last_error)
            return None
        width, height = self.system.config.get("resolution", [1280, 720])
        cap.set(cv2.CAP_PROP_FRAME_WIDTH, width)
        cap.set(cv2.CAP_PROP_FRAME_HEIGHT, height)
        self.last_error = ""
        logger.info("live worker opened source %s", self.source_label)
        return cap

    def _run(self) -> None:
        self.running = True
        self.started_at = time.time()
        cap = self._open()
        if cap is None:
            self.running = False
            return

        is_file = isinstance(self.source, str) and self.source not in ("0", "")
        loop = bool(self.system.config.get("loop_video", True))
        process_interval = 1.0 / self.max_process_fps
        stream_interval = 1.0 / self.stream_fps

        # A file must be paced against the wall clock; otherwise OpenCV reads it
        # as fast as the CPU allows and the "live" feed loops many times a second.
        video_fps = cap.get(cv2.CAP_PROP_FPS) or float(self.system.config.get("fps", 25))
        frame_interval = 1.0 / max(1.0, float(video_fps)) if is_file else 0.0
        next_frame_at = time.monotonic()

        last_process = 0.0
        last_encode = 0.0
        last_results = None
        bootstrapped = self.system.latest_frame_jpeg is not None

        try:
            while not self._stop.is_set():
                if is_file:
                    now = time.monotonic()
                    if now < next_frame_at:
                        time.sleep(min(0.02, next_frame_at - now))
                        continue
                    next_frame_at += frame_interval
                    # Inference takes longer than a video frame: drop frames with
                    # grab() so playback stays in real time instead of lagging.
                    behind = time.monotonic() - next_frame_at
                    while behind > frame_interval and not self._stop.is_set():
                        if not cap.grab():
                            break
                        self.frames_read += 1
                        next_frame_at += frame_interval
                        behind -= frame_interval
                    if time.monotonic() - next_frame_at > 5 * frame_interval:
                        next_frame_at = time.monotonic() + frame_interval

                ok, frame = cap.read()
                if not ok:
                    if is_file and loop:
                        cap.set(cv2.CAP_PROP_POS_FRAMES, 0)
                        next_frame_at = time.monotonic()
                        continue
                    self.last_error = "end of stream"
                    if not self._stream_degraded:
                        self._stream_degraded = True
                        self._emit_stream_alert("end_of_stream", self.last_error)
                    time.sleep(0.2)
                    continue

                if self._stream_degraded:
                    self._stream_degraded = False
                    self.last_error = ""
                    self._emit_stream_alert("recovered")

                self.frames_read += 1
                self.last_frame_at = time.time()
                now = time.monotonic()
                if now - last_process >= process_interval:
                    last_results = self.system.process_frame(frame)
                    self.frames_processed += 1
                    last_process = now

                with self._frame_lock:
                    self._latest_raw_frame = frame
                    self._latest_results = last_results

                if not bootstrapped and self.system.latest_frame_jpeg is None:
                    self._viewer_wake.clear()
                    jpeg = self._encode_frame(frame, last_results)
                    if jpeg is not None:
                        self.system.set_latest_jpeg(jpeg)
                        bootstrapped = True
                    last_encode = now
                elif self.active_viewers > 0 and (self._viewer_wake.is_set() or now - last_encode >= stream_interval):
                    self._viewer_wake.clear()
                    jpeg = self._encode_frame(frame, last_results)
                    if jpeg is not None:
                        self.system.set_latest_jpeg(jpeg)
                    last_encode = now
        except Exception as exc:  # pragma: no cover - defensive
            self.last_error = str(exc)
            self._stream_degraded = True
            self._emit_stream_alert("worker_crashed", self.last_error)
            logger.exception("live worker crashed: %s", exc)
        finally:
            cap.release()
            self.running = False
            logger.info("live worker stopped")
