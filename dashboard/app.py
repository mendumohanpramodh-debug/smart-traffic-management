"""Flask dashboard and JSON API application factory.

Security model
--------------
* session login with hashed passwords (PBKDF2-SHA256)
* roles: viewer < operator < admin
* CSRF token on every state-changing request
* optional machine API key (``X-API-Key``)
* login and upload rate limiting
* strict upload validation and a hard size limit
* security headers, no CDN dependencies
"""

from __future__ import annotations

import logging
import os
import secrets
import sys
import threading
import time
from datetime import timedelta
from pathlib import Path

# Support both `python dashboard/app.py` and `gunicorn wsgi:app`.
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from flask import Flask

from core.alerts import AlertDispatcher
from core.config import load_config, project_path
from core.logging_setup import setup_logging
from core.security import RateLimiter, UserStore
from dashboard import VERSION
from dashboard.jobs import JobManager
from dashboard.middleware import register_middleware
from dashboard.routes import register_error_handlers, register_routes
from dashboard.routes.auth import _safe_next
from dashboard.routes.uploads import (
    ALLOWED_VIDEO,
    _cleanup_output_dir,
    _cleanup_stale_files,
    _ext,
)
from dashboard.worker import LiveWorker
from main import SmartTrafficManagementSystem

logger = logging.getLogger("traffic.web")

__all__ = [
    "ALLOWED_VIDEO",
    "VERSION",
    "_cleanup_output_dir",
    "_cleanup_stale_files",
    "_ext",
    "_safe_next",
    "create_app",
]


def create_app(config_path=None, processor=None, start_worker: bool = True) -> Flask:
    config = load_config(config_path)
    setup_logging(config.get("logging", {}).get("level", "INFO"), config.get("logging", {}).get("dir", "logs"))

    app = Flask(__name__, template_folder="templates", static_folder="static")
    secret = config.get("security", {}).get("secret_key") or os.environ.get("TRAFFIC_SECRET_KEY", "")
    if not secret:
        secret = secrets.token_hex(32)
        logger.warning("TRAFFIC_SECRET_KEY is not set; using an ephemeral key (sessions end on restart)")
    app.config.update(
        SECRET_KEY=secret,
        API_KEY=config.get("security", {}).get("api_key") or os.environ.get("TRAFFIC_API_KEY", ""),
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=os.environ.get("TRAFFIC_COOKIE_SECURE") == "1",
        PERMANENT_SESSION_LIFETIME=timedelta(hours=int(config.get("security", {}).get("session_hours", 8))),
        MAX_CONTENT_LENGTH=int(config.get("uploads", {}).get("max_mb", 200)) * 1024 * 1024,
    )
    app.json.sort_keys = False

    system = processor or SmartTrafficManagementSystem(config=config)
    uploads_cfg = config.get("uploads", {})
    retention = config.get("retention", {})
    if retention.get("purge_on_start"):
        try:
            days = int(retention.get("days", 90))
            removed = system.db.purge_older_than(days)
            removed_files = _cleanup_output_dir(
                project_path(uploads_cfg.get("output_dir", "output")),
                uploads_cfg,
                max_age_seconds=days * 86400,
            )
            logger.info(
                "retention purge removed %s rows and %s files older than %s days",
                removed,
                removed_files,
                days,
            )
        except Exception as exc:  # pragma: no cover - startup must not fail
            logger.warning("retention purge failed: %s", exc)
    else:
        try:
            system.db.purge_expired_sessions()
        except Exception as exc:  # pragma: no cover - startup must not fail
            logger.warning("expired session purge failed: %s", exc)

    alerts = getattr(system, "alert_dispatcher", None)
    if alerts is None:
        alerts = AlertDispatcher(system.db, config=config)
        system.alert_dispatcher = alerts
    alerts.start()

    worker = LiveWorker(
        system,
        max_process_fps=float(config.get("processing", {}).get("max_fps", 3.0)),
        stream_fps=float(config.get("processing", {}).get("stream_fps", 15.0)),
        alert_dispatcher=alerts,
    )
    jobs = JobManager(
        max_workers=int(uploads_cfg.get("max_workers", 1)),
        max_queue_size=int(uploads_cfg.get("max_queue_size", 4)),
    )
    bootstrap_user = os.environ.get("TRAFFIC_ADMIN_USER", "admin")
    bootstrap_password = os.environ.get("TRAFFIC_ADMIN_PASSWORD", "")
    if not system.db.list_users() and not bootstrap_password:
        bootstrap_password = secrets.token_urlsafe(15)
        logger.warning(
            "TRAFFIC_ADMIN_PASSWORD is not set; generated a one-time password for %s: %s",
            bootstrap_user,
            bootstrap_password,
        )
    users = UserStore(
        system.db,
        bootstrap_user=bootstrap_user,
        bootstrap_password=bootstrap_password,
    )
    limiter = RateLimiter()
    max_stream_clients = max(1, int(config.get("processing", {}).get("max_stream_clients", 6)))
    stream_semaphore = threading.BoundedSemaphore(max_stream_clients)

    worker_enabled = start_worker and os.environ.get("TRAFFIC_DISABLE_WORKER") != "1"
    app.extensions["traffic"] = {
        "config": config,
        "system": system,
        "worker": worker,
        "worker_enabled": worker_enabled,
        "alerts": alerts,
        "jobs": jobs,
        "users": users,
        "limiter": limiter,
        "max_stream_clients": max_stream_clients,
        "stream_semaphore": stream_semaphore,
        "started_at": time.time(),
    }

    if worker_enabled:
        worker.start()

    register_middleware(app)
    register_routes(app)
    register_error_handlers(app)

    logger.info("dashboard ready (detector=%s, worker=%s)", system.density_detector.model_name or "none", "on" if worker.running else "off")
    return app


if __name__ == "__main__":
    app = create_app()
    cfg = app.extensions["traffic"]["config"]
    host = cfg.get("security", {}).get("host", "127.0.0.1")
    port = int(cfg.get("security", {}).get("port", 5000))
    app.run(host=host, port=port, debug=False, threaded=True, use_reloader=False)
