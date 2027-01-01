"""Unit, mock-DOM, and static CSP tests for dashboard/static/js/zone_calibration_editor.js."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
EDITOR_JS = ROOT / "dashboard" / "static" / "js" / "zone_calibration_editor.js"

NODE_AVAILABLE = shutil.which("node") is not None
requires_node = pytest.mark.skipif(not NODE_AVAILABLE, reason="node runtime not available")


def _run_node(script: str) -> dict:
    """Execute a Node.js script and return its parsed JSON stdout."""
    result = subprocess.run(
        ["node", "-e", script],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert result.returncode == 0, (
        f"Node script failed (rc={result.returncode}):\n"
        f"STDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}"
    )
    return json.loads(result.stdout)


def test_editor_file_exists_and_passes_static_csp_checks():
    assert EDITOR_JS.is_file(), f"Missing {EDITOR_JS}"
    source = EDITOR_JS.read_text(encoding="utf-8")

    # Strict mode inside an IIFE with browser + CommonJS/vm exports
    assert '"use strict"' in source or "'use strict'" in source
    assert "TrafficZoneCalibrationEditor" in source
    assert "module.exports" in source
    assert "createElementNS" in source

    # Forbidden CSP / XSS / external-dependency patterns
    forbidden_patterns = [
        (r"\beval\s*\(", "eval() is forbidden under strict CSP"),
        (r"\bnew\s+Function\s*\(", "new Function() is forbidden under strict CSP"),
        (r"\.innerHTML\b", "innerHTML is forbidden under strict CSP"),
        (r"\.outerHTML\b", "outerHTML is forbidden under strict CSP"),
        (r"\binsertAdjacentHTML\b", "insertAdjacentHTML is forbidden under strict CSP"),
        (r"\bdocument\.write\b", "document.write is forbidden under strict CSP"),
        (r"\bon(?:click|load|error|change|input|keydown|mousedown|pointerdown)\s*=", "inline handlers are forbidden"),
        (r"https?://(?!www\.w3\.org/2000/svg)", "external/CDN URLs are forbidden"),
    ]
    for pattern, message in forbidden_patterns:
        assert not re.search(pattern, source, flags=re.IGNORECASE), message


@requires_node
def test_dual_environment_exports_in_vm():
    script = f"""
const fs = require("fs");
const vm = require("vm");
const code = fs.readFileSync({json.dumps(str(EDITOR_JS))}, "utf8");

// 1. Browser-like window sandbox
const browserCtx = {{ window: {{}} }};
vm.runInNewContext(code, browserCtx);

// 2. CommonJS module.exports sandbox
const cjsCtx = {{ module: {{ exports: {{}} }} }};
cjsCtx.exports = cjsCtx.module.exports;
vm.runInNewContext(code, cjsCtx);

const expected = [
  "polygonArea",
  "segmentsIntersect",
  "isSelfIntersecting",
  "validateCalibration",
  "createZoneCalibrationEditor",
  "mountZoneCalibrationEditor",
];

const browserKeys = Object.keys(browserCtx.window.TrafficZoneCalibrationEditor || {{}}).sort();
const cjsKeys = Object.keys(cjsCtx.module.exports || {{}}).sort();

console.log(JSON.stringify({{
  expected: expected.sort(),
  browserKeys,
  cjsKeys,
}}));
"""
    out = _run_node(script)
    assert out["browserKeys"] == out["expected"]
    assert out["cjsKeys"] == out["expected"]


@requires_node
def test_geometry_helpers_polygon_area_and_self_intersection():
    script = f"""
const fs = require("fs");
const vm = require("vm");
const code = fs.readFileSync({json.dumps(str(EDITOR_JS))}, "utf8");
const ctx = {{ module: {{ exports: {{}} }} }};
vm.runInNewContext(code, ctx);
const api = ctx.module.exports;

