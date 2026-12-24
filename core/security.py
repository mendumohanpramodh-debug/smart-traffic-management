"""Authentication, authorisation, CSRF and rate limiting helpers.

Roles
-----
viewer   read-only dashboard and API
operator viewer + video upload + signal override
admin    everything, including user management and audit export
"""

from __future__ import annotations

import hmac
import ipaddress
import secrets
import threading
import time
from collections import deque
from functools import wraps
from typing import Callable, Iterable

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
            self.db.create_user(self.bootstrap_user, hash_password(self.bootstrap_password), "admin")

    def authenticate(self, username: str, password: str) -> dict | None:
        user = self.db.get_user(username)
        if not user or not user.get("active"):
            return None
        if not verify_password(user["password_hash"], password):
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

    def __init__(self, max_keys: int = 10_000, sweep_interval: float = 60.0) -> None:
        if max_keys <= 0:
            raise ValueError("max_keys must be positive")
        self._max_keys = max_keys
        self._sweep_interval = max(0.0, float(sweep_interval))
        self._lock = threading.Lock()
        self._hits: dict[str, deque[float]] = {}
        self._windows: dict[str, int] = {}
        self._last_sweep = time.monotonic()

    def _sweep_locked(self, now: float) -> None:
        expired_keys: list[str] = []
        for key, bucket in self._hits.items():
            window = self._windows.get(key, 0)
            cutoff = now - window
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            if not bucket:
                expired_keys.append(key)
        for key in expired_keys:
            self._hits.pop(key, None)
            self._windows.pop(key, None)
        self._last_sweep = now

    def sweep(self) -> None:
        with self._lock:
            self._sweep_locked(time.monotonic())

    def _prune_bucket_locked(self, key: str, now: float, window_seconds: int) -> deque[float] | None:
        bucket = self._hits.get(key)
        if bucket is None:
            return None
        cutoff = now - window_seconds
        while bucket and bucket[0] <= cutoff:
            bucket.popleft()
        if not bucket:
            self._hits.pop(key, None)
            self._windows.pop(key, None)
            return None
        return bucket

    def _ensure_bucket_locked(self, key: str, now: float, bucket: deque[float] | None) -> deque[float]:
        if bucket is None:
            if len(self._hits) >= self._max_keys:
                self._sweep_locked(now)
            while len(self._hits) >= self._max_keys:
                oldest_key = next(iter(self._hits))
                self._hits.pop(oldest_key, None)
                self._windows.pop(oldest_key, None)
            bucket = deque()
            self._hits[key] = bucket
        else:
            # Refresh insertion order so eviction removes the least-recently active key.
            self._hits[key] = self._hits.pop(key)
        return bucket

    def is_allowed(self, key: str, limit: int, window_seconds: int) -> bool:
        with self._lock:
            now = time.monotonic()
            bucket = self._prune_bucket_locked(key, now, window_seconds)
            if limit <= 0:
                return False
            count = len(bucket) if bucket is not None else 0
            return count < limit

    def record(self, key: str, window_seconds: int) -> int:
        with self._lock:
            now = time.monotonic()
            if now - self._last_sweep >= self._sweep_interval:
                self._sweep_locked(now)
            bucket = self._prune_bucket_locked(key, now, window_seconds)
            bucket = self._ensure_bucket_locked(key, now, bucket)
            bucket.append(now)
            self._windows[key] = window_seconds
            return len(bucket)

    def allow(self, key: str, limit: int, window_seconds: int) -> bool:
        with self._lock:
            now = time.monotonic()
            if now - self._last_sweep >= self._sweep_interval:
                self._sweep_locked(now)

            bucket = self._prune_bucket_locked(key, now, window_seconds)
            if limit <= 0:
                return False

            if bucket is not None and len(bucket) >= limit:
                self._windows[key] = window_seconds
                return False

            bucket = self._ensure_bucket_locked(key, now, bucket)
            bucket.append(now)
            self._windows[key] = window_seconds
            return True

    def reset(self, key: str) -> None:
        with self._lock:
            self._hits.pop(key, None)
            self._windows.pop(key, None)


def client_ip() -> str:
    addr = (request.remote_addr or "").strip()
    if not addr:
        return "unknown"
    try:
        return str(ipaddress.ip_address(addr))
    except ValueError:
        return "unknown"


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
        db = traffic_ext["system"].db if traffic_ext and "system" in traffic_ext else None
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
                    return jsonify({"error": "insufficient role", "required": required}), 403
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
