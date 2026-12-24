"""Authentication and account routes (/login, /account/password, /logout)."""

from __future__ import annotations

import logging
from urllib.parse import urlsplit

from flask import current_app, g, redirect, render_template, request, session, url_for

from core.security import (
    client_ip,
    current_user,
    generate_csrf,
    login_required,
    require_csrf,
    validate_csrf,
)
from dashboard.routes._blueprint import UnprefixedBlueprint

logger = logging.getLogger("traffic.web")

bp = UnprefixedBlueprint("auth", __name__)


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


@bp.route("/login", methods=["GET", "POST"])
def login():
    ext = current_app.extensions["traffic"]
    config = ext["config"]
    system = ext["system"]
    users = ext["users"]
    limiter = ext["limiter"]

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


@bp.post("/account/password")
@login_required()
@require_csrf
def account_password():
    ext = current_app.extensions["traffic"]
    system = ext["system"]
    users = ext["users"]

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


@bp.post("/logout")
@login_required()
@require_csrf
def logout():
    system = current_app.extensions["traffic"]["system"]
    user = current_user()
    sid = session.get("sid")
    if sid:
        system.db.revoke_session(sid)
    system.db.audit(user["username"], user["role"], "logout", "", client_ip())
    session.clear()
    g.user = None
    return redirect(url_for("login"))