const unitSquare = [[0, 0], [1, 0], [1, 1], [0, 1]];
const halfRect = [[0.1, 0.2], [0.6, 0.2], [0.6, 0.6], [0.1, 0.6]];
const rightTriangle = [[0, 0], [0.5, 0], [0, 0.4]];
const objSquare = [{{ x: 0, y: 0 }}, {{ x: 0.5, y: 0 }}, {{ x: 0.5, y: 0.5 }}, {{ x: 0, y: 0.5 }}];
const bowtie = [[0.1, 0.1], [0.9, 0.9], [0.9, 0.1], [0.1, 0.9]];
const concaveL = [[0.1, 0.1], [0.6, 0.1], [0.6, 0.3], [0.3, 0.3], [0.3, 0.7], [0.1, 0.7]];

console.log(JSON.stringify({{
  unitSquareArea: api.polygonArea(unitSquare),
  halfRectArea: api.polygonArea(halfRect),
  rightTriangleArea: api.polygonArea(rightTriangle),
  objSquareArea: api.polygonArea(objSquare),
  twoPointsArea: api.polygonArea([[0, 0], [1, 1]]),
  emptyArea: api.polygonArea([]),
  invalidArea: api.polygonArea([[0, 0], [NaN, 1], [1, 1]]),

  crossing: api.segmentsIntersect([0, 0], [1, 1], [0, 1], [1, 0]),
  disjoint: api.segmentsIntersect([0, 0], [0.4, 0], [0.6, 0], [1, 0]),
  collinearOverlap: api.segmentsIntersect([0, 0], [0.6, 0], [0.4, 0], [1, 0]),
  touchEndpoint: api.segmentsIntersect([0, 0], [0.5, 0.5], [0.5, 0.5], [1, 0]),

  squareSelfIntersecting: api.isSelfIntersecting(unitSquare),
  bowtieSelfIntersecting: api.isSelfIntersecting(bowtie),
  triangleSelfIntersecting: api.isSelfIntersecting(rightTriangle),
  concaveSelfIntersecting: api.isSelfIntersecting(concaveL),
}}));
"""
    out = _run_node(script)
    assert out["unitSquareArea"] == pytest.approx(1.0)
    assert out["halfRectArea"] == pytest.approx(0.2)
    assert out["rightTriangleArea"] == pytest.approx(0.1)
    assert out["objSquareArea"] == pytest.approx(0.25)
    assert out["twoPointsArea"] == 0
    assert out["emptyArea"] == 0
    assert out["invalidArea"] == 0

    assert out["crossing"] is True
    assert out["disjoint"] is False
    assert out["collinearOverlap"] is True
    assert out["touchEndpoint"] is True

    assert out["squareSelfIntersecting"] is False
    assert out["bowtieSelfIntersecting"] is True
    assert out["triangleSelfIntersecting"] is False
    assert out["concaveSelfIntersecting"] is False


@requires_node
def test_validate_calibration_cases():
    script = f"""
const fs = require("fs");
const vm = require("vm");
const code = fs.readFileSync({json.dumps(str(EDITOR_JS))}, "utf8");
const ctx = {{ module: {{ exports: {{}} }} }};
vm.runInNewContext(code, ctx);
const {{ validateCalibration }} = ctx.module.exports;

const validConfig = {{
  lanes: {{
    north: [[0.2, 0.2], [0.5, 0.2], [0.5, 0.6], [0.2, 0.6]],
    south: {{ region: [[0.5, 0.6], [0.8, 0.6], [0.8, 0.95], [0.5, 0.95]] }},
  }},
  stoplines: {{ north: 0.55, south: 0.65 }},
}};

const validNoStoplines = {{
  lanes: {{
    east: [[0.6, 0.3], [0.95, 0.3], [0.95, 0.7], [0.6, 0.7]],
  }},
}};

const outOfBounds = {{
  lanes: {{
    north: [[-0.1, 0.2], [0.5, 0.2], [0.5, 0.6], [0.2, 1.2]],
  }},
}};

const tooFewPoints = {{
  lanes: {{
    north: [[0.1, 0.1], [0.5, 0.5]],
  }},
}};

const selfIntersecting = {{
  lanes: {{
    north: [[0.1, 0.1], [0.8, 0.8], [0.8, 0.1], [0.1, 0.8]],
  }},
}};

const tinyArea = {{
  lanes: {{
    north: [[0.5, 0.5], [0.51, 0.5], [0.51, 0.51], [0.5, 0.51]],
  }},
}};

