from __future__ import annotations

import re
from html.parser import HTMLParser

from flask import render_template

from core.security import hash_password
from tests.conftest import ROOT, login

STYLE_CSS = ROOT / "dashboard" / "static" / "css" / "style.css"


class _StructureParser(HTMLParser):
    """Collects landmarks, links, headings, decorative spans, and table structure."""

    def __init__(self) -> None:
        super().__init__()
        self.in_body = False
        self.first_body_element: tuple[str, dict[str, str | None]] | None = None
        self.main_attrs: dict[str, str | None] | None = None
        self.nav_attrs: dict[str, str | None] | None = None
        self.in_nav = False
        self.nav_links: list[dict[str, str | None]] = []
        self._current_link: dict[str, str | None] | None = None
        self.headings: list[tuple[int, str]] = []
        self.heading_ids: dict[str, str] = {}
        self._current_heading_level: int | None = None
        self._current_heading_id: str | None = None
        self._current_heading_text: list[str] = []
        self.brand_marks: list[dict[str, str | None]] = []
        self.table_wraps: list[dict[str, str | None]] = []
        self.tables: list[dict[str, object]] = []
        self._current_table: dict[str, object] | None = None
        self._in_caption = False
        self._caption_text: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = dict(attrs)
        if tag == "body":
            self.in_body = True
            return
        if self.in_body and self.first_body_element is None:
            self.first_body_element = (tag, attr_map)

        if tag == "main":
            self.main_attrs = attr_map
        elif tag == "nav":
            self.nav_attrs = attr_map
            self.in_nav = True
        elif tag == "a" and self.in_nav:
            self._current_link = {
                "href": attr_map.get("href"),
                "class": attr_map.get("class"),
                "aria-current": attr_map.get("aria-current"),
                "text": "",
            }
        elif tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
            self._current_heading_level = int(tag[1])
            self._current_heading_id = attr_map.get("id")
            self._current_heading_text = []
        elif tag == "div" and "table-wrap" in (attr_map.get("class") or "").split():
            self.table_wraps.append(attr_map)
        elif tag == "span" and "brand-mark" in (attr_map.get("class") or "").split():
            self.brand_marks.append(attr_map)
        elif tag == "table" and "data-table" in (attr_map.get("class") or "").split():
            self._current_table = {"caption": None, "caption_class": None, "ths": []}
            self.tables.append(self._current_table)
        elif tag == "caption" and self._current_table is not None:
            self._in_caption = True
            self._caption_text = []
            self._current_table["caption_class"] = attr_map.get("class")
        elif tag == "th" and self._current_table is not None:
            self._current_table["ths"].append(attr_map)

    def handle_endtag(self, tag: str) -> None:
        if tag == "nav":
            self.in_nav = False
        elif tag == "a" and self._current_link is not None:
            self._current_link["text"] = (self._current_link["text"] or "").strip()
            self.nav_links.append(self._current_link)
            self._current_link = None
        elif tag in ("h1", "h2", "h3", "h4", "h5", "h6") and self._current_heading_level is not None:
            heading_text = "".join(self._current_heading_text).strip()
            self.headings.append((self._current_heading_level, heading_text))
            if self._current_heading_id:
                self.heading_ids[self._current_heading_id] = heading_text
            self._current_heading_level = None
            self._current_heading_id = None
            self._current_heading_text = []
        elif tag == "caption" and self._in_caption and self._current_table is not None:
            self._current_table["caption"] = "".join(self._caption_text).strip()
            self._in_caption = False
        elif tag == "table":
            self._current_table = None

    def handle_data(self, data: str) -> None:
        if self._current_link is not None:
            self._current_link["text"] = (self._current_link["text"] or "") + data
        if self._current_heading_level is not None:
            self._current_heading_text.append(data)
        if self._in_caption:
            self._caption_text.append(data)


def _parse(html: str) -> _StructureParser:
    parser = _StructureParser()
    parser.feed(html)
    return parser


def _assert_sequential_headings(headings: list[tuple[int, str]]) -> None:
    h1s = [text for level, text in headings if level == 1]
    assert len(h1s) == 1, f"expected exactly one h1, found {headings}"
    assert headings[0][0] == 1, f"first heading should be h1, found {headings}"
    for (prev_level, _), (curr_level, _) in zip(headings, headings[1:]):
        assert curr_level <= prev_level + 1, f"heading level skipped: {headings}"


def _assert_shared_shell(parsed: _StructureParser) -> None:
    assert parsed.first_body_element is not None
    tag, attrs = parsed.first_body_element
    assert tag == "a"
    assert attrs.get("href") == "#main-content"
    assert "skip-link" in (attrs.get("class") or "").split()

    assert parsed.main_attrs is not None
    assert parsed.main_attrs.get("id") == "main-content"
    assert parsed.main_attrs.get("tabindex") == "-1"

    assert parsed.nav_attrs is not None
    assert parsed.nav_attrs.get("aria-label") == "Primary"

    assert parsed.brand_marks
    assert all(mark.get("aria-hidden") == "true" for mark in parsed.brand_marks)


def test_login_page_heading_and_decorative_brand_mark(client):
    response = client.get("/login")
    assert response.status_code == 200
    parsed = _parse(response.get_data(as_text=True))
    _assert_sequential_headings(parsed.headings)
    assert parsed.headings[0][1].endswith("Smart Traffic")
    assert parsed.brand_marks
    assert all(mark.get("aria-hidden") == "true" for mark in parsed.brand_marks)


