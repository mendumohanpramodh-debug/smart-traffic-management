"""Persistent single-worker subprocess queue for offline video uploads.

Upload jobs are enqueued onto a FIFO queue in the web process and drained one at
a time by a dedicated ``spawn`` worker subprocess.  The worker loads
``TrafficDensityDetector`` and ``EmergencyAccidentDetector`` once at startup and
reuses those models across jobs while creating fresh per-job tracker, signal,
and violation state with ``persist=False``.  Only plain JSON-serializable
payloads cross the process boundary.
"""

from __future__ import annotations

import atexit
import copy
import json
import logging
import multiprocessing
import os
import queue
import threading
import time
import uuid
import weakref
from typing import Callable

logger = logging.getLogger("traffic.jobs")

TERMINAL = ("done", "error")


class JobQueueFullError(RuntimeError):
    """Raised when active plus queued upload jobs reach the configured cap."""


class _WorkerCrashedError(RuntimeError):
    """Raised when the upload worker subprocess exits unexpectedly."""


def _send_json(conn, message: dict) -> None:
    conn.send_bytes(json.dumps(message).encode("utf-8"))


def _recv_json(conn) -> dict:
    return json.loads(conn.recv_bytes().decode("utf-8"))


def _upload_worker_main(config_json: str, req_conn, res_conn) -> None:
    """Entry point for the persistent ``spawn`` upload worker subprocess."""
    try:
        config = json.loads(config_json)
        from detection.emergency import EmergencyAccidentDetector
        from detection.traffic_density import TrafficDensityDetector
        from main import process_video_with_models

        density_detector = TrafficDensityDetector(config)
        emergency_detector = EmergencyAccidentDetector(config)
        _send_json(res_conn, {"type": "ready", "pid": os.getpid()})
    except Exception as exc:
        try:
            _send_json(res_conn, {"type": "init_error", "error": str(exc)})
        except Exception:
            pass
        return

    try:
        while True:
            try:
                msg = _recv_json(req_conn)
            except EOFError:
                break

            msg_type = msg.get("type")
            if msg_type == "shutdown":
                break
            if msg_type != "job":
                continue

            job_id = msg["job_id"]
            payload = msg["payload"]
            try:
                def on_progress(frames_done: int, frames_total: int | None, frames_processed: int) -> None:
                    _send_json(
                        res_conn,
                        {
                            "type": "progress",
                            "job_id": job_id,
                            "frames_done": frames_done,
                            "frames_total": frames_total,
                            "frames_processed": frames_processed,
                        },
                    )

                result = process_video_with_models(
                    config,
                    payload["input_path"],
                    payload.get("output_path"),
                    density_detector=density_detector,
                    emergency_detector=emergency_detector,
                    max_frames=payload.get("max_frames"),
                    detection_interval=payload.get("detection_interval"),
                    progress_callback=on_progress,
                )
                if isinstance(result, dict) and "error" in result and "frames_total" not in result:
                    _send_json(
                        res_conn,
                        {"type": "result", "job_id": job_id, "ok": False, "error": str(result["error"])},
                    )
                else:
                    _send_json(
                        res_conn,
                        {"type": "result", "job_id": job_id, "ok": True, "result": result},
                    )
            except Exception as exc:  # pragma: no cover - user supplied video
                _send_json(
                    res_conn,
                    {"type": "result", "job_id": job_id, "ok": False, "error": str(exc)},
                )
    finally:
        for conn in (req_conn, res_conn):
            try:
                conn.close()
            except Exception:
                pass


def _shutdown_ref(ref: weakref.ReferenceType[JobManager]) -> None:
    manager = ref()
    if manager is not None:
        manager.shutdown()