const invalidStopline = {{
  lanes: {{
    north: [[0.1, 0.1], [0.5, 0.1], [0.5, 0.5], [0.1, 0.5]],
  }},
  stoplines: {{ north: 1.5, south: -0.2 }},
}};

const nonFiniteCoord = {{
  lanes: {{
    north: [[0.1, 0.1], [Infinity, 0.1], [0.5, 0.5], [0.1, 0.5]],
  }},
}};

console.log(JSON.stringify({{
  validConfig: validateCalibration(validConfig),
  validNoStoplines: validateCalibration(validNoStoplines),
  outOfBounds: validateCalibration(outOfBounds),
  tooFewPoints: validateCalibration(tooFewPoints),
  selfIntersecting: validateCalibration(selfIntersecting),
  tinyArea: validateCalibration(tinyArea),
  invalidStopline: validateCalibration(invalidStopline),
  nonFiniteCoord: validateCalibration(nonFiniteCoord),
}}));
"""
    out = _run_node(script)
    assert out["validConfig"] == {"valid": True, "errors": []}
    assert out["validNoStoplines"] == {"valid": True, "errors": []}

    assert out["outOfBounds"]["valid"] is False
    assert any("out of bounds" in err for err in out["outOfBounds"]["errors"])

    assert out["tooFewPoints"]["valid"] is False
    assert any("at least 3 vertices" in err for err in out["tooFewPoints"]["errors"])

    assert out["selfIntersecting"]["valid"] is False
    assert any("self-intersecting" in err for err in out["selfIntersecting"]["errors"])

    assert out["tinyArea"]["valid"] is False
    assert any("area" in err for err in out["tinyArea"]["errors"])

    assert out["invalidStopline"]["valid"] is False
    assert len(out["invalidStopline"]["errors"]) == 2

    assert out["nonFiniteCoord"]["valid"] is False
    assert any("non-finite" in err for err in out["nonFiniteCoord"]["errors"])


@requires_node
def test_editor_mutations_clamping_undo_redo_subscribe_and_export():
    script = f"""
const fs = require("fs");
const vm = require("vm");
const code = fs.readFileSync({json.dumps(str(EDITOR_JS))}, "utf8");
const ctx = {{ module: {{ exports: {{}} }} }};
vm.runInNewContext(code, ctx);
const {{ createZoneCalibrationEditor }} = ctx.module.exports;

const editor = createZoneCalibrationEditor(
  {{
    lanes: {{
      north: [[0.2, 0.2], [0.5, 0.2], [0.5, 0.5]],
      south: [[0.5, 0.6], [0.8, 0.6], [0.8, 0.9], [0.5, 0.9]],
    }},
    stoplines: {{ north: 0.45 }},
  }},
  {{ maxHistory: 3 }}
);

const notifications = [];
const unsubscribe = editor.subscribe((st) => {{
  notifications.push({{
    activeLane: st.activeLane,
    northLen: st.lanes.north.length,
    canUndo: st.canUndo,
    canRedo: st.canRedo,
  }});
}});

const initialActive = editor.getActiveLane();
editor.setActiveLane("south");
const afterSelect = editor.getActiveLane();

// Cannot remove when lane already has 3 vertices
const removedAtMin = editor.removeVertex("north", 0);

// Add vertex, then move with out-of-bounds clamping
editor.addVertex("north", [0.2, 0.5]);
const movedClamped = editor.moveVertex("north", 3, [-0.5, 1.8]);

// Remove vertex (4 -> 3) succeeds
const removedFromFour = editor.removeVertex("north", 3);

// Undo restores the 4th vertex at clamped [0, 1]
const undo1 = editor.undo();
const afterUndo1 = editor.getState().lanes.north;

// Redo removes it again
const redo1 = editor.redo();
const afterRedo1 = editor.getState().lanes.north;

// Set stopline with clamping and verify maxHistory cap (3)
editor.setStopline("south", 1.4);
editor.setStopline("south", 0.72);
editor.setStopline("south", 0.68);
editor.setStopline("south", 0.64);
let undoCount = 0;
while (editor.undo()) {{
  undoCount += 1;
}}

