"""Automated verification for lane-specific accessible labels on override buttons."""

from __future__ import annotations

import html
import json
import re
import shutil
import subprocess
from html.parser import HTMLParser
from pathlib import Path

import pytest

from core.security import hash_password
from tests.conftest import ROOT, login

APP_JS = ROOT / "dashboard" / "static" / "js" / "app.js"
DASHBOARD_JS = ROOT / "dashboard" / "static" / "js" / "dashboard.js"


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

    harness = r"""
const fs = require("fs");
const vm = require("vm");

const [appPath, dashboardPath, role, lanesJson] = process.argv.slice(1);
const fetchCalls = [];
const cards = [];
let attachedOverrideButtons = [];

function makeNode(initial = {}) {
  return Object.assign(
    {
      innerHTML: "",
      textContent: "",
      className: "",
      dataset: {},
      classList: { toggle() {}, add() {}, remove() {} },
      children: [],
      listeners: {},
      appendChild(child) {
        this.children.push(child);
        return child;
      },
      addEventListener(type, fn) {
        this.listeners[type] = this.listeners[type] || [];
        this.listeners[type].push(fn);
      },
      querySelector() {
        return makeNode();
      },
      querySelectorAll(selector) {
        if (selector !== ".override") return [];
        const buttons = [];
        for (const card of this.children) {
          const re = /<button\b([^>]*)>([\s\S]*?)<\/button>/g;
          let match;
          while ((match = re.exec(card.innerHTML)) !== null) {
            const attrs = match[1];
            if (!attrs.includes("override")) continue;
            const laneMatch = attrs.match(/data-lane="([^"]*)"/);
            const btn = makeNode({
              dataset: {
                lane: laneMatch
                  ? laneMatch[1]
                      .replace(/&quot;/g, '"')
                      .replace(/&#39;/g, "'")
                      .replace(/&lt;/g, "<")
                      .replace(/&gt;/g, ">")
                      .replace(/&amp;/g, "&")
                  : "",
              },
            });
            buttons.push(btn);
          }
        }
        attachedOverrideButtons = buttons;
        return buttons;
      },
    },
    initial
  );
}

const signalGrid = makeNode({ dataset: { lanes: lanesJson } });
const elements = { "signal-grid": signalGrid };

const sandbox = {
  window: { location: { pathname: "/", href: "/" } },
  document: {
    hidden: false,
    body: { dataset: { role } },
    addEventListener() {},
    querySelector(sel) {
      if (sel === 'meta[name="csrf-token"]') return { content: "test-csrf" };
      return null;
    },
    getElementById(id) {
      return elements[id] || null;
    },
    createElement() {
      const card = makeNode();
      cards.push(card);
      return card;
    },
  },
  fetch(url, opts) {
    fetchCalls.push({ url, method: (opts && opts.method) || "GET", body: opts && opts.body });
    return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({}) });
  },
  setInterval() {
    return 0;
  },
  clearInterval() {},
  setTimeout() {
    return 0;
  },
  clearTimeout() {},
  encodeURIComponent,
  JSON,
  Math,
  Number,
  Object,
  String,
  Date,
  isNaN,
};
sandbox.globalThis = sandbox;

vm.runInNewContext(fs.readFileSync(appPath, "utf8"), sandbox, { filename: appPath });
vm.runInNewContext(fs.readFileSync(dashboardPath, "utf8"), sandbox, { filename: dashboardPath });

if (attachedOverrideButtons.length > 0 && attachedOverrideButtons[0].listeners.click) {
  attachedOverrideButtons[0].listeners.click[0]();
}

process.stdout.write(
  JSON.stringify({
    cardsHtml: signalGrid.children.map((c) => c.innerHTML),
    overrideCalls: fetchCalls.filter((c) => c.url === "/api/override"),
  })
);
"""

    proc = subprocess.run(
        [node, "-e", harness, str(APP_JS), str(DASHBOARD_JS), role, json.dumps(lanes)],
        check=True,
        capture_output=True,
        text=True,
    )
    payload = json.loads(proc.stdout)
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
