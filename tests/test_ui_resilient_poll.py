from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

try:
    from jinja2 import Environment, FileSystemLoader
except ImportError:  # pragma: no cover - optional in bare test envs
    Environment = None
    FileSystemLoader = None

ROOT = Path(__file__).resolve().parents[1]
JS_PATH = ROOT / "dashboard" / "static" / "js" / "resilient_poll.js"
CSS_PATH = ROOT / "dashboard" / "static" / "css" / "toasts.css"
PARTIAL_PATH = ROOT / "dashboard" / "templates" / "partials" / "status_banner.html"

ALL_ASSETS = (JS_PATH, CSS_PATH, PARTIAL_PATH)

EXTERNAL_URL_RE = re.compile(
    r"(https?:|//(?:cdn|unpkg|cdnjs|jsdelivr|fonts\.googleapis|fonts\.gstatic))",
    re.IGNORECASE,
)
DANGEROUS_SINK_RE = re.compile(
    r"\b(innerHTML|outerHTML|insertAdjacentHTML|document\.write)\b|\beval\s*\(|\bnew\s+Function\s*\(",
    re.IGNORECASE,
)
INLINE_SCRIPT_OR_HANDLER_RE = re.compile(
    r"<script\b|\bon[a-z]+\s*=",
    re.IGNORECASE,
)


def test_resilient_poll_assets_exist_and_non_empty():
    for asset in ALL_ASSETS:
        assert asset.is_file(), f"Missing expected asset: {asset}"
        assert asset.read_text(encoding="utf-8").strip(), f"Asset is empty: {asset}"


def test_zero_external_cdn_references():
    for asset in ALL_ASSETS:
        content = asset.read_text(encoding="utf-8")
        match = EXTERNAL_URL_RE.search(content)
        assert match is None, f"External CDN/URL reference found in {asset.name}: {match.group(0)!r}"


def test_no_innerhtml_eval_or_unsafe_csp_sinks():
    for asset in ALL_ASSETS:
        content = asset.read_text(encoding="utf-8")
        sink_match = DANGEROUS_SINK_RE.search(content)
        assert sink_match is None, f"Unsafe DOM/eval sink found in {asset.name}: {sink_match.group(0)!r}"

    partial_html = PARTIAL_PATH.read_text(encoding="utf-8")
    inline_match = INLINE_SCRIPT_OR_HANDLER_RE.search(partial_html)
    assert inline_match is None, f"Inline script/handler violates strict CSP: {inline_match.group(0)!r}"


def test_js_exports_and_required_primitives():
    js_src = JS_PATH.read_text(encoding="utf-8")
    for token in (
        "createResilientPoller",
        "ToastManager",
        "showToast",
        "window.TrafficResilientPoll",
        "module.exports",
        "AbortController",
        "visibilityState",
        "textContent",
    ):
        assert token in js_src, f"Expected token {token!r} in {JS_PATH.name}"


def test_css_banner_toast_and_reduced_motion_rules():
    css_src = CSS_PATH.read_text(encoding="utf-8")
    for selector in (
        ".connection-banner",
        ".connection-banner--online",
        ".connection-banner--reconnecting",
        ".connection-banner--offline",
        ".toast-container",
        ".toast",
        ".toast--info",
        ".toast--success",
        ".toast--warning",
        ".toast--error",
        "prefers-reduced-motion",
    ):
        assert selector in css_src, f"Expected CSS rule/token {selector!r} in {CSS_PATH.name}"


def test_status_banner_partial_accessibility_attributes():
    raw_html = PARTIAL_PATH.read_text(encoding="utf-8")
    assert 'id="connection-banner"' in raw_html
    assert 'role="status"' in raw_html
    assert 'aria-live="polite"' in raw_html
    assert 'aria-atomic="true"' in raw_html
    assert 'id="toast-container"' in raw_html
    assert 'class="toast-container"' in raw_html
    assert 'aria-label="Notifications"' in raw_html

    if Environment is not None and FileSystemLoader is not None:
        env = Environment(
            loader=FileSystemLoader(str(ROOT / "dashboard" / "templates")),
            autoescape=True,
        )
        rendered = env.get_template("partials/status_banner.html").render()

        assert 'id="connection-banner"' in rendered
        assert 'class="connection-banner connection-banner--online"' in rendered
        assert 'role="status"' in rendered
        assert 'aria-live="polite"' in rendered
        assert 'aria-atomic="true"' in rendered
        assert 'id="toast-container"' in rendered
        assert 'class="toast-container"' in rendered
        assert 'aria-label="Notifications"' in rendered

        reconnecting = env.get_template("partials/status_banner.html").render(
            connection_status="reconnecting",
            connection_message="Reconnecting...",
        )
        assert "connection-banner--reconnecting" in reconnecting
        assert "Reconnecting..." in reconnecting


