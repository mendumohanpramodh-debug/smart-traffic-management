"""Tests for dashboard/static/js/analytics_panel.js using Node.js vm + mock DOM.

Zero dependency on cv2, PyYAML, or YOLO weights.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
JS_PATH = ROOT / "dashboard" / "static" / "js" / "analytics_panel.js"
SVG_NS = "http://www.w3.org/2000/svg"

NODE_HARNESS = r"""
const fs = require("fs");
const vm = require("vm");

const jsPath = process.argv[1];
const mode = process.argv[2];
const code = fs.readFileSync(jsPath, "utf8");

class MockElement {
  constructor(tagName, ownerDocument, namespaceURI = null) {
    this.tagName = String(tagName).toUpperCase();
    this.nodeName = this.tagName;
    this.ownerDocument = ownerDocument;
    this.namespaceURI = namespaceURI;
    this.attributes = Object.create(null);
    this.childNodes = [];
    this.parentNode = null;
    this._textContent = "";
    this._listeners = Object.create(null);
  }

  get children() {
    return this.childNodes;
  }

  get firstChild() {
    return this.childNodes.length > 0 ? this.childNodes[0] : null;
  }

  get className() {
    return this.attributes.class || "";
  }

  set className(val) {
    this.attributes.class = String(val == null ? "" : val);
  }

  get textContent() {
    if (this.childNodes.length === 0) {
      return this._textContent;
    }
    return this._textContent + this.childNodes.map((c) => c.textContent).join("");
  }

  set textContent(val) {
    for (const child of this.childNodes) {
      child.parentNode = null;
    }
    this.childNodes = [];
    this._textContent = String(val == null ? "" : val);
  }

  get innerHTML() {
    throw new Error("CSP violation: innerHTML getter accessed");
  }

  set innerHTML(_val) {
    throw new Error("CSP violation: innerHTML setter accessed");
  }

  get outerHTML() {
    throw new Error("CSP violation: outerHTML getter accessed");
  }

  set outerHTML(_val) {
    throw new Error("CSP violation: outerHTML setter accessed");
  }

  setAttribute(name, value) {
    this.attributes[String(name)] = String(value);
  }

  getAttribute(name) {
    const key = String(name);
    return Object.prototype.hasOwnProperty.call(this.attributes, key)
      ? this.attributes[key]
      : null;
  }

  hasAttribute(name) {
    return Object.prototype.hasOwnProperty.call(this.attributes, String(name));
  }

  removeAttribute(name) {
    delete this.attributes[String(name)];
  }

  appendChild(child) {
    if (child.parentNode) {
      child.parentNode.removeChild(child);
    }
    child.parentNode = this;
    this.childNodes.push(child);
    return child;
  }

  removeChild(child) {
    const idx = this.childNodes.indexOf(child);
    if (idx === -1) {
      throw new Error("Node to be removed is not a child of this node");
    }
    this.childNodes.splice(idx, 1);
    child.parentNode = null;
    return child;
  }

  addEventListener(type, handler) {
    if (!this._listeners[type]) {
      this._listeners[type] = [];
    }
    this._listeners[type].push(handler);
  }

  removeEventListener(type, handler) {
    const list = this._listeners[type];
    if (!list) return;
    const idx = list.indexOf(handler);
    if (idx !== -1) {
      list.splice(idx, 1);
    }
  }

  click() {
    const list = (this._listeners.click || []).slice();
    for (const fn of list) {
      fn({ type: "click", target: this, currentTarget: this });
    }
  }

  _matches(selector) {
    const attrMatch = selector.match(/^([a-zA-Z0-9_-]*)\[([a-zA-Z0-9_-]+)="([^"]*)"\]$/);
    if (attrMatch) {
      const [, tag, attr, val] = attrMatch;
      if (tag && this.tagName !== tag.toUpperCase()) return false;
      return this.getAttribute(attr) === val;
    }
    if (selector.startsWith(".")) {
      const cls = selector.slice(1);
      return this.className.split(/\s+/).includes(cls);
    }
    return this.tagName === selector.toUpperCase();
  }

  querySelectorAll(selector) {
    const results = [];
    const walk = (node) => {
      for (const child of node.childNodes) {
        if (child._matches(selector)) {
          results.push(child);
        }
        walk(child);
      }
    };
    walk(this);
    return results;
  }

  querySelector(selector) {
    const all = this.querySelectorAll(selector);
    return all.length > 0 ? all[0] : null;
  }
}

class MockDocument {
  createElement(tag) {
    return new MockElement(tag, this, null);
  }
  createElementNS(ns, tag) {
    return new MockElement(tag, this, ns);
  }
}

