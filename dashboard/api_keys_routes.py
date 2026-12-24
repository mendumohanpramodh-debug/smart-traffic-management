"""Standalone Flask REST blueprint for scoped API key management.

Register on any Flask application via ``register_api_keys_routes(app, store=...)``.
Protected by ``api_auth`` and sets ``Cache-Control: no-store`` on all responses.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from flask import Blueprint, Flask, Response, current_app, g, jsonify, request

from core.api_keys import APIKeyStore

try:
    from dashboard.auth import api_auth
except ImportError:
    from core.security import api_auth

api_keys_bp = Blueprint("api_keys", __name__, url_prefix="/api/v1/api-keys")


def _resolve_default_db_path(app: Flask) -> Path:
    configured = app.config.get("API_KEYS_DB_PATH")
    if configured:
        return Path(configured)
    traffic_ext = app.extensions.get("traffic")
    if isinstance(traffic_ext, dict):
        system = traffic_ext.get("system")
        db = getattr(system, "db", None)
        db_path = getattr(db, "path", None)
        if db_path:
            return Path(db_path)
    return Path("data/traffic.db")


def _get_store() -> APIKeyStore:
    store = current_app.extensions.get("api_key_store")
    if isinstance(store, APIKeyStore):
        return store
    store = APIKeyStore(_resolve_default_db_path(current_app))
    current_app.extensions["api_key_store"] = store
    return store


def register_api_keys_routes(app: Flask, *, store: APIKeyStore | None = None) -> APIKeyStore:
    """Attach an ``APIKeyStore`` and register ``api_keys_bp`` on ``app``."""
    resolved_store = store if store is not None else APIKeyStore(_resolve_default_db_path(app))
    app.extensions["api_key_store"] = resolved_store
    if api_keys_bp.name not in app.blueprints:
        app.register_blueprint(api_keys_bp)
    return resolved_store


@api_keys_bp.after_request
def _set_no_store_headers(response: Response) -> Response:
    response.headers["Cache-Control"] = "no-store"
    response.headers.setdefault("Pragma", "no-cache")
    return response


@api_keys_bp.route("", methods=["GET"])
@api_auth
def list_api_keys() -> tuple[Response, int]:
    include_revoked = request.args.get("include_revoked", "").strip().lower() in {
        "1",
        "true",
        "yes",
    }
    keys = _get_store().list_keys(include_revoked=include_revoked)
    return jsonify({"keys": keys, "count": len(keys)}), 200


@api_keys_bp.route("", methods=["POST"])
@api_auth
def create_api_key() -> tuple[Response, int]:
    payload: Any = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"error": "JSON object body required"}), 400

    name = payload.get("name")
    scopes = payload.get("scopes", [])
    if not isinstance(scopes, list):
        return jsonify({"error": "scopes must be a list of strings"}), 400
    ttl_seconds = payload.get("ttl_seconds")

    user = getattr(g, "user", None)
    created_by = user.get("username", "system") if isinstance(user, dict) else "system"

    try:
        created = _get_store().create_key(
            name=name,
            scopes=scopes,
            created_by=created_by,
            ttl_seconds=ttl_seconds,
        )
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    return jsonify(created), 201


@api_keys_bp.route("/<key_id>", methods=["DELETE"])
@api_auth
def revoke_api_key(key_id: str) -> tuple[Response, int]:
    revoked = _get_store().revoke_key(key_id)
    if not revoked:
        return jsonify({"error": "API key not found"}), 404
    return jsonify({"id": key_id, "revoked": True}), 200
