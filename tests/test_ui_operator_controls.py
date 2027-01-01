"""Tests for the operator command toolbar assets, security posture, and accessibility."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from html.parser import HTMLParser
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
JS_FILE = ROOT / "dashboard" / "static" / "js" / "operator_controls.js"
CSS_FILE = ROOT / "dashboard" / "static" / "css" / "operator_controls.css"
HTML_FILE = ROOT / "dashboard" / "templates" / "partials" / "operator_toolbar.html"

ALL_ASSETS = (JS_FILE, CSS_FILE, HTML_FILE)


class _TagCollector(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.tags: list[tuple[str, dict[str, str | None]]] = []
        self.kbd_texts: list[str] = []
        self._in_kbd = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = dict(attrs)
        self.tags.append((tag, attr_map))
        if tag == "kbd":
            self._in_kbd = True

    def handle_endtag(self, tag: str) -> None:
        if tag == "kbd":
            self._in_kbd = False

    def handle_data(self, data: str) -> None:
        if self._in_kbd:
            text = data.strip()
            if text:
                self.kbd_texts.append(text)


def test_operator_control_assets_exist_and_non_empty():
    for asset in ALL_ASSETS:
        assert asset.is_file(), f"Missing required asset: {asset}"
        content = asset.read_text(encoding="utf-8").strip()
        assert len(content) > 0, f"Asset is empty: {asset}"


def test_zero_cdn_urls_and_strict_csp_compliance():
    url_pattern = re.compile(r"https?://|//cdn\.|//unpkg\.|//cdnjs\.|//fonts\.", re.IGNORECASE)
    for asset in ALL_ASSETS:
        content = asset.read_text(encoding="utf-8")
        assert not url_pattern.search(content), f"External/CDN URL found in {asset.name}"

    html = HTML_FILE.read_text(encoding="utf-8")
    assert "<script" not in html.lower(), "Inline <script> violates strict CSP script-src 'self'"
    assert not re.search(r"\bon[a-z]+\s*=", html, re.IGNORECASE), (
        "Inline event handler attribute violates strict CSP script-src 'self'"
    )


def test_js_uses_safe_dom_updates_and_no_dangerous_sinks():
    js = JS_FILE.read_text(encoding="utf-8")

    forbidden_patterns = (
        r"\binnerHTML\b",
        r"\bouterHTML\b",
        r"\binsertAdjacentHTML\b",
        r"\bdocument\.write\b",
        r"\beval\s*\(",
        r"\bnew\s+Function\b",
    )
    for pattern in forbidden_patterns:
        assert not re.search(pattern, js), f"Forbidden DOM/JS sink matching {pattern!r} found"

    assert "textContent" in js, "Expected safe textContent DOM updates in operator_controls.js"
    assert "window.TrafficOperatorControls" in js or "root.TrafficOperatorControls" in js
    assert "module.exports" in js


def test_js_declares_expected_constants_and_allowlists():
    js = JS_FILE.read_text(encoding="utf-8")
    assert "stm_time_window" in js
    assert "stm:window-change" in js
    assert "buildExportUrl" in js
    for dataset in ("violations", "signals", "metrics"):
        assert f'"{dataset}"' in js
    for fmt in ("csv", "json"):
        assert f'"{fmt}"' in js
    for window_key, hours in (("1h", "1"), ("6h", "6"), ("24h", "24"), ("7d", "168")):
        assert f'"{window_key}"' in js
        assert hours in js


def test_css_contains_toolbar_segmented_export_and_dialog_styles():
    css = CSS_FILE.read_text(encoding="utf-8")
    assert ".operator-toolbar" in css
    assert ".time-window-group" in css
    assert '.time-window-btn[aria-pressed="true"]' in css
    assert ".export-menu" in css
    assert "dialog.operator-dialog" in css
    assert "::backdrop" in css
    assert ":focus-visible" in css
    assert "prefers-reduced-motion" in css


def test_html_partial_accessible_attributes_and_kbd_hints():
    html = HTML_FILE.read_text(encoding="utf-8")
    parser = _TagCollector()
    parser.feed(html)

    sections = [attrs for tag, attrs in parser.tags if tag == "section"]
    assert any(
        attrs.get("role") == "region" and attrs.get("aria-label") for attrs in sections
    ), "Toolbar <section> must have role='region' and aria-label"

    window_buttons = [
        attrs
        for tag, attrs in parser.tags
        if tag == "button" and attrs.get("data-window") is not None
    ]
    assert len(window_buttons) == 4
    expected_windows = {"1h": "1", "6h": "6", "24h": "24", "7d": "168"}
    seen_windows = {}
    for attrs in window_buttons:
        key = attrs["data-window"]
        seen_windows[key] = attrs.get("data-hours")
        assert "aria-pressed" in attrs, f"Time-window button {key} missing aria-pressed"
        assert attrs.get("aria-label"), f"Time-window button {key} missing aria-label"
    assert seen_windows == expected_windows

    export_links = [
        attrs
        for tag, attrs in parser.tags
        if tag == "a" and attrs.get("data-export-dataset") is not None
    ]
    pairs = {(a["data-export-dataset"], a["data-export-format"]) for a in export_links}
    expected_pairs = {
        (ds, fmt)
        for ds in ("violations", "signals", "metrics")
        for fmt in ("csv", "json")
    }
    assert pairs == expected_pairs
    for attrs in export_links:
        assert attrs.get("aria-label"), "Export link missing aria-label"
        assert attrs.get("href", "").startswith("/api/export/")

    dialogs = [attrs for tag, attrs in parser.tags if tag == "dialog"]
    assert len(dialogs) == 1, "Expected accessible <dialog> for keyboard shortcuts help"
    dialog = dialogs[0]
    labelled_by = dialog.get("aria-labelledby")
    assert labelled_by, "<dialog> must specify aria-labelledby"
    all_ids = {attrs.get("id") for _, attrs in parser.tags if attrs.get("id")}
    assert labelled_by in all_ids, f"aria-labelledby target {labelled_by!r} not found"

    for hint in ("1", "4", "r", "?", "Esc"):
        assert hint in parser.kbd_texts, f"Missing <kbd> hint for {hint!r}"


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js runtime not available")
def test_operator_controls_js_runtime_behavior():
    script = r"""
