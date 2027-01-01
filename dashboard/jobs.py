"""In-process background job registry for video uploads."""

from __future__ import annotations

import concurrent.futures
import copy
import threading
import time
import uuid
from typing import Callable

TERMINAL = ("done", "error")


class JobQueueFullError(RuntimeError):
    """Raised when active plus queued upload jobs reach the configured cap."""


class JobManager:
    def __init__(self, max_jobs: int = 50, max_workers: int = 1, max_queue_size: int = 4):
        self._jobs: dict[str, dict] = {}
        self._lock = threading.Lock()
        self.max_jobs = max(1, int(max_jobs))
        self.max_workers = max(1, int(max_workers))
        self.max_queue_size = max(0, int(max_queue_size))
        self.max_in_flight = self.max_workers + self.max_queue_size
        self._executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=self.max_workers,
            thread_name_prefix="upload-worker",
        )
        self._shutdown = False

    def _in_flight_locked(self) -> int:
        return sum(1 for job in self._jobs.values() if job["status"] not in TERMINAL)

    def in_flight(self) -> int:
        with self._lock:
            return self._in_flight_locked()

    def is_full(self) -> bool:
        with self._lock:
            return self._in_flight_locked() >= self.max_in_flight

    def submit(
        self,
        name: str,
        func: Callable[[], dict],
        meta: dict | None = None,
        *,
        job_id: str | None = None,
    ) -> str:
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
            if self._shutdown:
                raise RuntimeError("JobManager has been shut down")
            if self._in_flight_locked() >= self.max_in_flight:
                raise JobQueueFullError(
                    f"upload queue full ({self.max_in_flight} active/queued jobs max)"
                )
            self._jobs[job_id] = job
            self._prune()

        def runner():
            with self._lock:
                job["status"] = "running"
                job["started"] = time.time()
            try:
                result = func()
                with self._lock:
                    job["status"] = "done"
                    job["result"] = result
                    progress = job["progress"]
                    if isinstance(result, dict):
                        if result.get("frames_total") is not None:
                            total = max(0, int(result["frames_total"]))
                            progress["frames_total"] = total
                            progress["frames_done"] = total
                        if result.get("frames_processed") is not None:
                            progress["frames_processed"] = max(0, int(result["frames_processed"]))
                    progress["percent"] = 100
            except Exception as exc:  # pragma: no cover - user supplied video
                with self._lock:
                    job["status"] = "error"
                    job["error"] = str(exc)
            finally:
                with self._lock:
                    job["finished"] = time.time()

        try:
            self._executor.submit(runner)
        except Exception:
            with self._lock:
                self._jobs.pop(job_id, None)
            raise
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

    def shutdown(self, wait: bool = True, *, cancel_futures: bool = False) -> None:
        with self._lock:
            if self._shutdown:
                return
            self._shutdown = True
        self._executor.shutdown(wait=wait, cancel_futures=cancel_futures)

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
