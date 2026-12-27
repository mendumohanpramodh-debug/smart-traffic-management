"""Authentication, authorisation, CSRF and rate limiting helpers.

Roles
-----
viewer   read-only dashboard and API
operator viewer + video upload + signal override
admin    everything, including user management and audit export
"""

from __future__ import annotations

import hmac
import os
import secrets
import threading
import time
from collections import deque
from collections.abc import Callable, Iterable
from functools import wraps

from flask import current_app, g, jsonify, redirect, request, session, url_for
from itsdangerous import BadSignature, URLSafeTimedSerializer
from werkzeug.security import check_password_hash, generate_password_hash

from core.db import utc_now

ROLE_ORDER = {"viewer": 1, "operator": 2, "admin": 3}


def hash_password(password: str) -> str:
    return generate_password_hash(password, method="pbkdf2:sha256:600000")


def verify_password(password_hash: str, password: str) -> bool:
    try:
        return check_password_hash(password_hash, password)
    except (ValueError, TypeError):
        return False


_DUMMY_PASSWORD_HASH = hash_password(secrets.token_urlsafe(32))


def role_allows(actual: str | None, required: str | None) -> bool:
    if required is None:
        return bool(actual)
    return ROLE_ORDER.get(actual or "", 0) >= ROLE_ORDER.get(required, 99)


class UserStore:
    """Users live in SQLite; a bootstrap admin is created from the environment."""

    def __init__(self, db, *, bootstrap_user: str, bootstrap_password: str):
        self.db = db
        self.bootstrap_user = bootstrap_user
        self.bootstrap_password = bootstrap_password
        self._seed()

    def _seed(self) -> None:
        if not self.bootstrap_user or not self.bootstrap_password:
            return
        if self.db.get_user(self.bootstrap_user) is None:
            self.db.create_user(
                self.bootstrap_user, hash_password(self.bootstrap_password), "admin"
            )

    def authenticate(self, username: str, password: str) -> dict | None:
        user = self.db.get_user(username)
        is_active_user = bool(user and user.get("active") and user.get("password_hash"))
        target_hash = user["password_hash"] if is_active_user else _DUMMY_PASSWORD_HASH
        ok = verify_password(target_hash, password)
        if not is_active_user or not ok:
            return None
        return {"username": user["username"], "role": user["role"]}

    def change_password(self, username: str, new_password: str) -> bool:
        user = self.db.get_user(username)
        if not user:
            return False
        now = utc_now()
        with self.db._connect() as conn:
            conn.execute(
                "UPDATE users SET password_hash=? WHERE username=?",
                (hash_password(new_password), username),
            )
            conn.execute(
                "UPDATE sessions SET revoked_at=? WHERE username=? AND revoked_at IS NULL",
                (now, username),
            )
        return True


class RateLimiter:
    """Small in-process sliding-window limiter.

    For multi-process deployments put a real limiter (nginx, Redis) in front;
    this still protects a single-node government pilot.
    """

    def __init__(
        self, *, sweep_interval: float = 60.0, max_entries: int = 10_000
    ) -> None:
        self._hits: dict[str, deque[float]] = {}
        self._expires: dict[str, float] = {}
        self._lock = threading.Lock()
        self._sweep_interval = float(sweep_interval)
        self._max_entries = max(1, int(max_entries))
        self._last_sweep: float | None = None

    def _sweep_expired_locked(self, now: float) -> None:
        expired = [k for k, expires_at in self._expires.items() if expires_at <= now]
        for k in expired:
            self._hits.pop(k, None)
            self._expires.pop(k, None)

    def allow(self, key: str, limit: int, window_seconds: int) -> bool:
        now = time.monotonic()
        with self._lock:
            if self._last_sweep is None:
                self._last_sweep = now
            elif now - self._last_sweep >= self._sweep_interval:
                self._sweep_expired_locked(now)
                self._last_sweep = now

            bucket = self._hits.get(key)
            if bucket is not None:
                cutoff = now - window_seconds
                while bucket and bucket[0] <= cutoff:
                    bucket.popleft()
                if not bucket:
                    del self._hits[key]
                    self._expires.pop(key, None)
                    bucket = None

            if bucket is not None and len(bucket) >= limit:
                return False

            if limit <= 0:
                return False

            if bucket is None:
                if len(self._hits) >= self._max_entries:
                    self._sweep_expired_locked(now)
                    self._last_sweep = now
                    while len(self._hits) >= self._max_entries and self._hits:
                        oldest_key = next(iter(self._hits))
                        del self._hits[oldest_key]
                        self._expires.pop(oldest_key, None)
                bucket = deque()
                self._hits[key] = bucket
            else:
                del self._hits[key]
                self._hits[key] = bucket

            bucket.append(now)
            self._expires[key] = now + window_seconds
            return True

    def reset(self, key: str) -> None:
        with self._lock:
            self._hits.pop(key, None)
            self._expires.pop(key, None)