const assert = require("assert");
const ctrl = require(process.argv[1]);

// 1. Export URL builder allowlist tests
assert.strictEqual(ctrl.buildExportUrl("violations", "csv", 24), "/api/export/violations?format=csv&hours=24");
assert.strictEqual(ctrl.buildExportUrl("signals", "json", 168), "/api/export/signals?format=json&hours=168");
assert.strictEqual(ctrl.buildExportUrl("metrics", "csv", "1h"), "/api/export/metrics?format=csv&hours=1");
assert.strictEqual(ctrl.buildExportUrl("metrics", "json", "6h"), "/api/export/metrics?format=json&hours=6");
assert.strictEqual(ctrl.buildExportUrl("violations", "json"), "/api/export/violations?format=json&hours=24");

for (const bad of [
  ["users", "csv", 24],
  ["../audit", "csv", 24],
  ["", "csv", 24],
  ["violations", "xml", 24],
  ["violations", "csv&evil=1", 24],
  ["violations", "csv", 0],
  ["violations", "csv", -1],
  ["violations", "csv", 12],
  ["violations", "csv", "999h"],
  ["violations", "csv", null],
  ["violations", "csv", true],
]) {
  assert.throws(() => ctrl.buildExportUrl(...bad), /Unsupported/);
}

// 2. Time-window controller persistence and CustomEvent emission
const store = new Map();
const mockStorage = {
  getItem: (k) => (store.has(k) ? store.get(k) : null),
  setItem: (k, v) => store.set(k, String(v)),
};
const events = [];
const mockEventTarget = {
  dispatchEvent: (ev) => events.push(ev),
};
const tw = ctrl.createTimeWindowController({
  storage: mockStorage,
  eventTarget: mockEventTarget,
});
assert.strictEqual(tw.getWindow(), "24h");
assert.strictEqual(tw.getHours(), 24);

