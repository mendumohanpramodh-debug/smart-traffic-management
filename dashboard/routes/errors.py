"""HTTP error handlers for the dashboard application."""

from __future__ import annotations

import logging

from flask import Flask, current_app, jsonify, redirect, render_template, request, url_for

logger = logging.getLogger("traffic.web")


def register_error_handlers(app: Flask) -> None:
    """Register application-level HTTP error handlers on ``app``."""

    @app.errorhandler(401)
    def unauthorized(_):
        if request.path.startswith("/api/"):
            return jsonify({"error": "authentication required"}), 401
        return redirect(url_for("login", next=request.path))

    @app.errorhandler(403)
    def forbidden(_):
        if request.path.startswith("/api/"):
            return jsonify({"error": "forbidden"}), 403
        return render_template("error.html", code=403, message="You do not have permission to view this page."), 403

    @app.errorhandler(404)
    def not_found(_):
        if request.path.startswith("/api/"):
            return jsonify({"error": "not found"}), 404
        return render_template("error.html", code=404, message="Page not found."), 404

    @app.errorhandler(413)
    def too_large(_):
        config = current_app.extensions["traffic"]["config"]
        return jsonify({"error": f"file exceeds {config.get('uploads', {}).get('max_mb', 200)} MB limit"}), 413

    @app.errorhandler(500)
    def server_error(exc):
        logger.exception("unhandled error: %s", exc)
        return jsonify({"error": "internal server error"}), 500