function loadBrowserApi() {
  const doc = new MockDocument();
  const win = {};
  const sandbox = {
    window: win,
    document: doc,
    Math,
    Number,
    String,
    Array,
    Object,
    TypeError,
    Boolean,
  };
  sandbox.globalThis = sandbox;
  vm.runInNewContext(code, sandbox, { filename: "analytics_panel.js" });
  return { api: win.TrafficAnalyticsPanel, doc };
}

function loadCommonJsApi() {
  const mod = { exports: {} };
  const sandbox = {
    module: mod,
    exports: mod.exports,
    Math,
    Number,
    String,
    Array,
    Object,
    TypeError,
    Boolean,
  };
  sandbox.globalThis = sandbox;
  vm.runInNewContext(code, sandbox, { filename: "analytics_panel.js" });
  return mod.exports;
}

if (mode === "exports") {
  const browser = loadBrowserApi().api;
  const cjs = loadCommonJsApi();
  console.log(JSON.stringify({
    browserHasCompute: typeof browser.computeAnalyticsSummary === "function",
    browserHasCreate: typeof browser.createAnalyticsPanel === "function",
    cjsHasCompute: typeof cjs.computeAnalyticsSummary === "function",
    cjsHasCreate: typeof cjs.createAnalyticsPanel === "function",
    validWindows: cjs.VALID_WINDOWS,
  }));
} else if (mode === "summary_cases") {
  const api = loadCommonJsApi();
  const normal = api.computeAnalyticsSummary({
    hourly: [
      { label: "08:00", count: 120 },
      { label: "09:00", count: 240 },
      { label: "10:00", count: 180 },
    ],
    peakHours: [
      { label: "09:00", count: 240 },
      { label: "17:00", count: 310 },
    ],
    healthScore: 86,
    comparison: { current: 540, previous: 450 },
  });

  const empty = api.computeAnalyticsSummary();
  const nullInput = api.computeAnalyticsSummary(null);
  const partial = api.computeAnalyticsSummary({
    hourly: [
      { hour: 7, vehicles: 50 },
      { hour: 8, vehicles: "not-a-number" },
      { hour: 9, vehicles: -15 },
      null,
    ],
  });

  const zeroBaselineUp = api.computeAnalyticsSummary({
    comparison: { current: 150, previous: 0 },
  });
  const zeroBaselineFlat = api.computeAnalyticsSummary({
    comparison: { current: 0, previous: 0 },
  });
  const deltaDown = api.computeAnalyticsSummary({
    comparison: { current: 80, previous: 100 },
  });
  const deltaFlat = api.computeAnalyticsSummary({
    comparison: { current: 100, previous: 100 },
  });

  const gradeScores = [100, 95, 90, 89.9, 80, 79.9, 70, 69.9, 60, 59.9, 0, 125, -10, null];
  const grades = gradeScores.map((s) => {
    const res = api.computeAnalyticsSummary({ healthScore: s });
    return { input: s, score: res.healthScore, grade: res.healthGrade };
  });

  console.log(JSON.stringify({
    normal,
    empty,
    nullInput,
    partial,
    zeroBaselineUp,
    zeroBaselineFlat,
    deltaDown,
    deltaFlat,
    grades,
  }));
} else if (mode === "panel_lifecycle") {
  const { api, doc } = loadBrowserApi();
  const container = doc.createElement("div");
  const windowEvents = [];

  const panel = api.createAnalyticsPanel(container, {
    onWindowChange: (win) => windowEvents.push(win),
  });

  const section = container.querySelector("section");
  const initialRole = section.getAttribute("role");
  const initialAriaLabel = section.getAttribute("aria-label");
  const buttons = section.querySelectorAll(".analytics-window-btn");
  const buttonWindows = buttons.map((b) => b.getAttribute("data-window"));
  const initialPressed = buttons.map((b) => b.getAttribute("aria-pressed"));

  const emptyTextNode = section.querySelector(".analytics-chart-empty");
  const emptyChartMessage = emptyTextNode ? emptyTextNode.textContent : null;

  panel.update({
    hourly: [
      { label: "08:00", count: 40 },
      { label: "09:00", count: 120 },
      { label: "10:00", count: 80 },
    ],
    healthScore: 92,
    comparison: { current: 240, previous: 200 },
  });

  const svg = section.querySelector("svg");
  const bars = svg.querySelectorAll("rect");
  const kpiValues = {
    total: section.querySelector('[data-kpi="total-vehicles"]').querySelector(".analytics-kpi-value").textContent,
    peak: section.querySelector('[data-kpi="peak-hour"]').querySelector(".analytics-kpi-value").textContent,
    health: section.querySelector('[data-kpi="health-score"]').querySelector(".analytics-kpi-value").textContent,
    grade: section.querySelector(".analytics-grade-badge").textContent,
    delta: section.querySelector('[data-kpi="period-delta"]').querySelector(".analytics-kpi-value").textContent,
    trend: section.querySelector(".analytics-trend-badge").textContent,
  };

  // Click 7d button
  const btn7d = section.querySelector('button[data-window="7d"]');
  btn7d.click();
  const pressedAfter7d = buttons.map((b) => b.getAttribute("aria-pressed"));

  // Programmatic setWindow("30d") and invalid window
  const set30dOk = panel.setWindow("30d");
  const setInvalidOk = panel.setWindow("999y");
  const currentWindow = panel.getWindow();
  const summarySnapshot = panel.getSummary();

  // Destroy and verify cleanup
  panel.destroy();
  const childCountAfterDestroy = container.childNodes.length;
  btn7d.click();

  console.log(JSON.stringify({
    initialRole,
    initialAriaLabel,
    buttonWindows,
    initialPressed,
    emptyChartMessage,
    svgNamespace: svg.namespaceURI,
    barCount: bars.length,
    barNamespaces: bars.map((b) => b.namespaceURI),
    barHeights: bars.map((b) => Number(b.getAttribute("height"))),
    kpiValues,
    pressedAfter7d,
    set30dOk,
    setInvalidOk,
    currentWindow,
    windowEvents,
    summarySnapshot,
    childCountAfterDestroy,
  }));
} else if (mode === "panel_xss") {
  const { api, doc } = loadBrowserApi();
  const container = doc.createElement("div");
  const panel = api.createAnalyticsPanel(container);

  const payload1 = "<script>alert('xss')</script>";
  const payload2 = '<img src=x onerror="alert(1)">';

  panel.update({
    hourly: [
      { label: payload1, count: 10 },
      { label: payload2, count: 25 },
    ],
    peakHours: [{ label: payload2, count: 25 }],
    healthScore: 78,
    comparison: { current: 35, previous: 30 },
  });

  const section = container.querySelector("section");
  const peakText = section.querySelector('[data-kpi="peak-hour"]').querySelector(".analytics-kpi-value").textContent;
  const chartLabels = section.querySelectorAll(".analytics-chart-label").map((n) => n.textContent);
  const scriptTags = section.querySelectorAll("script").length;
  const imgTags = section.querySelectorAll("img").length;

  console.log(JSON.stringify({
    peakText,
    chartLabels,
    scriptTags,
    imgTags,
  }));
} else {
  throw new Error("Unknown mode: " + mode);
}
"""


def _run_node(mode: str) -> dict:
    node = shutil.which("node")
    assert node is not None, "Node.js is required to run JS analytics panel tests"
    proc = subprocess.run(
        [node, "-e", NODE_HARNESS, str(JS_PATH), mode],
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
    )
    assert proc.returncode == 0, f"Node harness failed ({mode}):\nSTDOUT: {proc.stdout}\nSTDERR: {proc.stderr}"
    return json.loads(proc.stdout)


def test_module_exports_in_browser_and_commonjs_vm() -> None:
    result = _run_node("exports")
    assert result["browserHasCompute"] is True
    assert result["browserHasCreate"] is True
    assert result["cjsHasCompute"] is True
    assert result["cjsHasCreate"] is True
    assert result["validWindows"] == ["24h", "7d", "30d"]


def test_compute_analytics_summary_normal_empty_partial_and_deltas() -> None:
    data = _run_node("summary_cases")

    normal = data["normal"]
    assert normal["totalVehicles"] == 540
    assert normal["averageHourlyThroughput"] == 180
    assert normal["peakHourLabel"] == "17:00"
    assert normal["peakHourCount"] == 310
    assert normal["healthScore"] == 86
    assert normal["healthGrade"] == "B"
    assert normal["deltaPct"] == 20
    assert normal["deltaLabel"] == "+20.0%"
    assert normal["trend"] == "up"

    for empty_case in (data["empty"], data["nullInput"]):
        assert empty_case["totalVehicles"] == 0
        assert empty_case["averageHourlyThroughput"] == 0
        assert empty_case["peakHourLabel"] == "—"
        assert empty_case["peakHourCount"] == 0
        assert empty_case["healthScore"] is None
        assert empty_case["healthGrade"] == "N/A"
        assert empty_case["deltaPct"] is None
        assert empty_case["trend"] == "flat"

    partial = data["partial"]
    assert partial["totalVehicles"] == 50
    assert partial["averageHourlyThroughput"] == 12.5
    assert partial["peakHourLabel"] == "07:00"
    assert partial["peakHourCount"] == 50
    assert partial["healthScore"] is None
    assert partial["healthGrade"] == "N/A"

    # Zero-baseline delta handling (no NaN or Infinity)
    zero_up = data["zeroBaselineUp"]
    assert zero_up["deltaPct"] is None
    assert zero_up["trend"] == "up"
    assert zero_up["deltaLabel"] == "New"

    zero_flat = data["zeroBaselineFlat"]
    assert zero_flat["deltaPct"] == 0
    assert zero_flat["trend"] == "flat"
    assert zero_flat["deltaLabel"] == "0.0%"

    assert data["deltaDown"]["deltaPct"] == -20
    assert data["deltaDown"]["trend"] == "down"
    assert data["deltaDown"]["deltaLabel"] == "-20.0%"

    assert data["deltaFlat"]["deltaPct"] == 0
    assert data["deltaFlat"]["trend"] == "flat"


def test_compute_analytics_summary_health_grades_a_to_f() -> None:
    data = _run_node("summary_cases")
    by_input = {item["input"]: item for item in data["grades"]}

    assert by_input[100]["grade"] == "A"
    assert by_input[95]["grade"] == "A"
    assert by_input[90]["grade"] == "A"
    assert by_input[89.9]["grade"] == "B"
    assert by_input[80]["grade"] == "B"
    assert by_input[79.9]["grade"] == "C"
    assert by_input[70]["grade"] == "C"
    assert by_input[69.9]["grade"] == "D"
    assert by_input[60]["grade"] == "D"
    assert by_input[59.9]["grade"] == "F"
    assert by_input[0]["grade"] == "F"
    assert by_input[125] == {"input": 125, "score": 100, "grade": "A"}
    assert by_input[-10] == {"input": -10, "score": 0, "grade": "F"}
    assert by_input[None] == {"input": None, "score": None, "grade": "N/A"}


def test_create_analytics_panel_rendering_callbacks_and_destroy() -> None:
    res = _run_node("panel_lifecycle")

    assert res["initialRole"] == "region"
    assert res["initialAriaLabel"] == "Traffic Analytics"
    assert res["buttonWindows"] == ["24h", "7d", "30d"]
    assert res["initialPressed"] == ["true", "false", "false"]
    assert res["emptyChartMessage"] == "No hourly data available"

    assert res["svgNamespace"] == SVG_NS
    assert res["barCount"] == 3
    assert res["barNamespaces"] == [SVG_NS, SVG_NS, SVG_NS]
    assert all(h > 0 for h in res["barHeights"])

    assert res["kpiValues"]["total"] == "240"
    assert res["kpiValues"]["peak"] == "09:00"
    assert res["kpiValues"]["health"] == "92 / 100"
    assert res["kpiValues"]["grade"] == "Grade A"
    assert res["kpiValues"]["delta"] == "+20.0%"
    assert res["kpiValues"]["trend"] == "up"

    assert res["pressedAfter7d"] == ["false", "true", "false"]
    assert res["set30dOk"] is True
    assert res["setInvalidOk"] is False
    assert res["currentWindow"] == "30d"
    assert res["windowEvents"] == ["7d", "30d"]
    assert res["summarySnapshot"]["totalVehicles"] == 240
    assert res["childCountAfterDestroy"] == 0


def test_create_analytics_panel_xss_safe_text_rendering() -> None:
    res = _run_node("panel_xss")
    assert res["peakText"] == '<img src=x onerror="alert(1)">'
    assert "<script>alert('xss')</script>" in res["chartLabels"]
    assert '<img src=x onerror="alert(1)">' in res["chartLabels"]
    assert res["scriptTags"] == 0
    assert res["imgTags"] == 0


def test_static_csp_compliance_and_zero_cdn_urls() -> None:
    source = JS_PATH.read_text(encoding="utf-8")

    assert '"use strict";' in source or "'use strict';" in source

    forbidden_patterns = [
        r"\beval\s*\(",
        r"\bnew\s+Function\b",
        r"\binnerHTML\b",
        r"\bouterHTML\b",
        r"\binsertAdjacentHTML\b",
        r"\bdocument\.write\b",
        r"\bon(?:click|load|error|mouseover|focus|change|input)\s*=",
        r"cdn\.|unpkg\.com|jsdelivr\.net|cdnjs\.cloudflare\.com|fonts\.googleapis\.com",
        r"https://",
    ]
    for pattern in forbidden_patterns:
        assert re.search(pattern, source, flags=re.IGNORECASE) is None, (
            f"Forbidden CSP pattern matched in analytics_panel.js: {pattern}"
        )

    # Allow only the standard W3C SVG namespace URI for createElementNS
    http_urls = re.findall(r"http://[^\s'\"`)]+", source)
    assert all(url == SVG_NS for url in http_urls), f"Unexpected external HTTP URLs: {http_urls}"
