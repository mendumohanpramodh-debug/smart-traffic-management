"""Automated verification for lane-specific accessible labels on override buttons."""

from __future__ import annotations

import html
import json
import re
import shutil
from html.parser import HTMLParser
from pathlib import Path

import pytest

from core.security import hash_password
from tests._node_dom_harness import run_dashboard_harness
from tests.conftest import login


class _ButtonParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.buttons: list[dict[str, object]] = []
        self._current: dict[str, object] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "button":
            self._current = {"attrs": dict(attrs), "text": ""}

    def handle_data(self, data: str) -> None:
        if self._current is not None:
            self._current["text"] = str(self._current["text"]) + data

    def handle_endtag(self, tag: str) -> None:
        if tag == "button" and self._current is not None:
            self.buttons.append(self._current)
            self._current = None


def _extract_dashboard_context(page_html: str) -> tuple[str, list[str]]:
    role_match = re.search(r'<body[^>]*data-role="([^"]*)"', page_html)
    assert role_match, "dashboard page is missing body data-role attribute"
    lanes_match = re.search(r'id="signal-grid"[^>]*data-lanes=\'([^\']*)\'', page_html)
    assert lanes_match, "dashboard page is missing #signal-grid data-lanes attribute"
    return role_match.group(1), json.loads(html.unescape(lanes_match.group(1)))


def _render_signal_grid(role: str, lanes: list[str]) -> tuple[list[dict[str, object]], list[dict[str, object]]]:
    node = shutil.which("node")
    assert node, "node is required to execute dashboard.js in unit tests"

    elements_js = (
        f'{{ "signal-grid": makeElement("signal-grid", {{ dataset: {{ lanes: {json.dumps(json.dumps(lanes))} }} }}) }}'
    )
    script = """
    if (attachedOverrideButtons.length > 0 && attachedOverrideButtons[0].listeners.click) {
      attachedOverrideButtons[0].dispatch("click");
      await flushMicrotasks();
    }
    return {
      cardsHtml: elements["signal-grid"].children.map((c) => c.innerHTML),
      overrideCalls: fetchCalls.filter((c) => c.url === "/api/override"),
    };
    """
    payload = run_dashboard_harness(
        script,
        role=role,
        elements_js=elements_js,
        node=node,
    )
    parser = _ButtonParser()
    for card_html in payload["cardsHtml"]:
        parser.feed(card_html)
    return parser.buttons, payload["overrideCalls"]


@pytest.mark.parametrize(
    ("username", "password", "role"),
    [
        ("admin", "ChangeMe!123", "admin"),
        ("operator1", "OperatorPass!123", "operator"),
    ],
)
def test_override_buttons_have_unique_lane_aria_labels_for_operators_and_admins(
    app, username, password, role
):
    if role != "admin":
        app.extensions["traffic"]["system"].db.create_user(
            username, hash_password(password), role
        )
    client = app.test_client()
    login(client, username, password)

    page = client.get("/")
    assert page.status_code == 200
    body_role, lanes = _extract_dashboard_context(page.get_data(as_text=True))
    assert body_role == role
    assert lanes == ["north", "east", "south", "west"]

    buttons, override_calls = _render_signal_grid(body_role, lanes)
    assert len(buttons) == len(lanes)

    aria_labels = []
    for lane, button in zip(lanes, buttons):
        attrs = button["attrs"]
        assert button["text"] == "Priority 30s"
        assert attrs["type"] == "button"
        assert "override" in str(attrs["class"]).split()
        assert attrs["data-lane"] == lane
        aria_label = str(attrs["aria-label"])
        assert aria_label.startswith("Priority 30s")
        assert aria_label == f"Priority 30s for {lane} lane"
        aria_labels.append(aria_label)

    assert len(set(aria_labels)) == len(lanes)
    assert len(override_calls) == 1
    assert override_calls[0]["method"] == "POST"
    assert json.loads(str(override_calls[0]["body"]))["lane"] == lanes[0]


def test_viewer_renders_no_override_buttons(app):
    app.extensions["traffic"]["system"].db.create_user(
        "viewer1", hash_password("ViewerPass!123"), "viewer"
    )
    client = app.test_client()
    login(client, "viewer1", "ViewerPass!123")

    page = client.get("/")
    assert page.status_code == 200
    body_role, lanes = _extract_dashboard_context(page.get_data(as_text=True))
    assert body_role == "viewer"
    assert len(lanes) == 4

    buttons, override_calls = _render_signal_grid(body_role, lanes)
    assert buttons == []
    assert override_calls == []


def test_override_button_aria_label_escapes_custom_lane_names():
    custom_lanes = ['north "A" & \'B\'', "east <main>"]
    buttons, _ = _render_signal_grid("operator", custom_lanes)
    assert len(buttons) == len(custom_lanes)
    for lane, button in zip(custom_lanes, buttons):
        attrs = button["attrs"]
        assert attrs["data-lane"] == lane
        assert attrs["aria-label"] == f"Priority 30s for {lane} lane"
        assert button["text"] == "Priority 30s"