def client_ip() -> str:
    # Do not trust X-Forwarded-For unless a reverse proxy is explicitly trusted.
    if os.environ.get("TRAFFIC_TRUST_PROXY") == "1":
        forwarded = request.headers.get("X-Forwarded-For", "")
        if forwarded:
            return forwarded.split(",")[0].strip()
    return request.remote_addr or "unknown"


def csrf_serializer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(current_app.config["SECRET_KEY"], salt="csrf")


def generate_csrf() -> str:
    token = session.get("csrf_token")
    if not token:
        token = secrets.token_urlsafe(32)
        session["csrf_token"] = token
    return csrf_serializer().dumps(token)


def validate_csrf(token: str | None) -> bool:
    expected = session.get("csrf_token")
    if not token or not expected:
        return False
    try:
        value = csrf_serializer().loads(token, max_age=60 * 60 * 12)
    except BadSignature:
        return False
    return hmac.compare_digest(value, expected)


def current_user() -> dict | None:
    if "user" not in g:
        sid = session.get("sid")
        if not sid:
            if "username" in session or "role" in session:
                session.clear()
            g.user = None
            return None
        traffic_ext = current_app.extensions.get("traffic")
        db = (
            traffic_ext["system"].db
            if traffic_ext and "system" in traffic_ext
            else None
        )
        row = db.get_active_session(sid) if db is not None else None
        if row is None:
            session.clear()
            g.user = None
        else:
            g.user = {"username": row["username"], "role": row["role"]}
    return g.user


def _wants_json() -> bool:
    return (
        request.path.startswith("/api/")
        or request.accept_mimetypes.best == "application/json"
        or request.is_json
    )


def login_required(roles: Iterable[str] | str | None = None):
    """Protect a route. ``roles`` may be a single role or an iterable."""
    required = None
    if isinstance(roles, str):
        required = roles
    elif roles:
        required = sorted(roles, key=lambda r: ROLE_ORDER.get(r, 99))[0]

    def decorator(view: Callable):
        @wraps(view)
        def wrapped(*args, **kwargs):
            user = current_user()
            if not user:
                if _wants_json():
                    return jsonify({"error": "authentication required"}), 401
                return redirect(url_for("login", next=request.path))
            if required and not role_allows(user.get("role"), required):
                if _wants_json():
                    return jsonify(
                        {"error": "insufficient role", "required": required}
                    ), 403
                return "Forbidden: insufficient role", 403
            return view(*args, **kwargs)

        return wrapped

    return decorator


def api_auth(view: Callable):
    """Allow either a logged-in session or a machine API key."""

    @wraps(view)
    def wrapped(*args, **kwargs):
        api_key = current_app.config.get("API_KEY") or ""
        supplied = request.headers.get("X-API-Key", "")
        if api_key and supplied and hmac.compare_digest(supplied, api_key):
            g.user = {"username": "api-client", "role": "operator"}
            return view(*args, **kwargs)
        user = current_user()
        if user:
            return view(*args, **kwargs)
        return jsonify({"error": "authentication required"}), 401

    return wrapped


def require_csrf(view: Callable):
    @wraps(view)
    def wrapped(*args, **kwargs):
        token = request.headers.get("X-CSRF-Token") or request.form.get("csrf_token")
        if not validate_csrf(token):
            return jsonify({"error": "invalid or missing CSRF token"}), 403
        return view(*args, **kwargs)

    return wrapped
