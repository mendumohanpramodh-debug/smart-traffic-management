"""Production WSGI entry point for Gunicorn and PEP 3333 servers.

Exposes both ``app`` (Gunicorn convention: ``wsgi:app``) and ``application``
(standard WSGI alias: ``wsgi:application``).

Set ``TRAFFIC_DISABLE_WORKER=1`` to import this module without starting the
background video capture worker or registering process-exit side effects.
"""

from __future__ import annotations

import atexit
import os
import sys
from pathlib import Path

from flask import Flask
from werkzeug.middleware.proxy_fix import ProxyFix

# Ensure the repository root is importable regardless of the caller's cwd.
_ROOT = str(Path(__file__).resolve().parent)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from dashboard.app import create_app  # noqa: E402

_TRUTHY = frozenset({"1", "true", "yes", "on"})


def _worker_disabled_by_env() -> bool:
    return os.environ.get("TRAFFIC_DISABLE_WORKER", "").strip().lower() in _TRUTHY


def create_wsgi_app(config_path: str | os.PathLike | None = None) -> Flask:
    """Build and configure the Flask WSGI application for production."""
    start_worker = not _worker_disabled_by_env()
    flask_app = create_app(config_path=config_path, start_worker=start_worker)

    if os.environ.get("TRAFFIC_TRUST_PROXY") == "1":
        flask_app.wsgi_app = ProxyFix(
            flask_app.wsgi_app,
            x_for=1,
            x_proto=1,
            x_host=1,
            x_prefix=1,
        )

    traffic_ext = flask_app.extensions.get("traffic", {})
    if traffic_ext.get("worker_enabled"):
        worker = traffic_ext.get("worker")
        if worker is not None and hasattr(worker, "stop"):
            atexit.register(worker.stop)

    return flask_app


app = create_wsgi_app()
application = app

__all__ = ["app", "application", "create_wsgi_app"]
