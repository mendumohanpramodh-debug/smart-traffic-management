"""Production Gunicorn configuration for Smart Traffic Management.

Usage:
    gunicorn -c gunicorn.conf.py wsgi:app

Important invariant:
    ``workers`` is intentionally pinned to ``1``.  The live capture worker,
    adaptive signal controller state, MJPEG frame buffer, rate limiter, and
    upload job manager live in process memory, and the embedded SQLite WAL
    database expects single-writer coordination.  Scale HTTP concurrency with
    ``GUNICORN_THREADS`` rather than multiple worker processes.
"""

from __future__ import annotations

import os
import sys

_VALID_LOG_LEVELS = frozenset({"debug", "info", "warning", "error", "critical"})


def _env_str(name: str, default: str) -> str:
    raw = os.environ.get(name)
    if raw is None:
        return default
    value = raw.strip()
    return value if value else default


def _env_int(name: str, default: int, *, minimum: int = 1) -> int:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        parsed = int(raw.strip())
    except ValueError:
        return default
    return max(minimum, parsed)


def _resolve_log_level() -> str:
    raw = os.environ.get("GUNICORN_LOG_LEVEL") or os.environ.get("TRAFFIC_LOG_LEVEL") or "info"
    normalized = raw.strip().lower()
    if normalized == "warn":
        normalized = "warning"
    return normalized if normalized in _VALID_LOG_LEVELS else "info"


# ---------------------------------------------------------------------------
# Network & worker model
# ---------------------------------------------------------------------------
bind = _env_str("GUNICORN_BIND", "0.0.0.0:5000")

# Single-process worker invariant: shared in-memory traffic state (LiveWorker,
# adaptive signal controller, MJPEG frame buffer, rate limiter, JobManager)
# and SQLite WAL single-writer safety require exactly one worker process.
# Deliberately ignores WEB_CONCURRENCY / GUNICORN_WORKERS.
workers = 1
worker_class = "gthread"
threads = _env_int("GUNICORN_THREADS", 8, minimum=1)

# Do not preload the application before forking: avoids cloning background
# threads, OpenCV/YOLO handles, and SQLite connections across fork().
preload_app = False

# ---------------------------------------------------------------------------
# Timeouts & keep-alive
# ---------------------------------------------------------------------------
timeout = _env_int("GUNICORN_TIMEOUT", 120, minimum=1)
graceful_timeout = _env_int("GUNICORN_GRACEFUL_TIMEOUT", 30, minimum=1)
keepalive = _env_int("GUNICORN_KEEPALIVE", 5, minimum=1)

# ---------------------------------------------------------------------------
# Structured logging (stdout / stderr)
# ---------------------------------------------------------------------------
loglevel = _resolve_log_level()
accesslog = "-"
errorlog = "-"
access_log_format = (
    'remote=%(h)s method=%(m)s path="%(U)s" query="%(q)s" '
    'status=%(s)s bytes=%(b)s duration_us=%(D)s ua="%(a)s"'
)


# ---------------------------------------------------------------------------
# Server lifecycle hooks
# ---------------------------------------------------------------------------
def on_starting(server) -> None:
    """Log effective Gunicorn runtime parameters on master startup."""
    log = getattr(server, "log", None)
    if log is not None:
        log.info(
            "starting smart-traffic gunicorn master "
            "(bind=%s workers=%s worker_class=%s threads=%s timeout=%ss "
            "graceful_timeout=%ss keepalive=%ss preload_app=%s loglevel=%s)",
            bind,
            workers,
            worker_class,
            threads,
            timeout,
            graceful_timeout,
            keepalive,
            preload_app,
            loglevel,
        )


def worker_exit(server, worker) -> None:
    """Gracefully stop the background live capture worker when a worker exits."""
    log = getattr(server, "log", None)
    pid = getattr(worker, "pid", None)
    wsgi_mod = sys.modules.get("wsgi")
    if wsgi_mod is not None:
        flask_app = getattr(wsgi_mod, "app", None)
        traffic_ext = getattr(flask_app, "extensions", {}).get("traffic", {})
        live_worker = traffic_ext.get("worker")
        if live_worker is not None and hasattr(live_worker, "stop"):
            try:
                live_worker.stop(timeout=5.0)
            except Exception as exc:  # pragma: no cover - defensive shutdown guard
                if log is not None:
                    log.warning("error stopping live worker during worker_exit (pid=%s): %s", pid, exc)
    if log is not None:
        log.info("smart-traffic gunicorn worker exited (pid=%s)", pid)