class JobManager:
    """FIFO upload job queue backed by a single persistent ``spawn`` worker subprocess."""

    def __init__(
        self,
        config: dict | None = None,
        *,
        max_jobs: int = 50,
        max_queue_size: int = 4,
        worker_target: Callable | None = None,
        shutdown_timeout: float = 5.0,
        startup_timeout: float = 120.0,
    ):
        self._config = copy.deepcopy(config) if config is not None else {}
        self._config_json = json.dumps(self._config)
        self._worker_target = worker_target or _upload_worker_main
        self._shutdown_timeout = float(shutdown_timeout)
        self._startup_timeout = float(startup_timeout)

        self._jobs: dict[str, dict] = {}
        self._lock = threading.Lock()
        self.max_jobs = max(1, int(max_jobs))
        self.max_workers = 1
        self.max_queue_size = max(0, int(max_queue_size))
        self.max_in_flight = self.max_workers + self.max_queue_size

        self._queue: queue.Queue[dict | None] = queue.Queue()
        self._stop_event = threading.Event()
        self._closed = False

        self._ctx = multiprocessing.get_context("spawn")
        self._dispatcher: threading.Thread | None = None
        self._worker_proc = None
        self._req_conn = None
        self._res_conn = None

        atexit.register(_shutdown_ref, weakref.ref(self))

    def _in_flight_locked(self) -> int:
        return sum(1 for job in self._jobs.values() if job["status"] not in TERMINAL)

    def in_flight(self) -> int:
        with self._lock:
            return self._in_flight_locked()

    def is_full(self) -> bool:
        with self._lock:
            return self._in_flight_locked() >= self.max_in_flight

    @property
    def worker_pid(self) -> int | None:
        with self._lock:
            proc = self._worker_proc
        if proc is not None and proc.is_alive():
            return proc.pid
        return None

    def submit(
        self,
        name: str,
        payload: dict,
        *,
        meta: dict | None = None,
        job_id: str | None = None,
        on_complete: Callable[[dict], dict | None] | None = None,
        on_error: Callable[[Exception], None] | None = None,
        on_finally: Callable[[], None] | None = None,
    ) -> str:
        # Validate plain JSON-serializable IPC payload up front.
        json.dumps(payload)

        job_id = job_id or uuid.uuid4().hex[:12]
        job = {
            "id": job_id,
            "name": name,
            "status": "queued",
            "created": time.time(),
            "started": None,
            "finished": None,
            "progress": {
                "frames_done": 0,
                "frames_total": None,
                "frames_processed": 0,
                "percent": 0,
            },
            "result": None,
            "error": None,
            "meta": copy.deepcopy(meta) if meta else {},
        }
        with self._lock:
            if self._closed:
                raise RuntimeError("JobManager is shut down")
            if self._in_flight_locked() >= self.max_in_flight:
                raise JobQueueFullError(
                    f"upload queue full ({self.max_in_flight} active/queued jobs max)"
                )
            self._jobs[job_id] = job
            self._prune()
            self._ensure_dispatcher_locked()

        self._queue.put(
            {
                "job_id": job_id,
                "payload": payload,
                "on_complete": on_complete,
                "on_error": on_error,
                "on_finally": on_finally,
            }
        )
        return job_id

    def update_progress(
        self,
        job_id: str,
        frames_done: int,
        frames_total: int | None = None,
        frames_processed: int = 0,
    ) -> None:
        done = max(0, int(frames_done))
        total = int(frames_total) if frames_total is not None and int(frames_total) > 0 else None
        processed = max(0, int(frames_processed))
        percent = min(100, max(0, round((done / total) * 100))) if total else None
        with self._lock:
            job = self._jobs.get(job_id)
            if not job:
                return
            job["progress"] = {
                "frames_done": done,
                "frames_total": total,
                "frames_processed": processed,
                "percent": percent,
            }

    def _ensure_dispatcher_locked(self) -> None:
        if self._dispatcher is not None and self._dispatcher.is_alive():
            return
        self._dispatcher = threading.Thread(
            target=self._dispatch_loop,
            name="upload-job-dispatcher",
            daemon=True,
        )
        self._dispatcher.start()

    def _worker_alive(self) -> bool:
        with self._lock:
            proc = self._worker_proc
        return proc is not None and proc.is_alive()

    def _cleanup_worker(self, *, graceful: bool = False, timeout: float | None = None) -> None:
        with self._lock:
            proc = self._worker_proc
            req_conn = self._req_conn
            res_conn = self._res_conn
            self._worker_proc = None
            self._req_conn = None
            self._res_conn = None

        wait_timeout = self._shutdown_timeout if timeout is None else timeout

        if graceful and req_conn is not None and proc is not None and proc.is_alive():
            try:
                _send_json(req_conn, {"type": "shutdown"})
            except Exception:
                pass

        for conn in (req_conn, res_conn):
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

        if proc is not None:
            try:
                if proc.is_alive():
                    proc.join(timeout=wait_timeout if graceful else 0.5)
                if proc.is_alive():
                    proc.terminate()
                    proc.join(timeout=min(2.0, wait_timeout))
                if proc.is_alive():
                    proc.kill()
                    proc.join(timeout=1.0)
                else:
                    proc.join(timeout=0.1)
            except Exception:
                pass

    def _start_worker(self) -> None:
        self._cleanup_worker(graceful=False)

        req_r, req_w = self._ctx.Pipe(duplex=False)
        res_r, res_w = self._ctx.Pipe(duplex=False)
        proc = self._ctx.Process(
            target=self._worker_target,
            args=(self._config_json, req_r, res_w),
            name="traffic-upload-worker",
            daemon=True,
        )
        proc.start()
        # Close child-owned pipe ends in the parent so child crashes immediately produce EOF.
        req_r.close()
        res_w.close()

        with self._lock:
            self._worker_proc = proc
            self._req_conn = req_w
            self._res_conn = res_r

        deadline = time.monotonic() + self._startup_timeout
        while True:
            if res_r.poll(0.1):
                try:
                    msg = _recv_json(res_r)
                except EOFError as exc:
                    exitcode = proc.exitcode
                    self._cleanup_worker(graceful=False)
                    raise RuntimeError(
                        f"upload worker exited during startup (exit code {exitcode})"
                    ) from exc
                if msg.get("type") == "ready":
                    logger.info("upload worker started (pid=%s)", proc.pid)
                    return
                error = msg.get("error") or "unknown startup error"
                self._cleanup_worker(graceful=False)
                raise RuntimeError(f"upload worker failed to initialize: {error}")

            if not proc.is_alive():
                exitcode = proc.exitcode
                self._cleanup_worker(graceful=False)
                raise RuntimeError(f"upload worker exited during startup (exit code {exitcode})")

            if self._stop_event.is_set():
                self._cleanup_worker(graceful=False)
                raise RuntimeError("upload worker shut down during startup")

            if time.monotonic() >= deadline:
                self._cleanup_worker(graceful=False)
                raise RuntimeError("upload worker startup timed out")

    def _ensure_worker(self) -> None:
        if not self._worker_alive():
            self._start_worker()

    def _run_job_in_worker(self, job_id: str, payload: dict) -> dict:
        self._ensure_worker()
        with self._lock:
            proc = self._worker_proc
            req_conn = self._req_conn
            res_conn = self._res_conn

        if proc is None or req_conn is None or res_conn is None:
            raise _WorkerCrashedError("upload worker is not available")

        try:
            _send_json(req_conn, {"type": "job", "job_id": job_id, "payload": payload})
        except (BrokenPipeError, EOFError, OSError) as exc:
            raise _WorkerCrashedError(f"failed to send job to upload worker: {exc}") from exc

        while True:
            if res_conn.poll(0.1):
                try:
                    msg = _recv_json(res_conn)
                except EOFError as exc:
                    exitcode = proc.exitcode
                    raise _WorkerCrashedError(
                        f"upload worker exited unexpectedly (exit code {exitcode})"
                    ) from exc
                if msg.get("type") == "progress" and msg.get("job_id") == job_id:
                    self.update_progress(
                        job_id,
                        msg.get("frames_done", 0),
                        msg.get("frames_total"),
                        msg.get("frames_processed", 0),
                    )
                    continue
                if msg.get("type") == "result" and msg.get("job_id") == job_id:
                    if not msg.get("ok"):
                        raise RuntimeError(msg.get("error") or "upload job failed")
                    return msg["result"]

            if not proc.is_alive():
                while res_conn.poll(0):
                    try:
                        msg = _recv_json(res_conn)
                        if msg.get("type") == "progress" and msg.get("job_id") == job_id:
                            self.update_progress(
                                job_id,
                                msg.get("frames_done", 0),
                                msg.get("frames_total"),
                                msg.get("frames_processed", 0),
                            )
                            continue
                        if msg.get("type") == "result" and msg.get("job_id") == job_id:
                            if not msg.get("ok"):
                                raise RuntimeError(msg.get("error") or "upload job failed")
                            return msg["result"]
                    except EOFError:
                        break
                exitcode = proc.exitcode
                raise _WorkerCrashedError(
                    f"upload worker exited unexpectedly (exit code {exitcode})"
                )

            if self._stop_event.is_set():
                raise _WorkerCrashedError("upload worker shut down")

    def _dispatch_loop(self) -> None:
        try:
            while not self._stop_event.is_set():
                item = self._queue.get()
                if item is None or self._stop_event.is_set():
                    break

                job_id = item["job_id"]
                payload = item["payload"]
                on_complete = item["on_complete"]
                on_error = item.get("on_error")
                on_finally = item.get("on_finally")

                with self._lock:
                    job = self._jobs.get(job_id)
                    if job is not None:
                        job["status"] = "running"
                        job["started"] = time.time()

                crashed = False
                final_status = "done"
                final_result = None
                final_error = None
                try:
                    result = self._run_job_in_worker(job_id, payload)
                    if on_complete is not None:
                        updated = on_complete(result)
                        if updated is not None:
                            result = updated
                    final_result = result
                except _WorkerCrashedError as exc:
                    crashed = True
                    final_status = "error"
                    final_error = str(exc)
                    logger.error("upload job %s failed due to worker exit: %s", job_id, exc)
                    if on_error is not None:
                        try:
                            on_error(exc)
                        except Exception as cb_exc:
                            logger.warning("upload job %s error callback failed: %s", job_id, cb_exc)
                except Exception as exc:
                    final_status = "error"
                    final_error = str(exc)
                    logger.warning("upload job %s failed: %s", job_id, exc)
                    if on_error is not None:
                        try:
                            on_error(exc)
                        except Exception as cb_exc:
                            logger.warning("upload job %s error callback failed: %s", job_id, cb_exc)
                finally:
                    if on_finally is not None:
                        try:
                            on_finally()
                        except Exception as cb_exc:
                            logger.warning("upload job %s cleanup callback failed: %s", job_id, cb_exc)
                    with self._lock:
                        if job is not None:
                            job["status"] = final_status
                            if final_status == "done":
                                job["result"] = final_result
                                progress = job["progress"]
                                if isinstance(final_result, dict):
                                    if final_result.get("frames_total") is not None:
                                        total = max(0, int(final_result["frames_total"]))
                                        progress["frames_total"] = total
                                        progress["frames_done"] = total
                                    if final_result.get("frames_processed") is not None:
                                        progress["frames_processed"] = max(0, int(final_result["frames_processed"]))
                                progress["percent"] = 100
                            else:
                                job["error"] = final_error
                            job["finished"] = time.time()

                if crashed:
                    self._cleanup_worker(graceful=False)
                    if not self._stop_event.is_set():
                        try:
                            self._start_worker()
                        except Exception as exc:
                            logger.error("failed to restart upload worker: %s", exc)
        finally:
            self._cleanup_worker(graceful=True)

    def shutdown(self, timeout: float | None = None, *, wait: bool = True) -> None:
        """Cleanly stop the dispatcher thread and terminate the upload worker subprocess."""
        wait_timeout = self._shutdown_timeout if timeout is None else timeout
        with self._lock:
            self._closed = True
            dispatcher = self._dispatcher
        self._stop_event.set()
        self._queue.put(None)

        if wait and dispatcher is not None and dispatcher.is_alive() and dispatcher is not threading.current_thread():
            dispatcher.join(timeout=wait_timeout)

        self._cleanup_worker(graceful=True, timeout=wait_timeout)

    def _prune(self) -> None:
        if len(self._jobs) <= self.max_jobs:
            return
        finished = sorted(
            (j for j in self._jobs.values() if j["status"] in TERMINAL),
            key=lambda j: j.get("finished") or 0,
        )
        for job in finished[: max(0, len(self._jobs) - self.max_jobs)]:
            self._jobs.pop(job["id"], None)

    def get(self, job_id: str) -> dict | None:
        with self._lock:
            job = self._jobs.get(job_id)
            return copy.deepcopy(job) if job else None

    def list(self) -> list[dict]:
        with self._lock:
            return [
                copy.deepcopy(j)
                for j in sorted(self._jobs.values(), key=lambda j: j["created"], reverse=True)
            ]
