from __future__ import annotations

import re
from html.parser import HTMLParser
from pathlib import Path

from core.security import hash_password
from tests.conftest import login

STYLE_CSS = Path(__file__).resolve().parent.parent / "dashboard" / "static" / "css" / "style.css"


class _TopnavParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self._in_topnav = False
        self._current: dict[str, str | None] | None = None
        self.links: list[dict[str, str | None]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = dict(attrs)
        if tag == "nav" and "topnav" in (attr_map.get("class") or "").split():
            self._in_topnav = True
        elif tag == "a" and self._in_topnav:
            self._current = {
                "href": attr_map.get("href"),
                "class": attr_map.get("class"),
                "aria-current": attr_map.get("aria-current"),
                "text": "",
            }

    def handle_endtag(self, tag: str) -> None:
        if tag == "nav" and self._in_topnav:
            self._in_topnav = False
        elif tag == "a" and self._current is not None:
            self._current["text"] = (self._current["text"] or "").strip()
            self.links.append(self._current)
            self._current = None

    def handle_data(self, data: str) -> None:
        if self._current is not None:
            self._current["text"] = (self._current["text"] or "") + data


def _topnav_links(html: str) -> dict[str, dict[str, str | None]]:
    parser = _TopnavParser()
    parser.feed(html)
    return {link["text"]: link for link in parser.links}


def test_login_error_uses_alert_role(client):
    html = client.get("/login").get_data(as_text=True)
    token = re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)
    response = client.post(
        "/login",
        data={"username": "admin", "password": "wrong", "csrf_token": token},
    )
    assert response.status_code == 401
    body = response.get_data(as_text=True)
    assert 'class="alert alert-error" role="alert"' in body
    assert "Invalid username or password." in body


def test_base_live_regions_mounted_on_authenticated_and_error_pages(admin_client):
    for path in ("/", "/upload", "/audit", "/does-not-exist"):
        body = admin_client.get(path).get_data(as_text=True)
        assert (
            '<div id="live-region-polite" class="sr-only" role="status" aria-live="polite" aria-atomic="true"></div>'
            in body
        )
        assert (
            '<div id="live-region-assertive" class="sr-only" role="alert" aria-live="assertive" aria-atomic="true"></div>'
            in body
        )
        assert body.index('id="live-region-polite"') < body.index("js/app.js")
        assert body.index('id="live-region-assertive"') < body.index("js/app.js")


def test_index_semantic_roles_and_password_feedback_alerts(admin_client):
    body = admin_client.get("/").get_data(as_text=True)
    assert '<strong id="status-text" role="status" aria-live="off">' in body
    assert '<div id="emergency-banner" class="banner hidden" role="alert" aria-live="off">' in body

    changed = admin_client.get("/?password=changed").get_data(as_text=True)
    assert '<div class="alert alert-success" role="status">Password changed.</div>' in changed

    wrong = admin_client.get("/?password=wrong").get_data(as_text=True)
    assert '<div class="alert alert-error" role="alert">Current password is incorrect.</div>' in wrong

    invalid = admin_client.get("/?password=invalid").get_data(as_text=True)
    assert (
        '<div class="alert alert-error" role="alert">'
        "New password must be at least 10 characters and match the confirmation.</div>"
        in invalid
    )


def test_upload_semantic_roles_and_no_live_on_elapsed_status(admin_client):
    body = admin_client.get("/upload").get_data(as_text=True)
    assert '<span id="upload-status" class="muted"></span>' in body
    assert '<div id="result-panel" class="result hidden" role="status" aria-live="off">' in body
    assert '<div id="upload-error" class="alert alert-error hidden" role="alert" aria-live="off"></div>' in body


def test_topnav_active_state_and_aria_current_across_routes(admin_client, app):
    def nav_html(response) -> str:
        match = re.search(r'<nav class="topnav" aria-label="Primary">(.*?)</nav>', response.get_data(as_text=True), re.DOTALL)
        assert match is not None
        return match.group(1)

    home_nav = nav_html(admin_client.get("/"))
    assert '<a href="/" class="active" aria-current="page">Live</a>' in home_nav
    assert '<a href="/upload">Analyse video</a>' in home_nav
    assert '<a href="/audit">Audit</a>' in home_nav

    upload_nav = nav_html(admin_client.get("/upload"))
    assert '<a href="/">Live</a>' in upload_nav
    assert '<a href="/upload" class="active" aria-current="page">Analyse video</a>' in upload_nav
    assert '<a href="/audit">Audit</a>' in upload_nav

    audit_nav = nav_html(admin_client.get("/audit"))
    assert '<a href="/">Live</a>' in audit_nav
    assert '<a href="/upload">Analyse video</a>' in audit_nav
    assert '<a href="/audit" class="active" aria-current="page">Audit</a>' in audit_nav

    not_found_nav = nav_html(admin_client.get("/does-not-exist"))
    assert 'class="active"' not in not_found_nav
    assert 'aria-current="page"' not in not_found_nav
    assert '<a href="/">Live</a>' in not_found_nav
    assert '<a href="/upload">Analyse video</a>' in not_found_nav
    assert '<a href="/audit">Audit</a>' in not_found_nav

    app.extensions["traffic"]["system"].db.create_user("op_nav", hash_password("OperatorPass!123"), "operator")
    op = app.test_client()
    login(op, "op_nav", "OperatorPass!123")
    forbidden_resp = op.get("/audit")
    assert forbidden_resp.status_code == 403
    forbidden_nav = nav_html(forbidden_resp)
    assert 'class="active"' not in forbidden_nav
    assert 'aria-current="page"' not in forbidden_nav
    assert '<a href="/">Live</a>' in forbidden_nav
    assert '<a href="/upload">Analyse video</a>' in forbidden_nav
    assert 'href="/audit"' not in forbidden_nav


