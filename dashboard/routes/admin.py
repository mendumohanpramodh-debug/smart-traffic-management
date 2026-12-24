"""Admin routes (/api/audit, /api/users)."""

from __future__ import annotations

from flask import current_app, jsonify, request

from core.security import client_ip, current_user, hash_password, login_required, require_csrf
from dashboard.routes._blueprint import UnprefixedBlueprint

bp = UnprefixedBlueprint("admin", __name__)


@bp.route("/api/audit")
@login_required("admin")
def api_audit():
    system = current_app.extensions["traffic"]["system"]
    raw_limit = request.args.get("limit")
    if raw_limit is None or raw_limit == "":
        limit = 100
    else:
        try:
            limit = int(raw_limit)
        except (TypeError, ValueError):
            return jsonify({"error": "limit must be an integer"}), 400
        limit = max(1, min(limit, 100))
    return jsonify({"recent": system.db.recent_audit(limit)})


@bp.route("/api/users", methods=["GET"])
@login_required("admin")
def api_users():
    system = current_app.extensions["traffic"]["system"]
    return jsonify({"users": system.db.list_users()})


@bp.route("/api/users", methods=["POST"])
@login_required("admin")
@require_csrf
def api_users_create():
    system = current_app.extensions["traffic"]["system"]
    payload = request.get_json(silent=True) or request.form
    username = (payload.get("username") or "").strip()
    password = payload.get("password") or ""
    role = payload.get("role") or "viewer"
    if not username or len(password) < 10 or role not in ("viewer", "operator", "admin"):
        return jsonify({"error": "username, password (>=10 chars) and valid role are required"}), 400
    if system.db.get_user(username):
        return jsonify({"error": "user already exists"}), 409

    system.db.create_user(username, hash_password(password), role)
    system.db.audit(current_user()["username"], current_user()["role"], "user_create", f"{username}:{role}", client_ip())
    return jsonify({"status": "created", "username": username, "role": role}), 201