tw.setWindow("7d");
assert.strictEqual(store.get("stm_time_window"), "7d");
assert.strictEqual(tw.getHours(), 168);
assert.strictEqual(events.length, 1);
assert.strictEqual(events[0].type, "stm:window-change");
assert.strictEqual(events[0].detail.hours, 168);

const twRestored = ctrl.createTimeWindowController({
  storage: mockStorage,
  eventTarget: mockEventTarget,
});
assert.strictEqual(twRestored.getWindow(), "7d");
assert.strictEqual(twRestored.getHours(), 168);

// 3. Keyboard shortcut manager tests
const focused = [];
const makeCard = (name) => {
  const attrs = new Map();
  return {
    hasAttribute: (k) => attrs.has(k),
    setAttribute: (k, v) => attrs.set(k, v),
    focus: () => focused.push(name),
    querySelector: () => ({ textContent: name }),
  };
};
const cards = [makeCard("north"), makeCard("south"), makeCard("east"), makeCard("west")];
const docEvents = [];
const mockDoc = {
  activeElement: null,
  querySelectorAll: () => cards,
  dispatchEvent: (ev) => docEvents.push(ev),
};
const mockDialog = {
  open: false,
  hasAttribute: () => mockDialog.open,
  showModal: () => { mockDialog.open = true; },
  close: () => { mockDialog.open = false; },
};

const sm = ctrl.createShortcutManager({
  document: mockDoc,
  eventTarget: mockDoc,
  dialogEl: mockDialog,
});

// Ignored inside form controls and contentEditable
assert.strictEqual(sm.handleKeydown({ key: "1", target: { tagName: "INPUT" } }), false);
assert.strictEqual(sm.handleKeydown({ key: "r", target: { tagName: "TEXTAREA" } }), false);
assert.strictEqual(sm.handleKeydown({ key: "?", target: { tagName: "SELECT" } }), false);
assert.strictEqual(sm.handleKeydown({ key: "r", target: { tagName: "DIV", isContentEditable: true } }), false);
assert.strictEqual(sm.handleKeydown({ key: "r", ctrlKey: true, target: { tagName: "BODY" } }), false);
assert.strictEqual(focused.length, 0);
assert.strictEqual(docEvents.length, 0);

// Focus lane cards 1-4
assert.strictEqual(sm.handleKeydown({ key: "1", target: { tagName: "BODY" } }), true);
assert.strictEqual(sm.handleKeydown({ key: "4", target: { tagName: "BODY" } }), true);
assert.deepStrictEqual(focused, ["north", "west"]);

// Refresh event on 'r'
assert.strictEqual(sm.handleKeydown({ key: "r", target: { tagName: "BODY" } }), true);
assert.ok(docEvents.some((e) => e.type === "stm:refresh"));

// Toggle shortcuts dialog on '?' and close on 'Escape'
assert.strictEqual(mockDialog.open, false);
assert.strictEqual(sm.handleKeydown({ key: "?", shiftKey: true, target: { tagName: "BODY" } }), true);
assert.strictEqual(mockDialog.open, true);
assert.strictEqual(sm.handleKeydown({ key: "Escape", target: { tagName: "BODY" } }), true);
assert.strictEqual(mockDialog.open, false);

console.log(JSON.stringify({ ok: true }));
"""
    result = subprocess.run(
        ["node", "-e", script, str(JS_FILE)],
        check=True,
        capture_output=True,
        text=True,
    )
    payload = json.loads(result.stdout.strip())
    assert payload["ok"] is True