// Unsubscribe stops further notifications
const countBeforeUnsub = notifications.length;
unsubscribe();
editor.setStopline("north", 0.5);
const countAfterUnsub = notifications.length;

const exported = JSON.parse(editor.exportJSON());
const validation = editor.validate();

console.log(JSON.stringify({{
  initialActive,
  afterSelect,
  removedAtMin,
  movedClamped,
  removedFromFour,
  undo1,
  afterUndo1,
  redo1,
  afterRedo1,
  undoCount,
  countBeforeUnsub,
  countAfterUnsub,
  exported,
  validation,
}}));
"""
    out = _run_node(script)
    assert out["initialActive"] == "north"
    assert out["afterSelect"] == "south"
    assert out["removedAtMin"] is False
    assert out["movedClamped"] == [0, 1]
    assert out["removedFromFour"] is True
    assert out["undo1"] is True
    assert len(out["afterUndo1"]) == 4
    assert out["afterUndo1"][3] == [0, 1]
    assert out["redo1"] is True
    assert len(out["afterRedo1"]) == 3
    assert out["undoCount"] == 3  # Bounded by maxHistory: 3
    assert out["countBeforeUnsub"] > 0
    assert out["countAfterUnsub"] == out["countBeforeUnsub"]
    assert out["exported"]["stoplines"]["north"] == pytest.approx(0.5)
    assert out["validation"] == {"valid": True, "errors": []}


@requires_node
def test_mount_zone_calibration_editor_with_mock_svg_dom():
    script = f"""
const fs = require("fs");
const vm = require("vm");
const code = fs.readFileSync({json.dumps(str(EDITOR_JS))}, "utf8");

let createElementNSCalls = 0;
let forbiddenInnerHtmlWrites = 0;

function createMockNode(tagName, namespaceURI) {{
  const attrs = {{}};
  const listeners = {{}};
  const node = {{
    tagName,
    namespaceURI: namespaceURI || null,
    parentNode: null,
    children: [],
    get firstChild() {{
      return this.children.length > 0 ? this.children[0] : null;
    }},
    set innerHTML(_val) {{
      forbiddenInnerHtmlWrites += 1;
    }},
    setAttribute(name, value) {{
      attrs[name] = String(value);
    }},
    getAttribute(name) {{
      return Object.prototype.hasOwnProperty.call(attrs, name) ? attrs[name] : null;
    }},
    appendChild(child) {{
      child.parentNode = this;
      this.children.push(child);
      return child;
    }},
    removeChild(child) {{
      const idx = this.children.indexOf(child);
      if (idx !== -1) {{
        this.children.splice(idx, 1);
        child.parentNode = null;
      }}
      return child;
    }},
    addEventListener(type, fn) {{
      if (!listeners[type]) listeners[type] = [];
      listeners[type].push(fn);
    }},
    removeEventListener(type, fn) {{
      if (!listeners[type]) return;
      const idx = listeners[type].indexOf(fn);
      if (idx !== -1) listeners[type].splice(idx, 1);
    }},
    dispatchEvent(type, evt) {{
      const list = (listeners[type] || []).slice();
      for (const fn of list) fn(evt || {{}});
    }},
    getBoundingClientRect() {{
      return {{ left: 100, top: 50, width: 640, height: 360 }};
    }},
  }};
  return node;
}}

function findAll(node, predicate, acc) {{
  const out = acc || [];
  if (predicate(node)) out.push(node);
  for (const child of node.children) findAll(child, predicate, out);
  return out;
}}

const mockDocument = {{
  createElementNS(ns, tag) {{
    createElementNSCalls += 1;
    return createMockNode(tag, ns);
  }},
}};

const ctx = {{
  document: mockDocument,
  window: {{}},
  module: {{ exports: {{}} }},
}};
vm.runInNewContext(code, ctx);

const api = ctx.window.TrafficZoneCalibrationEditor;
const editor = api.createZoneCalibrationEditor({{
  lanes: {{
    north: [[0.2, 0.2], [0.5, 0.2], [0.5, 0.5], [0.2, 0.5]],
    south: [[0.5, 0.6], [0.8, 0.6], [0.8, 0.9], [0.5, 0.9]],
  }},
  stoplines: {{ north: 0.5 }},
}});

