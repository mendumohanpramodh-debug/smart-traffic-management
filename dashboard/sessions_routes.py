"""Standalone Flask Blueprint for active user session inspection and revocation.

Exposes:
- ``GET /api/v1/sessions``: list active sessions (scoped to caller, or all for admin / API key)
- ``DELETE /api/v1/sessions/<session_ref>``: revoke a single active session
- ``POST /api/v1/sessions/revoke-others``: revoke all other active sessions for the current user

Raw session tokens are never stored in SQLite (``core.db`` stores SHA-256 digests)
and this blueprint further redacts stored hashes to a short hexadecimal prefix.
"""

from __future__ import annotations

import hmac
from types import SimpleNamespace
from typing import Any

from flask import Blueprint, Flask, Response, current_app, g, jsonify, request, session

from core.db import Database, _hash_session_id, utc_now
from core.security import api_auth, client_ip

SESSION_REF_LENGTH = 16
_MIN_REF_LENGTH = 8
_MAX_REF_LENGTH = 64
_HEX_CHARS = frozenset("0123456789abcdef")

sessions_bp = Blueprint("sessions", __name__, url_prefix="/api/v1/sessions")


def _get_db() -> Database | None:
    db = current_app.extensions.get("sessions_db")
    if db is not None:
        return db
    traffic_ext = current_app.extensions.get("traffic")
    if isinstance(traffic_ext, dict) and "system" in traffic_ext:
        return getattr(traffic_ext["system"], "db", None)
    return None


def _is_api_key_request() -> bool:
    api_key = current_app.config.get("API_KEY") or ""
    supplied = request.headers.get("X-API-Key", "")
    return bool(api_key and supplied and hmac.compare_digest(supplied, api_key))


def _is_privileged(user: dict[str, Any]) -> bool:
    return _is_api_key_request() or user.get("role") == "admin"


def _current_session_hash() -> str | None:
    if _is_api_key_request():
        return None
    raw_sid = session.get("sid")
    if not raw_sid or not isinstance(raw_sid, str):
        return None
    return _hash_session_id(raw_sid)


def _redact_session_id(stored_hash: str) -> str:
    return stored_hash[:SESSION_REF_LENGTH]


def _normalize_session_ref(session_ref: str) -> str | None:
    ref = session_ref.strip().lower()
    if not (_MIN_REF_LENGTH <= len(ref) <= _MAX_REF_LENGTH):
        return None
    if any(ch not in _HEX_CHARS for ch in ref):
        return None
    return ref


@sessions_bp.after_request
def _attach_no_store(response: Response) -> Response:
    response.headers["Cache-Control"] = "no-store"
    return response


@sessions_bp.route("", methods=["GET"])
@api_auth
def list_sessions():
    db = _get_db()
    if db is None:
        return jsonify({"error": "database unavailable"}), 503

    user: dict[str, Any] = g.user
    privileged = _is_privileged(user)
    now = utc_now()
    current_hash = _current_session_hash()

    filter_username: str | None = None
    if privileged:
        requested = (request.args.get("username") or "").strip()
        if requested:
            filter_username = requested
    else:
        filter_username = user["username"]

    with db._connect() as conn:
        if filter_username is not None:
            rows = conn.execute(
                "SELECT session_id, username, created_at, expires_at "
                "FROM sessions "
                "WHERE revoked_at IS NULL AND expires_at > ? AND username = ? "
                "ORDER BY created_at DESC, session_id ASC",
                (now, filter_username),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT session_id, username, created_at, expires_at "
                "FROM sessions "
                "WHERE revoked_at IS NULL AND expires_at > ? "
                "ORDER BY created_at DESC, session_id ASC",
                (now,),
            ).fetchall()

    items = [
        {
            "session_id": _redact_session_id(row["session_id"]),
            "username": row["username"],
            "created_at": row["created_at"],
            "expires_at": row["expires_at"],
            "is_current": (
                current_hash is not None and hmac.compare_digest(row["session_id"], current_hash)
            ),
        }
        for row in rows
    ]
    return jsonify({"sessions": items, "count": len(items)}), 200


@sessions_bp.route("/<session_ref>", methods=["DELETE"])
@api_auth
def revoke_session_by_ref(session_ref: str):
    db = _get_db()
    if db is None:
        return jsonify({"error": "database unavailable"}), 503

    ref = _normalize_session_ref(session_ref)
    if ref is None:
        return jsonify({"error": "session not found"}), 404

    user: dict[str, Any] = g.user
    privileged = _is_privileged(user)
    now = utc_now()
    current_hash = _current_session_hash()

    with db._connect() as conn:
        if privileged:
            matches = conn.execute(
                "SELECT session_id, username FROM sessions "
                "WHERE revoked_at IS NULL AND expires_at > ? AND session_id LIKE ?",
                (now, f"{ref}%"),
            ).fetchall()
        else:
            matches = conn.execute(
                "SELECT session_id, username FROM sessions "
                "WHERE revoked_at IS NULL AND expires_at > ? AND username = ? AND session_id LIKE ?",
                (now, user["username"], f"{ref}%"),
            ).fetchall()

        if not matches:
            return jsonify({"error": "session not found"}), 404
        if len(matches) > 1:
            return jsonify({"error": "ambiguous session reference"}), 409

        target = matches[0]
        target_hash: str = target["session_id"]
        target_username: str = target["username"]
        cur = conn.execute(
            "UPDATE sessions SET revoked_at = ? WHERE session_id = ? AND revoked_at IS NULL",
            (now, target_hash),
        )
        if cur.rowcount == 0:
            return jsonify({"error": "session not found"}), 404

    if current_hash is not None and hmac.compare_digest(target_hash, current_hash):
        session.clear()

    redacted = _redact_session_id(target_hash)
    db.audit(
        user.get("username"),
        user.get("role"),
        "session_revoke",
        f"target={target_username} ref={redacted}",
        client_ip(),
    )
    return jsonify({"revoked": True, "session_id": redacted, "username": target_username}), 200


@sessions_bp.route("/revoke-others", methods=["POST"])
@api_auth
def revoke_other_sessions():
    db = _get_db()
    if db is None:
        return jsonify({"error": "database unavailable"}), 503

    current_hash = _current_session_hash()
    if current_hash is None:
        return jsonify({"error": "active session cookie required to revoke other sessions"}), 400

    user: dict[str, Any] = g.user
    username: str = user["username"]
    now = utc_now()

    with db._connect() as conn:
        cur = conn.execute(
            "UPDATE sessions SET revoked_at = ? "
            "WHERE username = ? AND session_id != ? AND revoked_at IS NULL AND expires_at > ?",
            (now, username, current_hash, now),
        )
        revoked_count = cur.rowcount

    db.audit(
        username,
        user.get("role"),
        "session_revoke_others",
        f"revoked_count={revoked_count}",
        client_ip(),
    )
    return jsonify({"revoked_count": revoked_count}), 200


def register_sessions_routes(app: Flask, *, db: Database | None = None) -> Blueprint:
    """Register ``sessions_bp`` on ``app`` and optionally bind a ``Database`` instance."""
    if db is not None:
        app.extensions["sessions_db"] = db
        traffic_ext = app.extensions.get("traffic")
        if traffic_ext is None:
            app.extensions["traffic"] = {"system": SimpleNamespace(db=db)}
        elif isinstance(traffic_ext, dict) and "system" not in traffic_ext:
            traffic_ext["system"] = SimpleNamespace(db=db)

    if sessions_bp.name not in app.blueprints:
        app.register_blueprint(sessions_bp)

    return sessions_bp
