"""Template context processor and HTTP security headers middleware."""

from __future__ import annotations

from flask import Flask, current_app, request

from core.security import current_user, generate_csrf
from dashboard import VERSION


def register_middleware(app: Flask) -> None:
    """Attach template globals and HTTP security headers to ``app``."""

    @app.context_processor
    def inject_template_globals():
        system = current_app.extensions["traffic"]["system"]
        return {
            "user": current_user(),
            "csrf_token": generate_csrf(),
            "app_name": "Smart Traffic Management",
            "version": VERSION,
            "detector": system.density_detector.model_info(),
        }

    @app.after_request
    def security_headers(response):
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        response.headers.setdefault("Permissions-Policy", "geolocation=(), microphone=(), camera=()")
        response.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
            "script-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'",
        )
        if request.path.startswith("/api/") or request.path in ("/", "/stream"):
            response.headers["Cache-Control"] = "no-store"
        return response