def test_topnav_active_state_and_audit_anchor_for_admin(admin_client):
    index_links = _topnav_links(admin_client.get("/").get_data(as_text=True))
    assert set(index_links) == {"Live", "Analyse video", "Alerts", "Audit"}
    assert "active" in (index_links["Live"]["class"] or "").split()
    assert index_links["Live"]["aria-current"] == "page"
    assert "active" not in (index_links["Analyse video"]["class"] or "").split()
    assert index_links["Analyse video"]["aria-current"] is None
    assert index_links["Alerts"]["href"] == "/#alerts"
    assert "active" not in (index_links["Alerts"]["class"] or "").split()
    assert index_links["Alerts"]["aria-current"] is None
    assert index_links["Audit"]["href"] == "/audit"
    assert "active" not in (index_links["Audit"]["class"] or "").split()
    assert index_links["Audit"]["aria-current"] is None

    upload_links = _topnav_links(admin_client.get("/upload").get_data(as_text=True))
    assert set(upload_links) == {"Live", "Analyse video", "Alerts", "Audit"}
    assert "active" not in (upload_links["Live"]["class"] or "").split()
    assert upload_links["Live"]["aria-current"] is None
    assert "active" in (upload_links["Analyse video"]["class"] or "").split()
    assert upload_links["Analyse video"]["aria-current"] == "page"
    assert upload_links["Alerts"]["href"] == "/#alerts"
    assert "active" not in (upload_links["Alerts"]["class"] or "").split()
    assert upload_links["Alerts"]["aria-current"] is None
    assert upload_links["Audit"]["href"] == "/audit"
    assert "active" not in (upload_links["Audit"]["class"] or "").split()
    assert upload_links["Audit"]["aria-current"] is None

    audit_links = _topnav_links(admin_client.get("/audit").get_data(as_text=True))
    assert set(audit_links) == {"Live", "Analyse video", "Alerts", "Audit"}
    assert "active" not in (audit_links["Live"]["class"] or "").split()
    assert audit_links["Live"]["aria-current"] is None
    assert "active" not in (audit_links["Analyse video"]["class"] or "").split()
    assert audit_links["Analyse video"]["aria-current"] is None
    assert audit_links["Alerts"]["href"] == "/#alerts"
    assert "active" not in (audit_links["Alerts"]["class"] or "").split()
    assert audit_links["Alerts"]["aria-current"] is None
    assert audit_links["Audit"]["href"] == "/audit"
    assert "active" in (audit_links["Audit"]["class"] or "").split()
    assert audit_links["Audit"]["aria-current"] == "page"

    not_found = admin_client.get("/does-not-exist")
    assert not_found.status_code == 404
    not_found_links = _topnav_links(not_found.get_data(as_text=True))
    assert set(not_found_links) == {"Live", "Analyse video", "Alerts", "Audit"}
    assert not_found_links["Alerts"]["href"] == "/#alerts"
    assert not_found_links["Audit"]["href"] == "/audit"
    for link in not_found_links.values():
        assert "active" not in (link["class"] or "").split()
        assert link["aria-current"] is None


def test_topnav_active_state_and_links_for_non_admin_roles(app):
    db = app.extensions["traffic"]["system"].db
    db.create_user("operator1", hash_password("OperatorPass!123"), "operator")
    db.create_user("viewer1", hash_password("ViewerPass!123"), "viewer")

    operator = app.test_client()
    login(operator, "operator1", "OperatorPass!123")

    op_index_links = _topnav_links(operator.get("/").get_data(as_text=True))
    assert set(op_index_links) == {"Live", "Analyse video"}
    assert "active" in (op_index_links["Live"]["class"] or "").split()
    assert op_index_links["Live"]["aria-current"] == "page"
    assert "active" not in (op_index_links["Analyse video"]["class"] or "").split()
    assert op_index_links["Analyse video"]["aria-current"] is None

    op_upload_links = _topnav_links(operator.get("/upload").get_data(as_text=True))
    assert set(op_upload_links) == {"Live", "Analyse video"}
    assert "active" not in (op_upload_links["Live"]["class"] or "").split()
    assert op_upload_links["Live"]["aria-current"] is None
    assert "active" in (op_upload_links["Analyse video"]["class"] or "").split()
    assert op_upload_links["Analyse video"]["aria-current"] == "page"

    viewer = app.test_client()
    login(viewer, "viewer1", "ViewerPass!123")

    viewer_index_links = _topnav_links(viewer.get("/").get_data(as_text=True))
    assert set(viewer_index_links) == {"Live"}
    assert "active" in (viewer_index_links["Live"]["class"] or "").split()
    assert viewer_index_links["Live"]["aria-current"] == "page"

    not_found = viewer.get("/does-not-exist")
    assert not_found.status_code == 404
    viewer_404_links = _topnav_links(not_found.get_data(as_text=True))
    assert set(viewer_404_links) == {"Live"}
    assert "active" not in (viewer_404_links["Live"]["class"] or "").split()
    assert viewer_404_links["Live"]["aria-current"] is None


def test_panel_audit_sets_scroll_margin_top():
    css = STYLE_CSS.read_text(encoding="utf-8")
    match = re.search(r"(?m)^\.panel-audit\s*\{([^}]*)\}", css)
    assert match is not None, ".panel-audit rule not found in style.css"
    assert re.search(r"\bscroll-margin-top\s*:\s*[1-9]\d*(px|rem)\b", match.group(1)), (
        ".panel-audit must set scroll-margin-top so sticky .topbar does not cover the Audit trail heading"
    )