@pytest.mark.skipif(shutil.which("node") is None, reason="node runtime not installed")
def test_js_poller_backoff_abort_visibility_and_toasts_behavior():
    script = r"""
const assert = require("node:assert/strict");
const path = require("node:path");
const mod = require(process.argv[1]);

assert.equal(typeof mod.createResilientPoller, "function");
assert.equal(typeof mod.ToastManager, "function");
assert.equal(typeof mod.computeBackoffDelay, "function");

// 1. Exponential backoff + jitter bounds
const d1 = mod.computeBackoffDelay(100, 1000, 1, 0.2, () => 0.5);
const d2 = mod.computeBackoffDelay(100, 1000, 2, 0.2, () => 0.5);
const d3 = mod.computeBackoffDelay(100, 1000, 3, 0.2, () => 0.5);
const dCap = mod.computeBackoffDelay(100, 1000, 10, 0.2, () => 0.99);
assert.equal(d1, 200);
assert.equal(d2, 400);
assert.equal(d3, 800);
assert.ok(dCap <= 1000 && dCap >= 100);

// 2. Poller: 5xx -> backoff -> recovery -> visibility pause/resume -> AbortController stop
(async () => {
  const listeners = {};
  const fakeDoc = {
    visibilityState: "visible",
    addEventListener(ev, fn) { listeners[ev] = fn; },
    removeEventListener(ev, fn) { if (listeners[ev] === fn) delete listeners[ev]; },
  };

  let calls = 0;
  const statuses = [];
  const payloads = [];
  let abortedSignals = 0;

  const fetchImpl = async (_url, init) => {
    calls += 1;
    if (init && init.signal) {
      init.signal.addEventListener("abort", () => { abortedSignals += 1; });
    }
    if (calls === 1) {
      return { ok: false, status: 503, json: async () => ({}) };
    }
    if (calls === 2) {
      throw new Error("network down");
    }
    if (calls === 3) {
      return { ok: true, status: 200, json: async () => ({ ok: true, seq: calls }) };
    }
    // Hanging request to verify AbortController on stop()
    return new Promise((_resolve, reject) => {
      init.signal.addEventListener("abort", () => {
        const err = new Error("Aborted");
        err.name = "AbortError";
        reject(err);
      });
    });
  };

  const poller = mod.createResilientPoller({
    url: "/api/status",
    intervalMs: 25,
    maxBackoffMs: 200,
    offlineAfterFailures: 2,
    jitterRatio: 0,
    doc: fakeDoc,
    fetchImpl,
    onData: (d) => payloads.push(d),
    onStatusChange: (s) => statuses.push(s),
  });

  poller.start();
  await new Promise((r) => setTimeout(r, 260));

  assert.deepEqual(statuses, ["reconnecting", "offline", "online"]);
  assert.equal(payloads.length, 1);
  assert.equal(poller.getState().failureCount, 0);
  assert.equal(poller.getState().currentDelayMs, 25);

  // Visibility hidden pauses and aborts in-flight call #4
  fakeDoc.visibilityState = "hidden";
  listeners.visibilitychange();
  await new Promise((r) => setTimeout(r, 40));
  assert.ok(abortedSignals >= 1, "Expected AbortController to abort in-flight fetch");

  poller.stop();
  assert.equal(poller.getState().running, false);
  assert.equal(listeners.visibilitychange, undefined);

  // 3. ToastManager safe textContent & auto-dismissal
  function makeNode(tag) {
    const node = {
      tagName: tag.toUpperCase(),
      className: "",
      attrs: {},
      children: [],
      parentNode: null,
      _text: "",
      listeners: {},
      setAttribute(k, v) { this.attrs[k] = String(v); },
      getAttribute(k) { return this.attrs[k]; },
      appendChild(child) { child.parentNode = this; this.children.push(child); return child; },
      removeChild(child) {
        const idx = this.children.indexOf(child);
        if (idx >= 0) this.children.splice(idx, 1);
        child.parentNode = null;
      },
      addEventListener(ev, fn) { this.listeners[ev] = fn; },
      get textContent() { return this._text; },
      set textContent(v) { this._text = String(v); },
    };
    return node;
  }

  const container = makeNode("div");
  const fakeToastDoc = { createElement: makeNode };
  const tm = new mod.ToastManager({ container, doc: fakeToastDoc, defaultDurationMs: 40 });
  const xssPayload = "<img src=x onerror=alert(1)>";
  const handle = tm.showToast({ message: xssPayload, level: "error", durationMs: 40 });

  assert.ok(handle);
  assert.equal(container.children.length, 1);
  assert.equal(handle.element.attrs.role, "alert");
  assert.equal(handle.element.attrs["aria-live"], "assertive");
  assert.equal(handle.element.children[0].textContent, xssPayload);
  assert.equal(tm.count, 1);

  await new Promise((r) => setTimeout(r, 80));
  assert.equal(tm.count, 0);
  assert.equal(container.children.length, 0);

  console.log(JSON.stringify({ ok: true }));
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
    result = subprocess.run(
        ["node", "-e", script, str(JS_PATH)],
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
    )
    assert result.returncode == 0, f"Node behavioral test failed:\nSTDOUT: {result.stdout}\nSTDERR: {result.stderr}"
    parsed = json.loads(result.stdout.strip().splitlines()[-1])
    assert parsed == {"ok": True}
