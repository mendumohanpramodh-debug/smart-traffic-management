"""Background video worker.

One worker owns the capture device and the detection pipeline; the web layer
only reads the latest JPEG and result snapshot.  This avoids running a separate
YOLO inference per browser tab (the original design) and keeps CPU use flat as
viewers are added.
"""

from __future__ import annotations

import atexit
import logging
import threading
import time
import weakref
from pathlib import Path

import cv2

from core.config import project_path, redact_source
from core.shutdown import install_shutdown_handlers

logger = logging.getLogger("traffic.worker")

__all__ = ["LiveWorker", "install_shutdown_handlers"]


class LiveWorker:
    def __init__(
        self,
        system,
        *,
        source: str | int | None = None,
        max_process_fps: float = 3.0,
        stream_fps: float = 15.0,
        register_atexit: bool = True,
        alert_dispatcher=None,
    ):
        self.system = system
        self.source = source if source is not None else system.config.get("camera_source", 0)
        self.max_process_fps = max(0.2, float(max_process_fps))
        self.stream_fps = max(1.0, float(stream_fps))
        self.alert_dispatcher = alert_dispatcher
        self._stop = threading.Event()
        self._lifecycle_lock = threading.Lock()
        self._cap_lock = threading.Lock()
        self._cap = None
        self._thread: threading.Thread | None = None
        self._register_atexit = bool(register_atexit)
        self._atexit_cb = None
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

    @property
    def is_stopping(self) -> bool:
        return self._stop.is_set()

    # ------------------------------------------------------------------
    def _register_atexit_hook(self) -> None:
        if not self._register_atexit or self._atexit_cb is not None:
            return
        worker_ref = weakref.ref(self)

        def _on_exit() -> None:
            worker = worker_ref()
            if worker is not None:
                try:
                    worker.stop(timeout=3.0)
                except Exception:  # pragma: no cover - interpreter shutdown
                    pass

        self._atexit_cb = _on_exit
        atexit.register(_on_exit)

    def _unregister_atexit_hook(self) -> None:
        cb = self._atexit_cb
        if cb is not None:
            self._atexit_cb = None
            try:
                atexit.unregister(cb)
            except Exception:  # pragma: no cover - interpreter shutdown
                pass

    def _release_capture(self) -> None:
        with self._cap_lock:
            cap = self._cap
            self._cap = None
        if cap is not None:
            try:
                cap.release()
            except Exception as exc:  # pragma: no cover - defensive
                logger.warning("failed to release video capture: %s", exc)

    def _flush_system(self) -> None:
        flush = getattr(self.system, "flush", None)
        if callable(flush):
            try:
                flush()
            except Exception as exc:  # pragma: no cover - defensive
                logger.warning("failed to flush system state on worker stop: %s", exc)

    # ------------------------------------------------------------------
    def start(self) -> None:
        with self._lifecycle_lock:
            if self._thread and self._thread.is_alive():
                return
            self._stop.clear()
            self._register_atexit_hook()
            self._thread = threading.Thread(target=self._run, name="traffic-live-worker", daemon=True)
            self._thread.start()

    def stop(self, timeout: float = 5.0) -> bool:
        """Signal the worker loop to exit, join its thread, release capture, and flush state.

        Safe and idempotent to call multiple times or before ``start()``.
        Returns ``True`` if the worker thread has stopped cleanly within *timeout*,
        or ``False`` if it is still alive after *timeout*.
        """
        self._stop.set()
        with self._lifecycle_lock:
            thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=timeout)
            if thread.is_alive():
                logger.warning("live worker did not stop within %.1fs", timeout)
                return False
        with self._lifecycle_lock:
            if self._thread is thread and (thread is None or not thread.is_alive()):
                self._thread = None
            self._unregister_atexit_hook()
        if thread is None or not thread.is_alive():
            self._release_capture()
            self._flush_system()
        return True

    def status(self) -> dict:
        return {
            "running": self.running,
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
            try:
                cap.release()
            except Exception:  # pragma: no cover - defensive
                pass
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

        with self._cap_lock:
            self._cap = cap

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

        try:
            while not self._stop.is_set():
                if is_file:
                    now = time.monotonic()
                    if now < next_frame_at:
                        self._stop.wait(min(0.02, next_frame_at - now))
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
                    if self._stop.is_set():
                        break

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
                    self._stop.wait(0.2)
                    continue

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
                    if self._stop.is_set():
                        break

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
        except Exception as exc:  # pragma: no cover - defensive
            self.last_error = str(exc)
            self._stream_degraded = True
            self._emit_stream_alert("worker_crashed", self.last_error)
            logger.exception("live worker crashed: %s", exc)
        finally:
            self._release_capture()
            self.running = False
            self._flush_system()
            logger.info("live worker stopped")
