"""Central route blueprint registry for the dashboard application.

To add a new domain route module, create a module under ``dashboard/routes/``
defining a Flask ``Blueprint`` and add it to ``BLUEPRINTS`` below.
"""

from __future__ import annotations

from flask import Blueprint, Flask

from dashboard.routes.admin import bp as admin_bp
from dashboard.routes.alerts import bp as alerts_bp
from dashboard.routes.auth import bp as auth_bp
from dashboard.routes.errors import register_error_handlers
from dashboard.routes.ops import bp as ops_bp
from dashboard.routes.signals import bp as signals_bp
from dashboard.routes.stream import bp as stream_bp
from dashboard.routes.uploads import bp as uploads_bp
from dashboard.routes.violations import bp as violations_bp

BLUEPRINTS: tuple[Blueprint, ...] = (
    auth_bp,
    stream_bp,
    ops_bp,
    signals_bp,
    violations_bp,
    alerts_bp,
    admin_bp,
    uploads_bp,
)


def register_routes(app: Flask) -> None:
    """Register all dashboard blueprints on ``app``."""
    for blueprint in BLUEPRINTS:
        app.register_blueprint(blueprint)


__all__ = ["BLUEPRINTS", "register_error_handlers", "register_routes"]
