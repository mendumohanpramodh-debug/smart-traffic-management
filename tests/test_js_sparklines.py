from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SPARKLINES_JS = REPO_ROOT / "dashboard" / "static" / "js" / "sparklines.js"


def _run_node(script: str) -> dict:
    """Execute a small Node.js harness and parse its JSON stdout."""
    proc = subprocess.run(
        ["node", "-e", script],
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
    )
    assert proc.returncode == 0, f"Node failed ({proc.returncode}): {proc.stderr}"
    return json.loads(proc.stdout)


def _node_load_in_vm(body_js: str) -> dict:
    """Load sparklines.js into a Node vm sandbox with mock DOM + window + module."""
    js_path = json.dumps(str(SPARKLINES_JS))
    harness = f"""
const fs = require("fs");
const vm = require("vm");

const code = fs.readFileSync({js_path}, "utf8");

class MockElement {{
  constructor(tag, namespaceURI = null, ownerDocument = null) {{
    this.tagName = tag;
    this.namespaceURI = namespaceURI;
    this.ownerDocument = ownerDocument;
    this.attributes = {{}};
    this.children = [];
    this.textContent = "";
    this.parentNode = null;
  }}
  setAttribute(name, value) {{
    this.attributes[name] = String(value);
  }}
  getAttribute(name) {{
    return Object.prototype.hasOwnProperty.call(this.attributes, name)
      ? this.attributes[name]
      : null;
  }}
  appendChild(child) {{
    child.parentNode = this;
    this.children.push(child);
    return child;
  }}
  removeChild(child) {{
    const idx = this.children.indexOf(child);
    if (idx >= 0) {{
      this.children.splice(idx, 1);
      child.parentNode = null;
    }}
    return child;
  }}
  get firstChild() {{
    return this.children.length > 0 ? this.children[0] : null;
  }}
  toJSON() {{
    return {{
      tagName: this.tagName,
      namespaceURI: this.namespaceURI,
      attributes: this.attributes,
      textContent: this.textContent,
      children: this.children.map((c) => c.toJSON()),
    }};
  }}
}}

const mockDocument = {{
  createElementNS(ns, tag) {{
    return new MockElement(tag, ns, mockDocument);
  }},
  createElement(tag) {{
    return new MockElement(tag, null, mockDocument);
  }},
}};

const sandbox = {{
  window: {{}},
  document: mockDocument,
  module: {{ exports: {{}} }},
  MockElement,
}};
sandbox.exports = sandbox.module.exports;

vm.runInNewContext(code, sandbox, {{ filename: "sparklines.js" }});

const api = sandbox.module.exports;
const windowApi = sandbox.window.TrafficSparklines;
const result = (() => {{
{body_js}
}})();
process.stdout.write(JSON.stringify(result));
"""
    return _run_node(harness)


def test_exports_available_in_window_and_module():
    data = _node_load_in_vm(
        """
        return {
          hasWindowApi: Boolean(windowApi),
          sameExport: api === windowApi,
          keys: Object.keys(api).sort(),
        };
        """
    )
    assert data["hasWindowApi"] is True
    assert data["sameExport"] is True
    assert data["keys"] == [
        "computeBarSeries",
        "computeSparklinePoints",
        "renderBarChart",
        "renderSparkline",
    ]


def test_compute_sparkline_points_normal_series():
    data = _node_load_in_vm(
        """
        return api.computeSparklinePoints([10, 20, 40, 30], {
          width: 160,
          height: 40,
          padding: 4,
        });
        """
    )
    assert data["min"] == 10
    assert data["max"] == 40
    assert data["latest"] == 30
    assert len(data["points"]) == 4

    pts = data["points"]
    # First point at min -> bottom (height - padding = 36), left (padding = 4)
    assert pts[0]["x"] == 4
    assert pts[0]["y"] == 36
    # Third point at max -> top (padding = 4)
    assert pts[2]["y"] == 4
    # Last point at right edge (width - padding = 156)
    assert pts[-1]["x"] == 156

    for pt in pts:
        assert 4 <= pt["x"] <= 156
        assert 4 <= pt["y"] <= 36

    assert len(data["polyline"].split(" ")) == 4
    assert data["areaPath"].startswith("M 4,36")
    assert data["areaPath"].endswith("Z")


def test_compute_sparkline_points_flat_series():
    data = _node_load_in_vm(
        """
        return api.computeSparklinePoints([7, 7, 7, 7], {
          width: 100,
          height: 40,
          padding: 4,
        });
        """
    )
    assert data["min"] == 7
    assert data["max"] == 7
    assert data["latest"] == 7
    assert len(data["points"]) == 4
    # Flat series should center vertically at padding + innerH / 2 = 20
    assert all(pt["y"] == 20 for pt in data["points"])
    assert data["points"][0]["x"] == 4
    assert data["points"][-1]["x"] == 96


