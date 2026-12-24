"""In-process background job registry for video uploads."""

from __future__ import annotations

import concurrent.futures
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

    def submit(self, name: str, func: Callable[[], dict], meta: dict | None = None) -> str:
        job_id = uuid.uuid4().hex[:12]
        job = {
            "id": job_id,
            "name": name,
            "status": "queued",
            "created": time.time(),
            "started": None,
            "finished": None,
            "result": None,
            "error": None,
            "meta": meta or {},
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
            return dict(job) if job else None

    def list(self) -> list[dict]:
        with self._lock:
            return [dict(j) for j in sorted(self._jobs.values(), key=lambda j: j["created"], reverse=True)]