const container = createMockNode("div");
container.ownerDocument = mockDocument;

const mounted = api.mountZoneCalibrationEditor(container, editor, {{
  width: 640,
  height: 360,
}});

const svg = mounted.svg;
const polygons = findAll(svg, (n) => n.tagName === "polygon");
const handles = findAll(svg, (n) => n.tagName === "circle" && n.getAttribute("role") === "slider");
const stoplines = findAll(svg, (n) => n.tagName === "line" && n.getAttribute("data-stopline-lane"));

// Keyboard arrow nudge on north vertex 0: ArrowRight (+0.01) then Shift+ArrowDown (+0.05)
let prevented = 0;
handles[0].dispatchEvent("keydown", {{
  key: "ArrowRight",
  shiftKey: false,
  preventDefault() {{ prevented += 1; }},
}});
const handlesAfterRight = findAll(svg, (n) => n.tagName === "circle" && n.getAttribute("role") === "slider");
handlesAfterRight[0].dispatchEvent("keydown", {{
  key: "ArrowDown",
  shiftKey: true,
  preventDefault() {{ prevented += 1; }},
}});
const afterKeyNudge = editor.getState().lanes.north[0];

// Pointer drag on north vertex 1 -> clientX=100+320 (0.5), clientY=50+180 (0.5)
const handlesBeforeDrag = findAll(svg, (n) => n.tagName === "circle" && n.getAttribute("role") === "slider");
handlesBeforeDrag[1].dispatchEvent("pointerdown", {{ preventDefault() {{}} }});
svg.dispatchEvent("pointermove", {{ clientX: 420, clientY: 230 }});
svg.dispatchEvent("pointerup", {{}});
const afterDrag = editor.getState().lanes.north[1];

// Click south polygon to change active lane
const southPoly = findAll(svg, (n) => n.tagName === "polygon" && n.getAttribute("data-lane") === "south")[0];
southPoly.dispatchEvent("click", {{}});
const activeAfterClick = editor.getActiveLane();

// Destroy removes SVG and unsubscribes
const childCountBeforeDestroy = container.children.length;
mounted.destroy();
const childCountAfterDestroy = container.children.length;

console.log(JSON.stringify({{
  createElementNSCalls,
  forbiddenInnerHtmlWrites,
  svgNamespace: svg.namespaceURI,
  viewBox: svg.getAttribute("viewBox"),
  polygonCount: polygons.length,
  handleCount: handles.length,
  stoplineCount: stoplines.length,
  stoplineY1: stoplines[0].getAttribute("y1"),
  firstHandleAriaLabel: handles[0].getAttribute("aria-label"),
  firstHandleTabIndex: handles[0].getAttribute("tabindex"),
  prevented,
  afterKeyNudge,
  afterDrag,
  activeAfterClick,
  childCountBeforeDestroy,
  childCountAfterDestroy,
}}));
"""
    out = _run_node(script)
    assert out["createElementNSCalls"] > 0
    assert out["forbiddenInnerHtmlWrites"] == 0
    assert out["svgNamespace"] == "http://www.w3.org/2000/svg"
    assert out["viewBox"] == "0 0 640 360"
    assert out["polygonCount"] == 2
    assert out["handleCount"] == 8
    assert out["stoplineCount"] == 1
    assert out["stoplineY1"] == "180.00"
    assert out["firstHandleAriaLabel"] == "Lane north vertex 1"
    assert out["firstHandleTabIndex"] == "0"
    assert out["prevented"] == 2
    assert out["afterKeyNudge"][0] == pytest.approx(0.21)
    assert out["afterKeyNudge"][1] == pytest.approx(0.25)
    assert out["afterDrag"][0] == pytest.approx(0.5)
    assert out["afterDrag"][1] == pytest.approx(0.5)
    assert out["activeAfterClick"] == "south"
    assert out["childCountBeforeDestroy"] == 1
    assert out["childCountAfterDestroy"] == 0