def test_compute_sparkline_points_single_point():
    data = _node_load_in_vm(
        """
        return api.computeSparklinePoints([42], {
          width: 120,
          height: 40,
          padding: 4,
        });
        """
    )
    assert data["min"] == 42
    assert data["max"] == 42
    assert data["latest"] == 42
    assert len(data["points"]) == 1
    assert data["points"][0] == {"x": 60, "y": 20, "value": 42}
    assert data["polyline"] == "60,20"
    assert data["areaPath"] == ""


def test_compute_sparkline_points_empty_and_invalid():
    data = _node_load_in_vm(
        """
        return {
          empty: api.computeSparklinePoints([]),
          nullInput: api.computeSparklinePoints(null),
          allInvalid: api.computeSparklinePoints([NaN, Infinity, -Infinity, null, undefined, "abc", ""]),
        };
        """
    )
    for key in ("empty", "nullInput", "allInvalid"):
        res = data[key]
        assert res["points"] == []
        assert res["polyline"] == ""
        assert res["areaPath"] == ""
        assert res["min"] is None
        assert res["max"] is None
        assert res["latest"] is None


def test_compute_sparkline_points_filters_non_finite_values():
    data = _node_load_in_vm(
        """
        return api.computeSparklinePoints(
          [5, NaN, Infinity, -Infinity, null, undefined, "oops", 15, 25],
          { width: 108, height: 48, padding: 4 }
        );
        """
    )
    assert [p["value"] for p in data["points"]] == [5, 15, 25]
    assert data["min"] == 5
    assert data["max"] == 25
    assert data["latest"] == 25
    assert data["points"][0]["x"] == 4
    assert data["points"][1]["x"] == 54
    assert data["points"][2]["x"] == 104
    assert data["points"][0]["y"] == 44
    assert data["points"][1]["y"] == 24
    assert data["points"][2]["y"] == 4


def test_compute_sparkline_points_custom_min_max_and_clamping():
    data = _node_load_in_vm(
        """
        return api.computeSparklinePoints([-10, 50, 150], {
          width: 108,
          height: 108,
          padding: 4,
          min: 0,
          max: 100,
        });
        """
    )
    assert data["min"] == 0
    assert data["max"] == 100
    assert data["latest"] == 150
    pts = data["points"]
    # -10 clamped to 0 -> y = 104; 50 -> y = 54; 150 clamped to 100 -> y = 4
    assert pts[0]["y"] == 104
    assert pts[1]["y"] == 54
    assert pts[2]["y"] == 4
    for pt in pts:
        assert 4 <= pt["x"] <= 104
        assert 4 <= pt["y"] <= 104


def test_compute_bar_series_zero_values():
    data = _node_load_in_vm(
        """
        return api.computeBarSeries(
          [
            { label: "North", value: 0 },
            { label: "South", value: 0 },
          ],
          { width: 200, height: 60, gap: 4 }
        );
        """
    )
    assert len(data) == 2
    for bar in data:
        assert bar["value"] == 0
        assert bar["ratio"] == 0
        assert bar["height"] == 0
        assert bar["y"] == 60
        assert bar["width"] == 98
    assert data[0]["x"] == 0
    assert data[1]["x"] == 102


def test_compute_bar_series_unequal_counts_and_bounds():
    data = _node_load_in_vm(
        """
        return api.computeBarSeries(
          [
            { label: "North", value: 10 },
            { label: "South", value: 40 },
            { label: "East", value: 20 },
            { label: "West", value: -5 },
          ],
          { width: 200, height: 60, gap: 4 }
        );
        """
    )
    assert len(data) == 4
    # Max is South (40)
    assert data[1]["ratio"] == 1
    assert data[1]["height"] == 60
    assert data[1]["y"] == 0

    assert data[0]["ratio"] == pytest.approx(0.25)
    assert data[0]["height"] == pytest.approx(15)
    assert data[2]["ratio"] == pytest.approx(0.5)
    assert data[2]["height"] == pytest.approx(30)
    # Negative values sanitized to 0
    assert data[3]["value"] == 0
    assert data[3]["ratio"] == 0
    assert data[3]["height"] == 0

    for i, bar in enumerate(data):
        assert 0 <= bar["x"] <= 200
        assert 0 <= bar["x"] + bar["width"] <= 200.05
        assert 0 <= bar["y"] <= 60
        assert 0 <= bar["y"] + bar["height"] <= 60.05
        if i > 0:
            assert bar["x"] >= data[i - 1]["x"] + data[i - 1]["width"]


