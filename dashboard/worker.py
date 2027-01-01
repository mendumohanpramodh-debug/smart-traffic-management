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


NETWORK_STREAM_SCHEMES = ("rtsp://", "http://", "https://")


def is_file_source(source: str | int | None) -> bool:
    """Return True only when *source* refers to a local video file path."""
    if not isinstance(source, str):
        return False
    stripped = source.strip()
    if stripped in ("0", ""):
        return False
    if stripped.lower().startswith(NETWORK_STREAM_SCHEMES):
        return False
    return True


class LiveWorker:
    def __init__(
        self,
        system,
        *,
        source: str | int | None = None,
        max_process_fps: float = 3.0,
        stream_fps: float = 15.0,
        reconnect_initial_delay: float = 1.0,
        reconnect_max_delay: float = 30.0,
        alert_dispatcher=None,
    ):
        self.system = system
        self.source = source if source is not None else system.config.get("camera_source", 0)
        self.max_process_fps = max(0.2, float(max_process_fps))
        self.stream_fps = max(1.0, float(stream_fps))
        self.reconnect_initial_delay = max(0.01, float(reconnect_initial_delay))
        self.reconnect_max_delay = max(self.reconnect_initial_delay, float(reconnect_max_delay))
        self.alert_dispatcher = alert_dispatcher
        self._stop = threading.Event()
        self._lifecycle_lock = threading.Lock()
        self._wake_cond = threading.Condition()
        self._reconnect_requested = False
        self._thread: threading.Thread | None = None
        self.running = False
        self.state = "offline"
        self.connected = False
        self.reconnect_attempts = 0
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
    def _is_file_source(self) -> bool:
        return is_file_source(self.source)

    def _backoff_delay(self, attempt: int) -> float:
        exponent = max(0, int(attempt) - 1)
        return min(self.reconnect_max_delay, self.reconnect_initial_delay * (2**exponent))

    def _wait_backoff(self, delay: float) -> bool:
        """Sleep up to *delay* seconds unless stopped or woken by reconnect()."""
        with self._wake_cond:
            if self._stop.is_set():
                return False
            if self._reconnect_requested:
                self._reconnect_requested = False
                return True
            self._wake_cond.wait(timeout=max(0.0, delay))
            self._reconnect_requested = False
            return not self._stop.is_set()

    def _consume_reconnect_request(self) -> bool:
        with self._wake_cond:
            if self._reconnect_requested:
                self._reconnect_requested = False
                return True
            return False

    # ------------------------------------------------------------------
    def start(self) -> None:
        with self._lifecycle_lock:
            if self._thread and self._thread.is_alive():
                return
            self._stop.clear()
            with self._wake_cond:
                self._reconnect_requested = False
            self._thread = threading.Thread(target=self._run, name="traffic-live-worker", daemon=True)
            self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        with self._wake_cond:
            self._wake_cond.notify_all()
        thread = self._thread
        if thread:
            thread.join(timeout=timeout)

    def reconnect(self) -> None:
        """Wake any backoff sleep immediately, force reopen, or restart if stopped."""
        with self._lifecycle_lock:
            if self._thread and self._thread.is_alive():
                with self._wake_cond:
                    self._reconnect_requested = True
                    self._wake_cond.notify_all()
                return
            self._stop.clear()
            with self._wake_cond:
                self._reconnect_requested = False
            self._thread = threading.Thread(target=self._run, name="traffic-live-worker", daemon=True)
            self._thread.start()

    def status(self) -> dict:
        return {
            "running": self.running,
            "state": self.state,
            "connected": self.connected,
            "reconnect_attempts": self.reconnect_attempts,
            "source": self.source_label,
            "frames_read": self.frames_read,
            "frames_processed": self.frames_processed,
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
            cap.release()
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
        self.state = "reconnecting"
        self.connected = False
        self.reconnect_attempts = 0

        is_file = self._is_file_source()
        loop = bool(self.system.config.get("loop_video", True))
        process_interval = 1.0 / self.max_process_fps
        stream_interval = 1.0 / self.stream_fps

        last_process = 0.0
        last_encode = 0.0
        last_results = None

        try:
            while not self._stop.is_set():
                cap = self._open()
                if cap is None:
                    self.connected = False
                    self.state = "reconnecting"
                    self.reconnect_attempts += 1
                    delay = self._backoff_delay(self.reconnect_attempts)
                    logger.warning(
                        "live worker open failed (attempt %s); retrying in %.1fs",
                        self.reconnect_attempts,
                        delay,
                    )
                    if not self._wait_backoff(delay):
                        break
                    continue

                self.connected = True
                self.state = "live"
                self.reconnect_attempts = 0
                self.last_error = ""

                # A file must be paced against the wall clock; otherwise OpenCV reads it
                # as fast as the CPU allows and the "live" feed loops many times a second.
                video_fps = cap.get(cv2.CAP_PROP_FPS) or float(self.system.config.get("fps", 25))
                frame_interval = 1.0 / max(1.0, float(video_fps)) if is_file else 0.0
                next_frame_at = time.monotonic()

                needs_backoff = False
                clean_eof = False
                try:
                    while not self._stop.is_set():
                        if self._consume_reconnect_request():
                            self.connected = False
                            self.state = "reconnecting"
                            logger.info("live worker manual reconnect requested for %s", self.source_label)
                            break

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
                            if is_file and not loop:
                                clean_eof = True
                                self.connected = False
                                self.state = "offline"
                                self.last_error = ""
                                logger.info("live worker reached end of file %s", self.source_label)
                                break
                            self.connected = False
                            self.state = "reconnecting"
                            self.reconnect_attempts += 1
                            self.last_error = f"lost connection to video source: {self.source_label}"
                            if not self._stream_degraded:
                                self._stream_degraded = True
                                self._emit_stream_alert("end_of_stream", self.last_error)
                            needs_backoff = True
                            break

                        if self._stream_degraded:
                            self._stream_degraded = False
                            self.last_error = ""
                            self._emit_stream_alert("recovered")

                        self.frames_read += 1
                        now = time.monotonic()
                        if now - last_process >= process_interval:
                            last_results = self.system.process_frame(frame)
                            self.frames_processed += 1
                            last_process = now

                        if now - last_encode >= stream_interval:
                            annotated = (
                                self.system.draw_complete_analysis(frame, last_results, include_hud=False)
                                if last_results
                                else frame
                            )
                            ok, buffer = cv2.imencode(".jpg", annotated, [int(cv2.IMWRITE_JPEG_QUALITY), 80])
                            if ok:
                                self.system.set_latest_jpeg(buffer.tobytes())
                                self.last_frame_at = time.time()
                            last_encode = now
                finally:
                    cap.release()

                if clean_eof:
                    break

                if needs_backoff and not self._stop.is_set():
                    delay = self._backoff_delay(self.reconnect_attempts)
                    logger.warning(
                        "live worker read failed (attempt %s); retrying in %.1fs",
                        self.reconnect_attempts,
                        delay,
                    )
                    if not self._wait_backoff(delay):
                        break
        except Exception as exc:  # pragma: no cover - defensive
            self.last_error = str(exc)
            self._stream_degraded = True
            self._emit_stream_alert("worker_crashed", self.last_error)
            logger.exception("live worker crashed: %s", exc)
        finally:
            self.running = False
            self.connected = False
            self.state = "offline"
            logger.info("live worker stopped")
