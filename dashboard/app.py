"""Flask dashboard and JSON API.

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

import csv
import io
import json
import logging
import os
import secrets
import sys
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote, urlsplit

# Support both `python dashboard/app.py` and `gunicorn wsgi:app`.
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from flask import (
    Flask,
    Response,
    abort,
    current_app,
    g,
    jsonify,
    redirect,
    render_template,
    request,
    send_file,
    session,
    url_for,
)
from werkzeug.utils import secure_filename

from core.alerts import (
    ALERT_EVENT_LABELS,
    ALERT_EVENTS,
    AlertDispatcher,
    WebhookURLError,
    serialize_webhook_rule,
    validate_webhook_url,
)
from core.config import load_config, project_path, redact
from core.db import VALID_VIOLATION_STATUSES, Database, utc_now
from core.logging_setup import setup_logging
from core.security import (
    RateLimiter,
    UserStore,
    api_auth,
    client_ip,
    current_user,
    generate_csrf,
    login_required,
    require_csrf,
    validate_csrf,
)
from dashboard.jobs import JobManager, JobQueueFullError
from dashboard.worker import LiveWorker
from main import SmartTrafficManagementSystem

logger = logging.getLogger("traffic.web")

ALLOWED_VIDEO = {".mp4", ".avi", ".mov", ".mkv", ".webm"}
VERSION = "2.0.0"
HISTORY_PRESETS: dict[str, tuple[int, int]] = {
    "1h": (3600, 60),
    "6h": (6 * 3600, 300),
    "24h": (24 * 3600, 900),
    "7d": (7 * 86400, 3600),
}
MAX_CUSTOM_RANGE_SECONDS = 366 * 86400
MAX_EXPORT_ROWS = 100_000


def _parse_utc_timestamp(raw: str) -> datetime:
    text = raw.strip()
    if not text or ("T" not in text and " " not in text):
        raise ValueError("invalid ISO-8601 UTC timestamp")
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _bucket_for_span(span_seconds: float) -> int:
    if span_seconds <= 3600:
        return 60
    if span_seconds <= 6 * 3600:
        return 300
    if span_seconds <= 24 * 3600:
        return 900
    if span_seconds <= 7 * 86400:
        return 3600
    if span_seconds <= 30 * 86400:
        return 21600
    return 86400


def _parse_time_range(args, *, default_range: str = "24h") -> tuple[str, str, str, int]:
    start_raw = args.get("start")
    end_raw = args.get("end")
    if start_raw is not None or end_raw is not None:
        if not (start_raw and start_raw.strip()) or not (end_raw and end_raw.strip()):
            raise ValueError("both start and end UTC timestamps are required for custom ranges")
        try:
            start_dt = _parse_utc_timestamp(start_raw)
            end_dt = _parse_utc_timestamp(end_raw)
        except ValueError as exc:
            raise ValueError("invalid ISO-8601 UTC timestamp for start or end") from exc
        if start_dt >= end_dt:
            raise ValueError("start timestamp must be earlier than end timestamp")
        span = (end_dt - start_dt).total_seconds()
        if span > MAX_CUSTOM_RANGE_SECONDS:
            raise ValueError("custom time range cannot exceed 366 days")
        return (
            "custom",
            start_dt.isoformat(timespec="seconds"),
            end_dt.isoformat(timespec="seconds"),
            _bucket_for_span(span),
        )

    range_key = args.get("range") if "range" in args else default_range
    if range_key not in HISTORY_PRESETS:
        raise ValueError(f"invalid range {range_key!r}; expected one of: 1h, 6h, 24h, 7d")
    span_seconds, bucket_seconds = HISTORY_PRESETS[range_key]
    end_dt = datetime.now(timezone.utc)
    start_dt = end_dt - timedelta(seconds=span_seconds)
    return (
        range_key,
        start_dt.isoformat(timespec="seconds"),
        end_dt.isoformat(timespec="seconds"),
        bucket_seconds,
    )


def _csv_safe(value) -> str:
    if value is None:
        return ""
    text = str(value)
    if text and (text[0] in ("=", "+", "-", "@", "\t", "\r") or text.lstrip(" \t\r\n")[:1] in ("=", "+", "-", "@")):
        return "'" + text
    return text


def _export_filename(prefix: str, range_label: str, ext: str) -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"{prefix}-{range_label}-{stamp}.{ext}"


def _safe_next(target: str | None) -> str | None:
    if not target or target != target.strip():
        return None
    if "\\" in target or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in target):
        return None
    if not target.startswith("/") or target.startswith("//"):
        return None
    parsed = urlsplit(target)
    if parsed.scheme or parsed.netloc:
        return None
    if not parsed.path.startswith("/") or parsed.path.startswith("//"):
        return None
    return target


def _ext(filename: str) -> str:
    return Path(filename).suffix.lower()


_CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")
_VIOLATION_FILTER_KEYS = ("type", "lane", "status", "from", "to", "min_confidence", "limit", "offset")


def _neutralize_csv_cell(value) -> str:
    if value is None:
        return ""
    text = str(value)
    if not text:
        return ""
    if text[0] in _CSV_FORMULA_PREFIXES or text.lstrip(" \t\r\n").startswith(("=", "+", "-", "@")):
        return "'" + text
    return text


def _parse_iso_bound(raw: str, *, end_of_day: bool = False) -> str:
    cleaned = raw.strip()
    if len(cleaned) == 10 and cleaned[4] == "-" and cleaned[7] == "-":
        dt = datetime.strptime(cleaned, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        if end_of_day:
            dt = dt.replace(hour=23, minute=59, second=59)
        return dt.isoformat(timespec="seconds")
    dt = datetime.fromisoformat(cleaned.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt.isoformat(timespec="seconds")


def _parse_violation_filters(args, *, include_pagination: bool = True) -> tuple[dict, str | None]:
    violation_type = (args.get("type") or "").strip() or None
    lane_id = (args.get("lane") or "").strip() or None
    status = (args.get("status") or "").strip().lower() or None
    if status is not None and status not in VALID_VIOLATION_STATUSES:
        return {}, f"invalid status {status!r}; expected one of {', '.join(VALID_VIOLATION_STATUSES)}"

    date_from = None
    raw_from = (args.get("from") or "").strip()
    if raw_from:
        try:
            date_from = _parse_iso_bound(raw_from, end_of_day=False)
        except ValueError:
            return {}, "invalid 'from' date/time parameter"

    date_to = None
    raw_to = (args.get("to") or "").strip()
    if raw_to:
        try:
            date_to = _parse_iso_bound(raw_to, end_of_day=True)
        except ValueError:
            return {}, "invalid 'to' date/time parameter"

    min_confidence = None
    raw_conf = (args.get("min_confidence") or "").strip()
    if raw_conf:
        try:
            min_confidence = float(raw_conf)
        except ValueError:
            return {}, "min_confidence must be a number"
        if not (0.0 <= min_confidence <= 1.0):
            return {}, "min_confidence must be between 0 and 1"

    parsed: dict = {
        "violation_type": violation_type,
        "lane_id": lane_id,
        "status": status,
        "date_from": date_from,
        "date_to": date_to,
        "min_confidence": min_confidence,
    }

    if include_pagination:
        raw_limit = (args.get("limit") or "").strip()
        if raw_limit:
            try:
                limit = int(raw_limit)
            except ValueError:
                return {}, "limit must be an integer"
            limit = max(1, min(limit, 200))
        else:
            limit = 25

        raw_offset = (args.get("offset") or "").strip()
        if raw_offset:
            try:
                offset = int(raw_offset)
            except ValueError:
                return {}, "offset must be an integer"
            offset = max(0, offset)
        else:
            offset = 0

        parsed["limit"] = limit
        parsed["offset"] = offset

    return parsed, None


def _decorate_violation(row: dict) -> dict:
    item = dict(row)
    item["snapshot_url"] = f"/api/violations/{item['id']}/snapshot" if item.get("snapshot") else None
    return item


def _resolve_violation_snapshot(system, raw_snapshot: str | None) -> Path | None:
    if not raw_snapshot or not isinstance(raw_snapshot, str):
        return None
    snapshot_root = Path(
        getattr(getattr(system, "violation_detector", None), "snapshot_dir", project_path("data/violations"))
    ).resolve()
    raw_path = Path(raw_snapshot)
    candidates = [raw_path] if raw_path.is_absolute() else [snapshot_root / raw_path, project_path(raw_path)]
    for candidate in candidates:
        try:
            target = candidate.resolve()
        except OSError:
            continue
        if snapshot_root in target.parents and target.is_file():
            return target
    return None


def _format_filter_summary(filters: dict) -> str:
    parts = [
        f"{k}={v}"
        for k, v in (
            ("type", filters.get("violation_type")),
            ("lane", filters.get("lane_id")),
            ("status", filters.get("status")),
            ("from", filters.get("date_from")),
            ("to", filters.get("date_to")),
            ("min_confidence", filters.get("min_confidence")),
        )
        if v is not None
    ]
    return " ".join(parts) if parts else "none"


def _cleanup_output_dir(
    output_dir: Path,
    uploads_cfg: dict,
    *,
    max_age_seconds: float | None = None,
    keep: set[Path] | None = None,
) -> int:
    """Enforce TTL, max file count, and max directory size on annotated outputs."""
    if not output_dir.exists():
        return 0
    keep_resolved = {p.resolve() for p in (keep or set())}
    now = time.time()
    if max_age_seconds is None:
        retention_hours = float(uploads_cfg.get("output_retention_hours", 24) or 0)
        ttl_seconds = retention_hours * 3600.0 if retention_hours > 0 else 0.0
    else:
        ttl_seconds = max(0.0, float(max_age_seconds))

    max_files = int(uploads_cfg.get("max_output_files", 50) or 0)
    max_bytes = int(float(uploads_cfg.get("max_output_mb", 500) or 0) * 1024 * 1024)

    entries: list[tuple[Path, float, int]] = []
    for entry in output_dir.iterdir():
        if entry.name.startswith(".") or not entry.is_file():
            continue
        try:
            st = entry.stat()
        except OSError:
            continue
        entries.append((entry, st.st_mtime, st.st_size))

    removed = 0
    remaining: list[tuple[Path, float, int]] = []
    for path, mtime, size in entries:
        resolved = path.resolve()
        if ttl_seconds > 0 and resolved not in keep_resolved and (now - mtime) > ttl_seconds:
            try:
                path.unlink(missing_ok=True)
                removed += 1
                continue
            except OSError:
                pass
        remaining.append((path, mtime, size))

    # Oldest files first for count and size caps.
    remaining.sort(key=lambda item: item[1])

    if max_files > 0 and len(remaining) > max_files:
        kept: list[tuple[Path, float, int]] = []
        excess = len(remaining) - max_files
        for path, mtime, size in remaining:
            if excess > 0 and path.resolve() not in keep_resolved:
                try:
                    path.unlink(missing_ok=True)
                    removed += 1
                    excess -= 1
                    continue
                except OSError:
                    pass
            kept.append((path, mtime, size))
        remaining = kept

    if max_bytes > 0:
        total_bytes = sum(size for _, _, size in remaining)
        if total_bytes > max_bytes:
            for path, _, size in remaining:
                if total_bytes <= max_bytes:
                    break
                if path.resolve() in keep_resolved:
                    continue
                try:
                    path.unlink(missing_ok=True)
                    removed += 1
                    total_bytes -= size
                except OSError:
                    pass

    return removed


def _cleanup_stale_files(directory: Path, max_age_seconds: float) -> int:
    """Remove regular non-hidden files older than max_age_seconds."""
    if not directory.exists() or max_age_seconds <= 0:
        return 0
    now = time.time()
    removed = 0
    for entry in directory.iterdir():
        if entry.name.startswith(".") or not entry.is_file():
            continue
        try:
            if (now - entry.stat().st_mtime) > max_age_seconds:
                entry.unlink(missing_ok=True)
                removed += 1
        except OSError:
            continue
    return removed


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

    # ------------------------------------------------------------------
    def ctx():
        return {
            "user": current_user(),
            "csrf_token": generate_csrf(),
            "app_name": "Smart Traffic Management",
            "version": VERSION,
            "detector": system.density_detector.model_info(),
        }

    app.context_processor(lambda: ctx())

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

    # ------------------------------------------------------------------
    @app.route("/login", methods=["GET", "POST"])
    def login():
        next_url = _safe_next(request.args.get("next"))
        if request.method == "POST":
            ip = client_ip()
            if not limiter.allow(
                f"login:{ip}",
                int(config.get("security", {}).get("max_login_attempts", 5)),
                int(config.get("security", {}).get("login_window_seconds", 300)),
            ):
                logger.warning("login rate limit hit for %s", ip)
                return render_template("login.html", error="Too many attempts. Try again later.", next_url=next_url), 429
            if not validate_csrf(request.form.get("csrf_token")):
                return render_template("login.html", error="Session expired. Try again.", next_url=next_url), 403
            username = (request.form.get("username") or "").strip()
            password = request.form.get("password") or ""
            user = users.authenticate(username, password)
            if not user:
                system.db.audit(username or "unknown", None, "login_failed", "", ip)
                return render_template("login.html", error="Invalid username or password.", next_url=next_url), 401
            old_sid = session.get("sid")
            if old_sid:
                system.db.revoke_session(old_sid)
            system.db.purge_expired_sessions()
            sid = system.db.create_session(user["username"], current_app.config["PERMANENT_SESSION_LIFETIME"])
            session.clear()
            session["sid"] = sid
            session.permanent = True
            generate_csrf()
            g.pop("user", None)
            limiter.reset(f"login:{ip}")
            system.db.audit(user["username"], user["role"], "login", "", ip)
            return redirect(next_url or url_for("index"))
        return render_template("login.html", error=None, next_url=next_url)

    @app.post("/account/password")
    @login_required()
    @require_csrf
    def account_password():
        user = current_user()
        current_password = request.form.get("current_password") or ""
        new_password = request.form.get("new_password") or ""
        confirm = request.form.get("confirm_password") or ""
        if not users.authenticate(user["username"], current_password):
            return redirect(url_for("index", password="wrong"))
        if len(new_password) < 10 or new_password != confirm:
            return redirect(url_for("index", password="invalid"))
        users.change_password(user["username"], new_password)
        new_sid = system.db.create_session(user["username"], current_app.config["PERMANENT_SESSION_LIFETIME"])
        session.clear()
        session["sid"] = new_sid
        session.permanent = True
        generate_csrf()
        g.user = {"username": user["username"], "role": user["role"]}
        system.db.audit(user["username"], user["role"], "password_change", "", client_ip())
        return redirect(url_for("index", password="changed"))

    @app.post("/logout")
    @login_required()
    @require_csrf
    def logout():
        user = current_user()
        sid = session.get("sid")
        if sid:
            system.db.revoke_session(sid)
        system.db.audit(user["username"], user["role"], "logout", "", client_ip())
        session.clear()
        g.user = None
        return redirect(url_for("login"))

    # ------------------------------------------------------------------
    @app.route("/")
    @login_required("viewer")
    def index():
        return render_template(
            "index.html",
            config=redact(config),
            lanes=list(system.signal_controller.lanes),
            worker=worker.status(),
        )

    def _stream(release_slot):
        boundary = "frame"
        last_seq = 0
        try:
            while True:
                seq, jpeg = system.wait_for_frame(last_seq, timeout=1.0)
                if seq != last_seq:
                    last_seq = seq
                    if jpeg:
                        yield (
                            b"--"
                            + boundary.encode()
                            + b"\r\nContent-Type: image/jpeg\r\n\r\n"
                            + jpeg
                            + b"\r\n"
                        )
        finally:
            release_slot()

    @app.route("/stream")
    @login_required("viewer")
    def stream():
        if not stream_semaphore.acquire(blocking=False):
            return Response(
                "Too many active streams\n",
                status=503,
                mimetype="text/plain",
                headers={"Retry-After": "5"},
            )
        released = False
        release_lock = threading.Lock()

        def _release_slot() -> None:
            nonlocal released
            with release_lock:
                if not released:
                    released = True
                    stream_semaphore.release()

        try:
            response = Response(
                _stream(_release_slot),
                mimetype="multipart/x-mixed-replace; boundary=frame",
            )
            response.call_on_close(_release_slot)
            return response
        except Exception:
            _release_slot()
            raise

    @app.route("/snapshot.jpg")
    @login_required("viewer")
    def snapshot():
        jpeg = system.latest_frame_jpeg
        if not jpeg:
            abort(404)
        return Response(jpeg, mimetype="image/jpeg")

    # ------------------------------------------------------------------
    @app.route("/healthz")
    def healthz():
        return jsonify({"status": "ok", "version": VERSION})

    @app.route("/readyz")
    def readyz():
        detector_ok = system.density_detector.available
        worker_ok = worker.running or not worker_enabled
        db_ok = system.db.ping()
        ready = detector_ok and worker_ok and db_ok
        return (
            jsonify(
                {
                    "status": "ready" if ready else "not_ready",
                    "detector": detector_ok,
                    "worker": worker_ok,
                    "database": db_ok,
                }
            ),
            200 if ready else 503,
        )

    @app.route("/metrics")
    @api_auth
    def metrics():
        stats = system.stats()
        worker_status = worker.status()
        summary = system.db.summary()
        lines = [
            "# HELP traffic_vehicles_current Vehicles in the current frame",
            "# TYPE traffic_vehicles_current gauge",
            f"traffic_vehicles_current {stats.get('current_vehicles', 0)}",
            "# HELP traffic_vehicles_unique Unique tracked vehicles since start",
            "# TYPE traffic_vehicles_unique counter",
            f"traffic_vehicles_unique {stats.get('unique_vehicles', 0)}",
            "# HELP traffic_violations_total Violations since start",
            "# TYPE traffic_violations_total counter",
            f"traffic_violations_total {stats.get('total_violations', 0)}",
            "# HELP traffic_signal_changes_total Signal phase changes since start",
            "# TYPE traffic_signal_changes_total counter",
            f"traffic_signal_changes_total {stats.get('signal_changes', 0)}",
            "# HELP traffic_fps Processing throughput",
            "# TYPE traffic_fps gauge",
            f"traffic_fps {stats.get('fps', 0)}",
            "# HELP traffic_worker_up Live worker state",
            "# TYPE traffic_worker_up gauge",
            f"traffic_worker_up {1 if worker_status.get('running') else 0}",
            "# HELP traffic_violations_24h Violations recorded in the last 24h",
            "# TYPE traffic_violations_24h gauge",
            f"traffic_violations_24h {summary.get('violations', 0)}",
            "# HELP traffic_uptime_seconds Dashboard uptime",
            "# TYPE traffic_uptime_seconds gauge",
            f"traffic_uptime_seconds {round(time.time() - app.extensions['traffic']['started_at'], 1)}",
        ]
        return Response("\n".join(lines) + "\n", mimetype="text/plain; version=0.0.4")

    # ------------------------------------------------------------------
    @app.route("/api/status")
    @api_auth
    def api_status():
        return jsonify(
            {
                "status": "running" if worker.running else "idle",
                "version": VERSION,
                "worker": worker.status(),
                "detector": system.density_detector.model_info(),
                "signals": system.signal_controller.get_signal_status(),
                "stats": system.stats(),
            }
        )

    def _is_compact() -> bool:
        return request.args.get("compact", "").strip().lower() in ("1", "true", "yes")

    def _is_download() -> bool:
        return request.args.get("download", "").strip().lower() in ("1", "true", "yes")

    def _parse_limit(raw_limit: str | None, *, default: int, max_value: int) -> int:
        if raw_limit is None or raw_limit == "":
            return default
        try:
            value = int(raw_limit)
        except (TypeError, ValueError) as exc:
            raise ValueError("limit must be an integer") from exc
        if value < 1:
            raise ValueError("limit must be at least 1")
        return min(value, max_value)

    @app.route("/api/stats")
    @api_auth
    def api_stats():
        results = system.snapshot()
        density = results.get("density", {})
        stats = system.stats()
        signals = results.get("signals", system.signal_controller.get_signal_status())
        db_info = (
            system.db.event_counts(24)
            if _is_compact()
            else system.db.summary()
        )
        return jsonify(
            {
                "vehicles_current_frame": density.get("total_vehicles", 0),
                "vehicles_total": stats.get("unique_vehicles", 0),
                "vehicles_detected_total": stats.get("total_vehicles_detected", 0),
                "lane_counts": density.get("lane_counts", {}),
                "density_levels": density.get("density_levels", {}),
                "signal": signals.get("signals", {}),
                "phase": signals.get("phase"),
                "green_lane": signals.get("green_lane"),
                "emergency": signals.get("emergency", False),
                "fps": stats.get("fps", 0),
                "violations": stats.get("total_violations", 0),
                "signal_changes": stats.get("signal_changes", 0),
                "detector": system.density_detector.model_info(),
                "worker": worker.status(),
                "db": db_info,
                "updated_at": results.get("timestamp"),
            }
        )

    @app.route("/api/violations")
    @api_auth
    def api_violations():
        has_query_params = any((request.args.get(k) or "").strip() != "" for k in _VIOLATION_FILTER_KEYS)
        if _is_compact() and not has_query_params:
            recent = [_decorate_violation(r) for r in system.db.recent_violations(25)]
            return jsonify({"recent": recent})

        filters, error = _parse_violation_filters(request.args, include_pagination=True)
        if error:
            return jsonify({"error": error}), 400

        rows, total = system.db.query_violations(**filters)
        recent = [_decorate_violation(r) for r in rows]
        if _is_compact():
            return jsonify(
                {
                    "recent": recent,
                    "total": total,
                    "limit": filters["limit"],
                    "offset": filters["offset"],
                }
            )
        results = system.snapshot()
        violations = results.get("violations", {})
        emergencies = results.get("emergencies", {})
        return jsonify(
            {
                "helmet": len(violations.get("helmet_violations", [])),
                "red_light": len(violations.get("red_light_violations", [])),
                "footpath": len(violations.get("footpath_violations", [])),
                "emergency": 1 if emergencies.get("emergency_vehicles") else 0,
                "emergency_status": emergencies.get("_status", "active"),
                "current": violations,
                "recent": recent,
                "total": total,
                "limit": filters["limit"],
                "offset": filters["offset"],
                "totals": system.db.summary(),
            }
        )

    @app.route("/api/violations/<int:violation_id>/snapshot")
    @api_auth
    def api_violation_snapshot(violation_id: int):
        violation = system.db.get_violation(violation_id)
        if not violation:
            abort(404)
        target = _resolve_violation_snapshot(system, violation.get("snapshot"))
        if target is None:
            abort(404)
        return send_file(target, mimetype="image/jpeg", as_attachment=False)

    @app.route("/api/violations/<int:violation_id>/review", methods=["PATCH"])
    @login_required("operator")
    @require_csrf
    def api_violation_review(violation_id: int):
        payload = request.get_json(silent=True)
        if payload is None:
            payload = request.form
        status = (payload.get("status") or "").strip().lower()
        if status not in VALID_VIOLATION_STATUSES:
            return jsonify({"error": f"status must be one of {', '.join(VALID_VIOLATION_STATUSES)}"}), 400
        notes = None
        if "notes" in payload:
            raw_notes = payload.get("notes")
            if raw_notes is not None and not isinstance(raw_notes, str):
                return jsonify({"error": "notes must be a string"}), 400
            notes = (raw_notes or "")[:1000]

        user = current_user()
        updated = system.db.review_violation(
            violation_id,
            status=status,
            reviewed_by=user["username"],
            notes=notes,
        )
        if updated is None:
            return jsonify({"error": "violation not found"}), 404
        detail = f"ids=[{violation_id}] status={status}"
        if notes and notes.strip():
            detail += f" notes={notes.strip()[:120]}"
        system.db.audit(user["username"], user["role"], "violation_review", detail, client_ip())
        return jsonify({"status": "ok", "violation": _decorate_violation(updated)})

    @app.route("/api/violations/bulk-review", methods=["POST"])
    @login_required("operator")
    @require_csrf
    def api_violations_bulk_review():
        payload = request.get_json(silent=True) or {}
        if not isinstance(payload, dict):
            return jsonify({"error": "JSON object payload required"}), 400
        raw_ids = payload.get("ids")
        if not isinstance(raw_ids, list) or not raw_ids or len(raw_ids) > 200:
            return jsonify({"error": "ids must be a non-empty list of up to 200 violation IDs"}), 400
        ids: list[int] = []
        for item in raw_ids:
            if isinstance(item, bool):
                return jsonify({"error": "ids must contain integers"}), 400
            try:
                vid = int(item)
            except (TypeError, ValueError):
                return jsonify({"error": "ids must contain integers"}), 400
            if vid <= 0:
                return jsonify({"error": "ids must be positive integers"}), 400
            ids.append(vid)

        status = (payload.get("status") or "").strip().lower()
        if status not in VALID_VIOLATION_STATUSES:
            return jsonify({"error": f"status must be one of {', '.join(VALID_VIOLATION_STATUSES)}"}), 400
        notes = None
        if "notes" in payload:
            raw_notes = payload.get("notes")
            if raw_notes is not None and not isinstance(raw_notes, str):
                return jsonify({"error": "notes must be a string"}), 400
            notes = (raw_notes or "")[:1000]

        user = current_user()
        updated_ids = system.db.bulk_review_violations(
            ids,
            status=status,
            reviewed_by=user["username"],
            notes=notes,
        )
        detail = f"ids={updated_ids} status={status} count={len(updated_ids)}"
        if notes and notes.strip():
            detail += f" notes={notes.strip()[:120]}"
        system.db.audit(user["username"], user["role"], "violation_bulk_review", detail, client_ip())
        return jsonify(
            {
                "status": "ok",
                "updated": len(updated_ids),
                "ids": updated_ids,
                "review_status": status,
            }
        )

    @app.route("/api/violations/export.csv")
    @api_auth
    def api_violations_export_csv():
        filters, error = _parse_violation_filters(request.args, include_pagination=False)
        if error:
            return jsonify({"error": error}), 400
        rows, total = system.db.query_violations(**filters, limit=None, offset=0)
        user = current_user() or getattr(g, "user", None) or {"username": "unknown", "role": None}
        system.db.audit(
            user["username"],
            user.get("role"),
            "violation_export",
            f"format=csv count={total} filters={_format_filter_summary(filters)}",
            client_ip(),
        )
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        columns = (
            "id",
            "ts",
            "camera_id",
            "lane_id",
            "type",
            "vehicle_class",
            "confidence",
            "status",
            "reviewed_by",
            "reviewed_at",
            "notes",
            "snapshot",
        )
        text_columns = {"camera_id", "lane_id", "type", "vehicle_class", "status", "reviewed_by", "notes", "snapshot"}

        def generate():
            buf = io.StringIO()
            writer = csv.writer(buf)
            writer.writerow(columns)
            yield buf.getvalue()
            buf.seek(0)
            buf.truncate(0)
            for row in rows:
                writer.writerow(
                    [
                        _neutralize_csv_cell(row.get(col)) if col in text_columns else ("" if row.get(col) is None else row.get(col))
                        for col in columns
                    ]
                )
                yield buf.getvalue()
                buf.seek(0)
                buf.truncate(0)

        return Response(
            generate(),
            mimetype="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="violations_{stamp}.csv"'},
        )

    @app.route("/api/violations/export.json")
    @api_auth
    def api_violations_export_json():
        filters, error = _parse_violation_filters(request.args, include_pagination=False)
        if error:
            return jsonify({"error": error}), 400
        rows, total = system.db.query_violations(**filters, limit=None, offset=0)
        user = current_user() or getattr(g, "user", None) or {"username": "unknown", "role": None}
        system.db.audit(
            user["username"],
            user.get("role"),
            "violation_export",
            f"format=json count={total} filters={_format_filter_summary(filters)}",
            client_ip(),
        )
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        payload = {
            "exported_at": utc_now(),
            "total": total,
            "filters": {
                "type": filters.get("violation_type"),
                "lane": filters.get("lane_id"),
                "status": filters.get("status"),
                "from": filters.get("date_from"),
                "to": filters.get("date_to"),
                "min_confidence": filters.get("min_confidence"),
            },
            "violations": [_decorate_violation(r) for r in rows],
        }
        return Response(
            json.dumps(payload, indent=2),
            mimetype="application/json; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="violations_{stamp}.json"'},
        )

    @app.route("/api/signals")
    @api_auth
    def api_signals():
        has_range_filter = any(k in request.args for k in ("range", "start", "end"))
        try:
            limit = _parse_limit(
                request.args.get("limit"),
                default=50 if has_range_filter else 25,
                max_value=500,
            )
            if has_range_filter:
                range_label, start_iso, end_iso, _ = _parse_time_range(request.args)
            else:
                range_label = "recent"
                start_iso = end_iso = None
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400

        if has_range_filter and start_iso is not None and end_iso is not None:
            recent, total = system.db.signal_events_in_range(start_iso, end_iso, limit=limit)
            payload = {
                "signals": system.signal_controller.get_signal_status(),
                "recent": recent,
                "range": range_label,
                "start": start_iso,
                "end": end_iso,
                "total": total,
            }
        else:
            payload = {
                "signals": system.signal_controller.get_signal_status(),
                "recent": system.db.recent_signals(limit),
            }

        response = jsonify(payload)
        if _is_download():
            filename = _export_filename("signal-events", range_label, "json")
            response.headers["Content-Disposition"] = f'attachment; filename="{filename}"'
        return response

    @app.route("/api/metrics/history")
    @api_auth
    def api_metrics_history():
        try:
            range_label, start_iso, end_iso, bucket_seconds = _parse_time_range(request.args)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400

        history = system.db.lane_metrics_history(
            start_iso,
            end_iso,
            bucket_seconds,
            lanes=list(system.signal_controller.lanes),
        )
        payload = {
            "range": range_label,
            "start": start_iso,
            "end": end_iso,
            "bucket_seconds": bucket_seconds,
            **history,
        }
        response = jsonify(payload)
        if _is_download():
            filename = _export_filename("lane-metrics", range_label, "json")
            response.headers["Content-Disposition"] = f'attachment; filename="{filename}"'
        return response

    @app.route("/api/metrics/export.csv")
    @api_auth
    def api_metrics_export_csv():
        try:
            range_label, start_iso, end_iso, _ = _parse_time_range(request.args)
            max_rows = _parse_limit(request.args.get("limit"), default=MAX_EXPORT_ROWS, max_value=MAX_EXPORT_ROWS)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400

        filename = _export_filename("lane-metrics", range_label, "csv")

        def generate():
            buf = io.StringIO()
            writer = csv.writer(buf)
            writer.writerow(["ts", "lane_id", "vehicle_count", "density_level"])
            yield buf.getvalue()
            buf.seek(0)
            buf.truncate(0)
            for ts, lane_id, vehicle_count, density_level in system.db.iter_lane_metrics(
                start_iso, end_iso, max_rows=max_rows
            ):
                writer.writerow(
                    [
                        _csv_safe(ts),
                        _csv_safe(lane_id),
                        "" if vehicle_count is None else vehicle_count,
                        _csv_safe(density_level),
                    ]
                )
                yield buf.getvalue()
                buf.seek(0)
                buf.truncate(0)

        return Response(
            generate(),
            mimetype="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    @app.route("/api/signals/export.csv")
    @api_auth
    def api_signals_export_csv():
        try:
            range_label, start_iso, end_iso, _ = _parse_time_range(request.args)
            max_rows = _parse_limit(request.args.get("limit"), default=MAX_EXPORT_ROWS, max_value=MAX_EXPORT_ROWS)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400

        filename = _export_filename("signal-events", range_label, "csv")

        def generate():
            buf = io.StringIO()
            writer = csv.writer(buf)
            writer.writerow(["ts", "lane_id", "previous_state", "new_state", "reason", "duration"])
            yield buf.getvalue()
            buf.seek(0)
            buf.truncate(0)
            for ts, lane_id, previous_state, new_state, reason, duration in system.db.iter_signal_events(
                start_iso, end_iso, max_rows=max_rows
            ):
                writer.writerow(
                    [
                        _csv_safe(ts),
                        _csv_safe(lane_id),
                        _csv_safe(previous_state),
                        _csv_safe(new_state),
                        _csv_safe(reason),
                        "" if duration is None else duration,
                    ]
                )
                yield buf.getvalue()
                buf.seek(0)
                buf.truncate(0)

        return Response(
            generate(),
            mimetype="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    @app.route("/api/audit")
    @login_required("admin")
    def api_audit():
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

    @app.route("/api/users", methods=["GET"])
    @login_required("admin")
    def api_users():
        return jsonify({"users": system.db.list_users()})

    @app.route("/api/users", methods=["POST"])
    @login_required("admin")
    @require_csrf
    def api_users_create():
        payload = request.get_json(silent=True) or request.form
        username = (payload.get("username") or "").strip()
        password = payload.get("password") or ""
        role = payload.get("role") or "viewer"
        if not username or len(password) < 10 or role not in ("viewer", "operator", "admin"):
            return jsonify({"error": "username, password (>=10 chars) and valid role are required"}), 400
        if system.db.get_user(username):
            return jsonify({"error": "user already exists"}), 409
        from core.security import hash_password

        system.db.create_user(username, hash_password(password), role)
        system.db.audit(current_user()["username"], current_user()["role"], "user_create", f"{username}:{role}", client_ip())
        return jsonify({"status": "created", "username": username, "role": role}), 201

    @app.route("/api/override", methods=["POST"])
    @login_required("operator")
    @require_csrf
    def api_override():
        payload = request.get_json(silent=True) or request.form
        lane = payload.get("lane")
        try:
            duration = float(payload.get("duration", 30))
        except (TypeError, ValueError):
            return jsonify({"error": "duration must be a number"}), 400
        if lane not in system.signal_controller.lanes:
            return jsonify({"error": f"unknown lane {lane!r}", "lanes": system.signal_controller.lanes}), 400
        duration = max(5.0, min(duration, 300.0))
        user = current_user()
        reason = str(payload.get("reason") or "").strip()
        system.signal_controller.force_green(lane, duration, reason=f"operator override ({user['username']})")
        system.db.audit(
            user["username"],
            user["role"],
            "signal_override",
            f"{lane}:{duration:.0f}s {reason}".strip(),
            client_ip(),
        )
        alerts.emit(
            "manual_override",
            {
                "action": "force_green",
                "lane_id": lane,
                "duration": duration,
                "operator": user["username"],
                "reason": reason,
            },
        )
        return jsonify({"status": "ok", "lane": lane, "duration": duration, "signals": system.signal_controller.get_signal_status()})

    @app.route("/api/override/clear", methods=["POST"])
    @login_required("operator")
    @require_csrf
    def api_override_clear():
        user = current_user()
        system.signal_controller.clear_emergency()
        system.db.audit(user["username"], user["role"], "signal_override_clear", "", client_ip())
        alerts.emit(
            "manual_override",
            {
                "action": "clear",
                "operator": user["username"],
            },
            dedup_key="manual_override:clear",
        )
        return jsonify({"status": "ok", "signals": system.signal_controller.get_signal_status()})

    # ------------------------------------------------------------------
    def _parse_webhook_events(raw_events) -> tuple[list[str], str | None]:
        if isinstance(raw_events, str):
            raw_list = [part.strip() for part in raw_events.split(",") if part.strip()]
        elif isinstance(raw_events, list):
            raw_list = [str(item).strip() for item in raw_events if str(item).strip()]
        else:
            return [], "events must be a non-empty list of event types"
        valid_set = set(ALERT_EVENTS)
        cleaned: list[str] = []
        for item in raw_list:
            if item not in valid_set:
                return [], f"unknown event type {item!r}; allowed: {', '.join(ALERT_EVENTS)}"
            if item not in cleaned:
                cleaned.append(item)
        if not cleaned:
            return [], "at least one trigger event is required"
        return cleaned, None

    @app.route("/api/alerts/rules", methods=["GET"])
    @login_required("admin")
    def api_alert_rules_list():
        rules = [serialize_webhook_rule(r) for r in system.db.list_webhook_rules()]
        return jsonify(
            {
                "rules": rules,
                "event_types": [{"id": key, "label": ALERT_EVENT_LABELS[key]} for key in ALERT_EVENTS],
                "dispatcher": alerts.stats(),
            }
        )

    @app.route("/api/alerts/rules", methods=["POST"])
    @login_required("admin")
    @require_csrf
    def api_alert_rules_create():
        payload = request.get_json(silent=True)
        if payload is None:
            payload = request.form
        if not isinstance(payload, dict) and not hasattr(payload, "get"):
            return jsonify({"error": "invalid payload"}), 400

        raw_url = (payload.get("url") or "").strip()
        try:
            clean_url = validate_webhook_url(
                raw_url,
                allow_private=alerts.allow_private_urls,
                require_dns=False,
                resolver=alerts._resolver,
            )
        except WebhookURLError as exc:
            return jsonify({"error": str(exc)}), 400

        events, err = _parse_webhook_events(payload.get("events"))
        if err:
            return jsonify({"error": err}), 400

        raw_name = (payload.get("name") or "").strip()
        if not raw_name:
            raw_name = (urlsplit(clean_url).hostname or "Webhook rule")[:80]
        else:
            raw_name = raw_name[:80]

        try:
            cooldown = int(payload.get("cooldown_seconds", 60))
        except (TypeError, ValueError):
            return jsonify({"error": "cooldown_seconds must be an integer"}), 400
        if cooldown < 0 or cooldown > 86400:
            return jsonify({"error": "cooldown_seconds must be between 0 and 86400"}), 400

        raw_secret = payload.get("secret")
        if raw_secret is None:
            secret = ""
        elif not isinstance(raw_secret, str):
            return jsonify({"error": "secret must be a string"}), 400
        else:
            secret = raw_secret.strip()[:256]

        raw_enabled = payload.get("enabled", True)
        if isinstance(raw_enabled, bool):
            enabled = raw_enabled
        elif isinstance(raw_enabled, str):
            enabled = raw_enabled.strip().lower() not in ("0", "false", "no", "off")
        else:
            enabled = bool(raw_enabled)

        rule = system.db.create_webhook_rule(
            raw_name,
            clean_url,
            events,
            secret=secret,
            cooldown_seconds=cooldown,
            enabled=enabled,
        )
        user = current_user()
        system.db.audit(
            user["username"],
            user["role"],
            "webhook_rule_create",
            f"id={rule['id']} name={rule['name']} events={','.join(events)} cooldown={cooldown}s",
            client_ip(),
        )
        return jsonify({"status": "created", "rule": serialize_webhook_rule(rule)}), 201

    @app.route("/api/alerts/rules/<int:rule_id>", methods=["PATCH", "PUT"])
    @login_required("admin")
    @require_csrf
    def api_alert_rules_update(rule_id: int):
        existing = system.db.get_webhook_rule(rule_id)
        if not existing:
            return jsonify({"error": "webhook rule not found"}), 404
        payload = request.get_json(silent=True)
        if payload is None:
            payload = request.form

        update_kwargs: dict = {}
        if "name" in payload:
            raw_name = (payload.get("name") or "").strip()
            if not raw_name:
                return jsonify({"error": "name must not be empty"}), 400
            update_kwargs["name"] = raw_name[:80]

        if "url" in payload:
            raw_url = (payload.get("url") or "").strip()
            try:
                update_kwargs["url"] = validate_webhook_url(
                    raw_url,
                    allow_private=alerts.allow_private_urls,
                    require_dns=False,
                    resolver=alerts._resolver,
                )
            except WebhookURLError as exc:
                return jsonify({"error": str(exc)}), 400

        if "events" in payload:
            events, err = _parse_webhook_events(payload.get("events"))
            if err:
                return jsonify({"error": err}), 400
            update_kwargs["events"] = events

        if "cooldown_seconds" in payload:
            try:
                cooldown = int(payload.get("cooldown_seconds"))
            except (TypeError, ValueError):
                return jsonify({"error": "cooldown_seconds must be an integer"}), 400
            if cooldown < 0 or cooldown > 86400:
                return jsonify({"error": "cooldown_seconds must be between 0 and 86400"}), 400
            update_kwargs["cooldown_seconds"] = cooldown

        if "secret" in payload and payload.get("secret") is not None:
            raw_secret = payload.get("secret")
            if not isinstance(raw_secret, str):
                return jsonify({"error": "secret must be a string"}), 400
            cleaned_secret = raw_secret.strip()[:256]
            if cleaned_secret != "***":
                update_kwargs["secret"] = cleaned_secret

        if "enabled" in payload:
            raw_enabled = payload.get("enabled")
            if isinstance(raw_enabled, bool):
                update_kwargs["enabled"] = raw_enabled
            elif isinstance(raw_enabled, str):
                update_kwargs["enabled"] = raw_enabled.strip().lower() not in ("0", "false", "no", "off")
            else:
                update_kwargs["enabled"] = bool(raw_enabled)

        updated = system.db.update_webhook_rule(rule_id, **update_kwargs)
        if not updated:
            return jsonify({"error": "webhook rule not found"}), 404
        user = current_user()
        changed_keys = ",".join(sorted(update_kwargs.keys())) or "none"
        system.db.audit(
            user["username"],
            user["role"],
            "webhook_rule_update",
            f"id={rule_id} fields={changed_keys} enabled={updated['enabled']}",
            client_ip(),
        )
        return jsonify({"status": "ok", "rule": serialize_webhook_rule(updated)})

    @app.route("/api/alerts/rules/<int:rule_id>", methods=["DELETE"])
    @login_required("admin")
    @require_csrf
    def api_alert_rules_delete(rule_id: int):
        existing = system.db.get_webhook_rule(rule_id)
        if not existing:
            return jsonify({"error": "webhook rule not found"}), 404
        system.db.delete_webhook_rule(rule_id)
        user = current_user()
        system.db.audit(
            user["username"],
            user["role"],
            "webhook_rule_delete",
            f"id={rule_id} name={existing['name']}",
            client_ip(),
        )
        return jsonify({"status": "deleted", "id": rule_id})

    @app.route("/api/alerts/rules/<int:rule_id>/test", methods=["POST"])
    @login_required("admin")
    @require_csrf
    def api_alert_rules_test(rule_id: int):
        rule = system.db.get_webhook_rule(rule_id)
        if not rule:
            return jsonify({"error": "webhook rule not found"}), 404
        delivery = alerts.send_test(rule)
        user = current_user()
        system.db.audit(
            user["username"],
            user["role"],
            "webhook_rule_test",
            f"id={rule_id} status={delivery['status']} http={delivery['http_status']}",
            client_ip(),
        )
        return jsonify({"status": "ok", "delivery": delivery})

    @app.route("/api/alerts/deliveries", methods=["GET"])
    @login_required("admin")
    def api_alert_deliveries():
        raw_limit = request.args.get("limit")
        if raw_limit is None or raw_limit == "":
            limit = 25
        else:
            try:
                limit = int(raw_limit)
            except (TypeError, ValueError):
                return jsonify({"error": "limit must be an integer"}), 400
            limit = max(1, min(limit, 100))

        raw_rule_id = request.args.get("rule_id")
        rule_id = None
        if raw_rule_id not in (None, ""):
            try:
                rule_id = int(raw_rule_id)
            except (TypeError, ValueError):
                return jsonify({"error": "rule_id must be an integer"}), 400

        return jsonify(
            {
                "recent": system.db.recent_webhook_deliveries(limit=limit, rule_id=rule_id),
                "dispatcher": alerts.stats(),
            }
        )

    # ------------------------------------------------------------------
    @app.route("/upload", methods=["GET", "POST"])
    @login_required("operator")
    def upload():
        if request.method == "GET":
            return render_template("upload.html", max_mb=config.get("uploads", {}).get("max_mb", 200))
        if not validate_csrf(request.headers.get("X-CSRF-Token") or request.form.get("csrf_token")):
            return jsonify({"error": "invalid or missing CSRF token"}), 403
        ip = client_ip()
        if not limiter.allow(f"upload:{ip}", 10, 3600):
            return jsonify({"error": "upload rate limit exceeded"}), 429
        file = request.files.get("video")
        if not file or not file.filename:
            return jsonify({"error": "no video file provided"}), 400
        if _ext(file.filename) not in ALLOWED_VIDEO:
            return jsonify({"error": f"unsupported file type; allowed: {', '.join(sorted(ALLOWED_VIDEO))}"}), 400
        if jobs.is_full():
            return jsonify({"error": "upload processing queue is full; try again later"}), 503

        uploads_cfg = config.get("uploads", {})
        uploads_dir = project_path(uploads_cfg.get("dir", "uploads"))
        output_dir = project_path(uploads_cfg.get("output_dir", "output"))
        uploads_dir.mkdir(parents=True, exist_ok=True)
        output_dir.mkdir(parents=True, exist_ok=True)
        safe = secure_filename(file.filename) or "video.mp4"
        stored = f"{uuid.uuid4().hex[:10]}_{safe}"
        input_path = uploads_dir / stored
        output_path = output_dir / f"annotated_{stored.rsplit('.', 1)[0]}.mp4"
        file.save(str(input_path))

        # Reject files that are not readable videos or exceed configured bounds.
        import cv2

        probe = cv2.VideoCapture(str(input_path))
        if not probe.isOpened():
            probe.release()
            input_path.unlink(missing_ok=True)
            return jsonify({"error": "file is not a readable video"}), 400
        frame_count = int(probe.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        fps = float(probe.get(cv2.CAP_PROP_FPS) or 0.0)
        probe.release()

        max_frames = int(uploads_cfg.get("max_frames") or 0)
        max_duration = float(uploads_cfg.get("max_duration_seconds") or 0)
        if max_frames > 0 and frame_count > max_frames:
            input_path.unlink(missing_ok=True)
            return jsonify({"error": f"video exceeds maximum allowed frame count ({max_frames})"}), 400
        if max_duration > 0 and frame_count > 0 and fps > 0 and (frame_count / fps) > max_duration:
            input_path.unlink(missing_ok=True)
            return jsonify({"error": f"video exceeds maximum allowed duration ({max_duration:g}s)"}), 400

        username = current_user()["username"]
        system.db.audit(username, current_user()["role"], "upload", safe, ip)

        job_id = uuid.uuid4().hex[:12]

        def on_progress(frames_done: int, frames_total: int | None, frames_processed: int) -> None:
            jobs.update_progress(job_id, frames_done, frames_total, frames_processed)

        def run():
            try:
                with app.app_context():
                    result = system.process_video_file(
                        str(input_path),
                        str(output_path),
                        max_frames=max_frames or None,
                        progress_callback=on_progress,
                    )
                    result["output_url"] = "/output/" + quote(output_path.name)
                    result["original_name"] = safe
                    system.db.log_upload(
                        filename=stored,
                        original_name=safe,
                        frames=result.get("frames_total"),
                        detections=result.get("detections_total"),
                        violations=result.get("violations_total"),
                        output_path=str(output_path),
                        username=username,
                    )
                    return result
            except Exception:
                output_path.unlink(missing_ok=True)
                raise
            finally:
                input_path.unlink(missing_ok=True)
                _cleanup_output_dir(output_dir, uploads_cfg, keep={output_path.resolve()})

        try:
            jobs.submit(
                safe,
                run,
                meta={"username": username, "filename": stored, "output_name": output_path.name},
                job_id=job_id,
            )
        except JobQueueFullError:
            input_path.unlink(missing_ok=True)
            return jsonify({"error": "upload processing queue is full; try again later"}), 503
        return jsonify({"status": "queued", "job_id": job_id, "poll": url_for("api_job", job_id=job_id)}), 202

    def _existing_output_url(output_dir_resolved: Path, raw_path: str | None) -> tuple[str | None, str | None]:
        if not raw_path:
            return None, None
        output_name = Path(str(raw_path)).name
        if not output_name:
            return None, None
        candidate = (output_dir_resolved / output_name).resolve()
        if output_dir_resolved in candidate.parents and candidate.is_file():
            return output_name, "/output/" + quote(output_name)
        return output_name, None

    @app.route("/api/jobs")
    @login_required("operator")
    def api_jobs():
        raw_limit = request.args.get("limit")
        if raw_limit is None or raw_limit == "":
            limit = 20
        else:
            try:
                limit = int(raw_limit)
            except (TypeError, ValueError):
                return jsonify({"error": "limit must be an integer"}), 400
            limit = max(1, min(limit, 100))

        output_dir_resolved = project_path(config.get("uploads", {}).get("output_dir", "output")).resolve()
        merged: list[dict] = []
        seen_outputs: set[str] = set()

        for job in jobs.list():
            created = job.get("created") or 0
            job["created_at"] = datetime.fromtimestamp(created, tz=timezone.utc).isoformat(timespec="seconds")
            result = job.get("result")
            raw_output = None
            if isinstance(result, dict):
                raw_output = result.get("output_path") or result.get("output_url")
            if not raw_output:
                raw_output = (job.get("meta") or {}).get("output_name")
            output_name, output_url = _existing_output_url(output_dir_resolved, raw_output)
            if output_name:
                seen_outputs.add(output_name)
            if isinstance(result, dict):
                result["output_url"] = output_url
            merged.append(job)

        for row in system.db.recent_uploads(limit=limit):
            output_name, output_url = _existing_output_url(output_dir_resolved, row.get("output_path"))
            if output_name and output_name in seen_outputs:
                continue
            if output_name:
                seen_outputs.add(output_name)
            ts = row.get("ts")
            created_ts = 0.0
            if ts:
                try:
                    created_ts = datetime.fromisoformat(ts).timestamp()
                except ValueError:
                    created_ts = 0.0
            display_name = row.get("original_name") or row.get("filename") or "video"
            frames = row.get("frames")
            merged.append(
                {
                    "id": f"upload-{row['id']}",
                    "name": display_name,
                    "status": "done",
                    "created": created_ts,
                    "created_at": ts,
                    "started": None,
                    "finished": created_ts,
                    "progress": {
                        "frames_done": frames or 0,
                        "frames_total": frames,
                        "frames_processed": None,
                        "percent": 100,
                    },
                    "result": {
                        "frames_total": frames or 0,
                        "frames_processed": None,
                        "detections_total": row.get("detections") or 0,
                        "violations_total": row.get("violations") or 0,
                        "output_url": output_url,
                        "original_name": display_name,
                    },
                    "error": None,
                    "meta": {"username": row.get("username"), "persisted": True},
                }
            )

        merged.sort(key=lambda item: item.get("created") or 0, reverse=True)
        return jsonify({"jobs": merged[:limit]})

    @app.route("/api/jobs/<job_id>")
    @login_required("operator")
    def api_job(job_id: str):
        job = jobs.get(job_id)
        if not job:
            return jsonify({"error": "job not found"}), 404
        return jsonify(job)

    @app.route("/output/<path:name>")
    @login_required("operator")
    def output_file(name: str):
        output_dir = project_path(config.get("uploads", {}).get("output_dir", "output"))
        target = (output_dir / name).resolve()
        if output_dir.resolve() not in target.parents or not target.exists():
            abort(404)
        return send_file(target, as_attachment=False)

    # ------------------------------------------------------------------
    @app.route("/api/purge", methods=["POST"])
    @login_required("admin")
    @require_csrf
    def api_purge():
        payload = request.get_json(silent=True) or request.form
        try:
            days = int(payload.get("days", 90))
        except (TypeError, ValueError):
            return jsonify({"error": "days must be an integer"}), 400
        days = max(1, min(days, 3650))
        removed = system.db.purge_older_than(days)
        uploads_cfg = config.get("uploads", {})
        output_dir = project_path(uploads_cfg.get("output_dir", "output"))
        uploads_dir = project_path(uploads_cfg.get("dir", "uploads"))
        removed_files = _cleanup_output_dir(output_dir, uploads_cfg, max_age_seconds=days * 86400)
        removed_files += _cleanup_stale_files(uploads_dir, days * 86400)
        system.db.audit(
            current_user()["username"],
            current_user()["role"],
            "purge",
            f"{days}d removed={removed} files={removed_files}",
            client_ip(),
        )
        return jsonify({"status": "ok", "days": days, "removed": removed, "removed_files": removed_files})

    # ------------------------------------------------------------------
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
        return jsonify({"error": f"file exceeds {config.get('uploads', {}).get('max_mb', 200)} MB limit"}), 413

    @app.errorhandler(500)
    def server_error(exc):
        logger.exception("unhandled error: %s", exc)
        return jsonify({"error": "internal server error"}), 500

    logger.info("dashboard ready (detector=%s, worker=%s)", system.density_detector.model_name or "none", "on" if worker.running else "off")
    return app


if __name__ == "__main__":
    app = create_app()
    cfg = app.extensions["traffic"]["config"]
    host = cfg.get("security", {}).get("host", "127.0.0.1")
    port = int(cfg.get("security", {}).get("port", 5000))
    app.run(host=host, port=port, debug=False, threaded=True, use_reloader=False)