def test_compute_bar_series_empty():
    data = _node_load_in_vm(
        """
        return {
          empty: api.computeBarSeries([]),
          nullInput: api.computeBarSeries(null),
        };
        """
    )
    assert data["empty"] == []
    assert data["nullInput"] == []


def test_render_sparkline_accessible_svg_and_bounds():
    data = _node_load_in_vm(
        """
        const container = mockDocument.createElement("div");
        api.renderSparkline(container, [12, 18, 9, 24], {
          width: 160,
          height: 40,
          padding: 4,
          ariaLabel: "Vehicle throughput trend",
        });
        // Re-render to ensure previous SVG is replaced without leaking children
        api.renderSparkline(container, [10, 30, 20], {
          width: 160,
          height: 40,
          padding: 4,
          ariaLabel: "Updated throughput trend",
        });
        return container.toJSON();
        """
    )
    assert len(data["children"]) == 1
    svg = data["children"][0]
    assert svg["tagName"] == "svg"
    assert svg["namespaceURI"] == "http://www.w3.org/2000/svg"
    assert svg["attributes"]["role"] == "img"
    assert svg["attributes"]["aria-label"] == "Updated throughput trend"
    assert svg["attributes"]["viewBox"] == "0 0 160 40"

    tags = [c["tagName"] for c in svg["children"]]
    assert "title" in tags
    assert "path" in tags
    assert "polyline" in tags
    assert "circle" in tags

    polyline = next(c for c in svg["children"] if c["tagName"] == "polyline")
    coords = [
        tuple(float(v) for v in pair.split(","))
        for pair in polyline["attributes"]["points"].split(" ")
    ]
    assert len(coords) == 3
    for x, y in coords:
        assert 4 <= x <= 156
        assert 4 <= y <= 36

    dot = next(c for c in svg["children"] if c["tagName"] == "circle")
    assert 4 <= float(dot["attributes"]["cx"]) <= 156
    assert 4 <= float(dot["attributes"]["cy"]) <= 36


def test_render_bar_chart_accessible_svg_tooltips_and_bounds():
    data = _node_load_in_vm(
        """
        const container = mockDocument.createElement("div");
        api.renderBarChart(
          container,
          [
            { label: "Lane 1", value: 14 },
            { label: "Lane 2", value: 28 },
            { label: "Lane 3", value: 7 },
          ],
          { width: 200, height: 60, gap: 4 }
        );
        return container.toJSON();
        """
    )
    assert len(data["children"]) == 1
    svg = data["children"][0]
    assert svg["tagName"] == "svg"
    assert svg["namespaceURI"] == "http://www.w3.org/2000/svg"
    assert svg["attributes"]["role"] == "img"
    assert "Lane 1: 14" in svg["attributes"]["aria-label"]
    assert "Lane 2: 28" in svg["attributes"]["aria-label"]
    assert "Lane 3: 7" in svg["attributes"]["aria-label"]

    rects = [c for c in svg["children"] if c["tagName"] == "rect"]
    assert len(rects) == 3

    expected_tooltips = ["Lane 1: 14", "Lane 2: 28", "Lane 3: 7"]
    for rect, expected_tip in zip(rects, expected_tooltips):
        x = float(rect["attributes"]["x"])
        y = float(rect["attributes"]["y"])
        w = float(rect["attributes"]["width"])
        h = float(rect["attributes"]["height"])
        assert 0 <= x <= 200
        assert 0 <= x + w <= 200.05
        assert 0 <= y <= 60
        assert 0 <= y + h <= 60.05

        titles = [c for c in rect["children"] if c["tagName"] == "title"]
        assert len(titles) == 1
        assert titles[0]["textContent"] == expected_tip


def test_static_csp_and_zero_cdn_compliance():
    source = SPARKLINES_JS.read_text(encoding="utf-8")

    # Strict mode inside IIFE
    assert '"use strict"' in source or "'use strict'" in source

    # Only allowed URL is the W3C SVG XML namespace
    urls = re.findall(r"https?://[^\s'\"`<>]+", source)
    assert urls == ["http://www.w3.org/2000/svg"], f"Unexpected external URLs: {urls}"

    # Zero unsafe DOM / dynamic code execution sinks
    forbidden_patterns = [
        r"\binnerHTML\b",
        r"\bouterHTML\b",
        r"\binsertAdjacentHTML\b",
        r"\bdocument\.write\b",
        r"\beval\s*\(",
        r"\bnew\s+Function\b",
        r"\bon(?:click|load|error|mouseover|focus)\s*=",
    ]
    for pattern in forbidden_patterns:
        assert not re.search(pattern, source), f"Forbidden CSP pattern matched: {pattern}"