def test_dashboard_shell_navigation_headings_and_tables(admin_client):
    response = admin_client.get("/")
    assert response.status_code == 200
    parsed = _parse(response.get_data(as_text=True))

    _assert_shared_shell(parsed)
    _assert_sequential_headings(parsed.headings)
    assert parsed.headings[0] == (1, "Live traffic dashboard")

    by_text = {link["text"]: link for link in parsed.nav_links}
    assert by_text["Live"]["aria-current"] == "page"
    assert "active" in (by_text["Live"]["class"] or "").split()
    assert by_text["Analyse video"]["aria-current"] is None
    assert "active" not in (by_text["Analyse video"]["class"] or "").split()
    assert by_text["Alerts"]["href"] == "/#alerts"
    assert by_text["Audit"]["href"] == "/#audit"

    assert len(parsed.tables) == 3
    expected_cols = [9, 5, 5]
    for table, col_count in zip(parsed.tables, expected_cols):
        assert table["caption"], "data table must have a descriptive caption"
        assert "sr-only" in (table["caption_class"] or "").split()
        ths = table["ths"]
        assert len(ths) == col_count
        assert all(th.get("scope") == "col" for th in ths)


def test_upload_page_shell_navigation_and_headings(admin_client):
    response = admin_client.get("/upload")
    assert response.status_code == 200
    parsed = _parse(response.get_data(as_text=True))

    _assert_shared_shell(parsed)
    _assert_sequential_headings(parsed.headings)
    assert parsed.headings == [
        (1, "Analyse a recorded video"),
        (2, "Analysis complete"),
        (2, "Recent analyses"),
    ]

    assert len(parsed.tables) == 1
    assert parsed.tables[0]["caption"] == "Recent video analyses"
    assert "sr-only" in (parsed.tables[0]["caption_class"] or "").split()
    assert len(parsed.tables[0]["ths"]) == 4
    assert all(th.get("scope") == "col" for th in parsed.tables[0]["ths"])

    by_text = {link["text"]: link for link in parsed.nav_links}
    assert by_text["Live"]["aria-current"] is None
    assert "active" not in (by_text["Live"]["class"] or "").split()
    assert by_text["Analyse video"]["aria-current"] == "page"
    assert "active" in (by_text["Analyse video"]["class"] or "").split()
    assert by_text["Audit"]["href"] == "/#audit"


def test_error_pages_shell_navigation_and_single_h1(admin_client, app):
    not_found = admin_client.get("/does-not-exist")
    assert not_found.status_code == 404
    parsed_404 = _parse(not_found.get_data(as_text=True))
    _assert_shared_shell(parsed_404)
    _assert_sequential_headings(parsed_404.headings)
    assert parsed_404.headings == [(1, "404")]
    assert all(link["aria-current"] is None for link in parsed_404.nav_links)
    assert all("active" not in (link["class"] or "").split() for link in parsed_404.nav_links)

    with app.test_request_context("/forbidden"):
        html_403 = render_template("error.html", code=403, message="You do not have permission to view this page.")
    parsed_403 = _parse(html_403)
    _assert_shared_shell(parsed_403)
    _assert_sequential_headings(parsed_403.headings)
    assert parsed_403.headings == [(1, "403")]
    assert all(link["aria-current"] is None for link in parsed_403.nav_links)
    assert all("active" not in (link["class"] or "").split() for link in parsed_403.nav_links)


def test_scrollable_table_wrappers_are_focusable_named_regions_for_admin(admin_client):
    response = admin_client.get("/")
    assert response.status_code == 200
    parsed = _parse(response.get_data(as_text=True))

    assert len(parsed.table_wraps) == 3
    expected = [
        ("violations-heading", "Violation review queue"),
        ("deliveries-heading", "Recent deliveries"),
        ("audit-heading", "Audit trail"),
    ]
    for wrap, (expected_id, expected_heading) in zip(parsed.table_wraps, expected):
        assert wrap.get("tabindex") == "0"
        assert wrap.get("role") == "region"
        labelled_by = wrap.get("aria-labelledby")
        assert labelled_by == expected_id
        assert parsed.heading_ids.get(labelled_by) == expected_heading


def test_scrollable_table_wrapper_is_focusable_named_region_for_viewer(app):
    app.extensions["traffic"]["system"].db.create_user(
        "viewer_a11y", hash_password("ViewerPass!123"), "viewer"
    )
    viewer = app.test_client()
    login(viewer, "viewer_a11y", "ViewerPass!123")

    response = viewer.get("/")
    assert response.status_code == 200
    parsed = _parse(response.get_data(as_text=True))

    assert len(parsed.table_wraps) == 1
    wrap = parsed.table_wraps[0]
    assert wrap.get("tabindex") == "0"
    assert wrap.get("role") == "region"
    assert wrap.get("aria-labelledby") == "violations-heading"
    assert parsed.heading_ids.get("violations-heading") == "Violation review queue"
    assert "deliveries-heading" not in parsed.heading_ids
    assert "audit-heading" not in parsed.heading_ids


def test_table_wrap_focus_visible_css_rule():
    css = STYLE_CSS.read_text(encoding="utf-8")

    assert re.search(r"\[tabindex\]:focus-visible", css), (
        "global [tabindex]:focus-visible selector must remain intact"
    )

    match = re.search(r"(?m)^\.table-wrap:focus-visible\s*\{([^}]*)\}", css)
    assert match is not None, ".table-wrap:focus-visible rule not found in style.css"
    declarations = match.group(1)
    assert re.search(r"\boutline\s*:\s*2px\s+solid\s+var\(--accent\)", declarations)
    assert re.search(r"\boutline-offset\s*:\s*2px\b", declarations)
    assert re.search(r"\bbox-shadow\s*:\s*0\s+0\s+0\s+2px\s+var\(--bg\)", declarations)
    assert re.search(r"\bborder-radius\s*:\s*6px\b", declarations)
