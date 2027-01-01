"""In-process background job registry for video uploads with optional SQLite persistence."""

from __future__ import annotations

import concurrent.futures
import copy
import inspect
import logging
import threading
import time
import uuid
from typing import Any, Callable

logger = logging.getLogger("traffic.jobs")

TERMINAL = ("done", "error", "cancelled")


class JobQueueFullError(RuntimeError):
    """Raised when active plus queued upload jobs reach the configured cap."""


class JobCancelledError(RuntimeError):
    """Raised by a job function when cooperative cancellation is triggered."""


class JobManager:
    def __init__(
        self,
        max_jobs: int = 50,
        max_workers: int = 1,
        max_queue_size: int = 4,
        db: Any | None = None,
    ):
        self._jobs: dict[str, dict] = {}
        self._cancel_events: dict[str, threading.Event] = {}
        self._done_events: dict[str, threading.Event] = {}
        self._futures: dict[str, concurrent.futures.Future] = {}
        self._on_cancel: dict[str, Callable[[], None]] = {}
        self._lock = threading.Lock()
        self._db = db
        self.max_jobs = max(1, int(max_jobs))
        self.max_workers = max(1, int(max_workers))
        self.max_queue_size = max(0, int(max_queue_size))
        self.max_in_flight = self.max_workers + self.max_queue_size
        self._executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=self.max_workers,
            thread_name_prefix="upload-worker",
        )
        if self._db is not None:
            try:
                recovered = self._db.mark_stale_jobs_as_error()
                if recovered:
                    logger.warning("marked %s stale upload job(s) as error on startup", recovered)
            except Exception as exc:  # pragma: no cover - defensive startup
                logger.warning("failed to recover stale upload jobs: %s", exc)

    def _in_flight_locked(self) -> int:
        return sum(1 for job in self._jobs.values() if job["status"] not in TERMINAL)

    def in_flight(self) -> int:
        with self._lock:
            return self._in_flight_locked()

    def is_full(self) -> bool:
        with self._lock:
            return self._in_flight_locked() >= self.max_in_flight

    @staticmethod
    def _accepts_runtime_hooks(func: Callable[..., dict]) -> bool:
        try:
            sig = inspect.signature(func)
        except (TypeError, ValueError):
            return False
        positional = [
            p
            for p in sig.parameters.values()
            if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        ]
        has_varargs = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in sig.parameters.values())
        return has_varargs or len(positional) >= 2

    @staticmethod
    def _build_progress(job: dict) -> dict:
        status = job.get("status")
        result = job.get("result") if isinstance(job.get("result"), dict) else None
        raw_total = job.get("frames_total")
        total = int(raw_total) if raw_total is not None and int(raw_total) > 0 else None
        done = max(0, int(job.get("frames_processed") or 0))
        processed = done
        if result is not None:
            if result.get("frames_total") is not None:
                total = max(0, int(result["frames_total"]))
                done = total
            if result.get("frames_processed") is not None:
                processed = max(0, int(result["frames_processed"]))
        if status == "done":
            percent: int | None = 100
        elif status == "queued":
            percent = 0
        elif total:
            percent = min(100, max(0, round((done / total) * 100)))
        else:
            percent = None
        return {
            "frames_done": done,
            "frames_total": total,
            "frames_processed": processed,
            "percent": percent,
        }

    def _persist_update(self, job_id: str, **fields: Any) -> None:
        if self._db is None:
            return
        try:
            self._db.update_job(job_id, **fields)
        except Exception as exc:  # pragma: no cover - never crash worker
            logger.warning("failed to persist job %s update: %s", job_id, exc)

    def submit(
        self,
        name: str,
        func: Callable[..., dict],
        meta: dict | None = None,
        *,
        job_id: str | None = None,
        frames_total: int = 0,
        username: str | None = None,
        on_cancel: Callable[[], None] | None = None,
    ) -> str:
        job_id = job_id or uuid.uuid4().hex[:12]
        meta_dict = copy.deepcopy(meta) if meta else {}
        effective_user = username if username is not None else meta_dict.get("username")
        created_at = time.time()
        total_int = max(0, int(frames_total or 0))
        job = {
            "id": job_id,
            "name": name,
            "status": "queued",
            "created": created_at,
            "started": None,
            "finished": None,
            "frames_processed": 0,
            "frames_total": total_int,
            "progress": {
                "frames_done": 0,
                "frames_total": total_int if total_int > 0 else None,
                "frames_processed": 0,
                "percent": 0,
            },
            "result": None,
            "error": None,
            "upload_id": None,
            "username": effective_user,
            "meta": meta_dict,
        }
        cancel_event = threading.Event()
        done_event = threading.Event()
        with self._lock:
            if self._in_flight_locked() >= self.max_in_flight:
                raise JobQueueFullError(
                    f"upload queue full ({self.max_in_flight} active/queued jobs max)"
                )
            self._jobs[job_id] = job
            self._cancel_events[job_id] = cancel_event
            self._done_events[job_id] = done_event
            if on_cancel is not None:
                self._on_cancel[job_id] = on_cancel
            self._prune()

        if self._db is not None:
            try:
                self._db.create_job(
                    job_id,
                    name,
                    status="queued",
                    created_at=created_at,
                    frames_processed=0,
                    frames_total=job["frames_total"],
                    username=effective_user,
                    meta=meta_dict,
                )
            except Exception:
                with self._lock:
                    self._jobs.pop(job_id, None)
                    self._cancel_events.pop(job_id, None)
                    self._done_events.pop(job_id, None)
                    self._on_cancel.pop(job_id, None)
                raise

        def progress_cb(
            frames_done: int,
            total: int | None = None,
            frames_processed: int | None = None,
        ) -> None:
            self.update_progress(
                job_id,
                frames_done,
                total,
                frames_processed if frames_processed is not None else frames_done,
            )

        accepts_hooks = self._accepts_runtime_hooks(func)

        def runner():
            try:
                with self._lock:
                    if cancel_event.is_set() or job["status"] == "cancelled":
                        now = time.time()
                        job["status"] = "cancelled"
                        job["finished"] = job["finished"] or now
                        cleanup = self._on_cancel.pop(job_id, None)
                    else:
                        job["status"] = "running"
                        job["started"] = time.time()
                        cleanup = None
                        started_ts = job["started"]
                if cancel_event.is_set() or job["status"] == "cancelled":
                    if cleanup is not None:
                        try:
                            cleanup()
                        except Exception:  # pragma: no cover
                            pass
                    self._persist_update(job_id, status="cancelled", finished=job["finished"])
                    return

                self._persist_update(job_id, status="running", started=started_ts)

                result = func(progress_cb, cancel_event) if accepts_hooks else func()
                if cancel_event.is_set() or (isinstance(result, dict) and result.get("cancelled")):
                    finished_ts = time.time()
                    with self._lock:
                        job["status"] = "cancelled"
                        job["result"] = None
                        job["error"] = None
                        job["finished"] = finished_ts
                    self._persist_update(
                        job_id,
                        status="cancelled",
                        result=None,
                        error=None,
                        finished=finished_ts,
                    )
                    return

                finished_ts = time.time()
                upload_id = result.get("upload_id") if isinstance(result, dict) else None
                final_total = (
                    int(result.get("frames_total"))
                    if isinstance(result, dict) and result.get("frames_total") is not None
                    else job["frames_total"]
                )
                final_done = final_total if final_total > 0 else job["frames_processed"]
                with self._lock:
                    job["status"] = "done"
                    job["result"] = result
                    job["upload_id"] = upload_id
                    job["frames_total"] = final_total
                    job["frames_processed"] = final_done
                    job["finished"] = finished_ts
                    progress = job["progress"]
                    if isinstance(result, dict):
                        if result.get("frames_total") is not None:
                            total = max(0, int(result["frames_total"]))
                            progress["frames_total"] = total
                            progress["frames_done"] = total
                        if result.get("frames_processed") is not None:
                            progress["frames_processed"] = max(0, int(result["frames_processed"]))
                    progress["percent"] = 100
                self._persist_update(
                    job_id,
                    status="done",
                    result=result,
                    upload_id=upload_id,
                    frames_total=final_total,
                    frames_processed=final_done,
                    finished=finished_ts,
                )
            except JobCancelledError:
                finished_ts = time.time()
                with self._lock:
                    job["status"] = "cancelled"
                    job["result"] = None
                    job["error"] = None
                    job["finished"] = finished_ts
                self._persist_update(
                    job_id,
                    status="cancelled",
                    result=None,
                    error=None,
                    finished=finished_ts,
                )
            except Exception as exc:  # pragma: no cover - user supplied video
                finished_ts = time.time()
                with self._lock:
                    job["status"] = "error"
                    job["error"] = str(exc)
                    job["finished"] = finished_ts
                self._persist_update(
                    job_id,
                    status="error",
                    error=str(exc),
                    finished=finished_ts,
                )
            finally:
                with self._lock:
                    self._futures.pop(job_id, None)
                    self._on_cancel.pop(job_id, None)
                done_event.set()

        try:
            future = self._executor.submit(runner)
            with self._lock:
                self._futures[job_id] = future
        except Exception:
            with self._lock:
                self._jobs.pop(job_id, None)
                self._cancel_events.pop(job_id, None)
                self._done_events.pop(job_id, None)
                self._on_cancel.pop(job_id, None)
            if self._db is not None:
                self._persist_update(job_id, status="error", error="executor submission failed", finished=time.time())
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
        effective_total = 0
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
            job["frames_processed"] = done
            if total is not None:
                job["frames_total"] = max(done, total)
            effective_total = int(job.get("frames_total") or 0)
        if self._db is not None:
            try:
                self._db.update_job_progress(job_id, done, effective_total)
            except Exception as exc:  # pragma: no cover
                logger.warning("failed to persist job %s progress: %s", job_id, exc)

    def cancel(self, job_id: str, wait_timeout: float = 0.5) -> dict | None:
        with self._lock:
            job = self._jobs.get(job_id)
            cancel_event = self._cancel_events.get(job_id)
            done_event = self._done_events.get(job_id)
            future = self._futures.get(job_id)
            if job is None:
                # Check DB for historical/terminal jobs
                pass
            elif job["status"] in TERMINAL:
                return copy.deepcopy(job)

        if job is None:
            if self._db is not None:
                return self.get(job_id)
            return None

        if cancel_event is not None:
            cancel_event.set()

        cancelled_before_start = False
        cleanup: Callable[[], None] | None = None
        if future is not None and future.cancel():
            cancelled_before_start = True
            finished_ts = time.time()
            with self._lock:
                job["status"] = "cancelled"
                job["result"] = None
                job["error"] = None
                job["finished"] = finished_ts
                self._futures.pop(job_id, None)
                cleanup = self._on_cancel.pop(job_id, None)
            if cleanup is not None:
                try:
                    cleanup()
                except Exception:  # pragma: no cover
                    pass
            self._persist_update(
                job_id,
                status="cancelled",
                result=None,
                error=None,
                finished=finished_ts,
            )
            if done_event is not None:
                done_event.set()
            return self.get(job_id)

        if not cancelled_before_start and done_event is not None and wait_timeout > 0:
            done_event.wait(timeout=wait_timeout)

        return self.get(job_id)

    def shutdown(self, wait: bool = False) -> None:
        with self._lock:
            for ev in self._cancel_events.values():
                ev.set()
        self._executor.shutdown(wait=wait)

    def _prune(self) -> None:
        if len(self._jobs) <= self.max_jobs:
            return
        finished = sorted(
            (j for j in self._jobs.values() if j["status"] in TERMINAL),
            key=lambda j: j.get("finished") or 0,
        )
        for job in finished[: max(0, len(self._jobs) - self.max_jobs)]:
            jid = job["id"]
            self._jobs.pop(jid, None)
            self._cancel_events.pop(jid, None)
            self._done_events.pop(jid, None)
            self._futures.pop(jid, None)
            self._on_cancel.pop(jid, None)

    def _attach_progress(self, job: dict) -> dict:
        with self._lock:
            mem = self._jobs.get(job["id"])
            if mem is not None and "progress" in mem:
                job["progress"] = copy.deepcopy(mem["progress"])
            elif "progress" not in job:
                job["progress"] = self._build_progress(job)
        return job

    def get(self, job_id: str) -> dict | None:
        if self._db is not None:
            db_job = self._db.get_job(job_id)
            if db_job is not None:
                return self._attach_progress(copy.deepcopy(db_job))
        with self._lock:
            job = self._jobs.get(job_id)
            return copy.deepcopy(job) if job else None

    def list(self, limit: int = 50) -> list[dict]:
        if self._db is not None:
            db_jobs = [self._attach_progress(copy.deepcopy(j)) for j in self._db.list_jobs(limit=limit)]
            seen = {j["id"] for j in db_jobs}
            with self._lock:
                extra = [copy.deepcopy(j) for jid, j in self._jobs.items() if jid not in seen]
            combined = db_jobs + extra
            combined.sort(key=lambda j: j.get("created") or 0, reverse=True)
            return combined[: int(limit)]
        with self._lock:
            return [
                copy.deepcopy(j)
                for j in sorted(self._jobs.values(), key=lambda j: j["created"], reverse=True)[: int(limit)]
            ]
