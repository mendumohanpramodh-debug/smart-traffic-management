"""Node.js-backed unit and CSP tests for dashboard/static/js/intersection_map.js."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
JS_FILE = REPO_ROOT / "dashboard" / "static" / "js" / "intersection_map.js"
NODE_BIN = shutil.which("node")

# Lightweight mock DOM/SVG element factory shared by Node.js test scripts.
MOCK_DOM_JS = r"""
function createMockDocument() {
  function makeElement(ns, tag) {
    const attrs = Object.create(null);
    const listeners = Object.create(null);
    const el = {
      namespaceURI: ns,
      tagName: tag,
      attributes: attrs,
      children: [],
      parentNode: null,
      textContent: '',
      ownerDocument: null,
      setAttribute(name, value) {
        attrs[name] = String(value);
      },
      getAttribute(name) {
        return Object.prototype.hasOwnProperty.call(attrs, name) ? attrs[name] : null;
      },
      hasAttribute(name) {
        return Object.prototype.hasOwnProperty.call(attrs, name);
      },
      appendChild(child) {
        child.parentNode = el;
        el.children.push(child);
        return child;
      },
      removeChild(child) {
        const idx = el.children.indexOf(child);
        if (idx === -1) throw new Error('NotFoundError');
        el.children.splice(idx, 1);
        child.parentNode = null;
        return child;
      },
      addEventListener(type, fn) {
        if (!listeners[type]) listeners[type] = [];
        listeners[type].push(fn);
      },
      removeEventListener(type, fn) {
        if (!listeners[type]) return;
        listeners[type] = listeners[type].filter((f) => f !== fn);
      },
      dispatchEvent(type, eventObj) {
        const list = (listeners[type] || []).slice();
        list.forEach((fn) => fn(eventObj || { type }));
      },
      findAll(predicate) {
        const out = [];
        function walk(node) {
          if (predicate(node)) out.push(node);
          node.children.forEach(walk);
        }
        walk(el);
        return out;
      },
      findOne(predicate) {
        return el.findAll(predicate)[0] || null;
      },
    };
    return el;
  }

  let nsCallCount = 0;
  const doc = {
    createElementNS(ns, tag) {
      nsCallCount += 1;
      const el = makeElement(ns, tag);
      el.ownerDocument = doc;
      return el;
    },
    createElement(tag) {
      const el = makeElement('http://www.w3.org/1999/xhtml', tag);
      el.ownerDocument = doc;
      return el;
    },
    getCreateElementNSCount() {
      return nsCallCount;
    },
  };
  return doc;
}
"""


def _run_node(body: str) -> dict:
    if not NODE_BIN:
        pytest.skip("Node.js runtime not available")
    script = (
        "const fs = require('fs');\n"
        "const vm = require('vm');\n"
        f"const JS_PATH = {json.dumps(str(JS_FILE))};\n"
        "const CODE = fs.readFileSync(JS_PATH, 'utf8');\n"
        + MOCK_DOM_JS
        + "\n"
        + body
    )
    proc = subprocess.run(
        [NODE_BIN, "-e", script],
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
    )
    assert proc.returncode == 0, (
        f"Node.js test script failed (rc={proc.returncode}).\n"
        f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    )
    return json.loads(proc.stdout)


def test_exports_in_browser_window_and_node_vm():
    result = _run_node(
        """
        const browserSandbox = { window: {} };
        vm.runInNewContext(CODE, browserSandbox);

        const nodeSandbox = { module: { exports: {} } };
        vm.runInNewContext(CODE, nodeSandbox);

        const requiredMod = require(JS_PATH);

        console.log(JSON.stringify({
          windowHasApi: Boolean(browserSandbox.window.TrafficIntersectionMap),
          windowHasFactory: typeof browserSandbox.window.TrafficIntersectionMap.createIntersectionMap === 'function',
          windowHasHelper: typeof browserSandbox.window.TrafficIntersectionMap.computeApproachVisuals === 'function',
          vmHasFactory: typeof nodeSandbox.module.exports.createIntersectionMap === 'function',
          vmHasHelper: typeof nodeSandbox.module.exports.computeApproachVisuals === 'function',
          requireHasFactory: typeof requiredMod.createIntersectionMap === 'function',
          requireHasHelper: typeof requiredMod.computeApproachVisuals === 'function',
        }));
        """
    )
    assert all(result.values()), f"Unexpected export check result: {result}"


def test_compute_approach_visuals_green_yellow_red_mutual_exclusion():
    result = _run_node(
        """
        const mod = require(JS_PATH);
        const lanes = {
          lane_1: { count: 14, density: 'HIGH' },
          lane_2: { count: 3, density: 'LOW' },
          lane_3: { count: 0, density: 'CLEAR' },
          lane_4: { count: 8, density: 'MODERATE' },
        };
        const greenState = mod.computeApproachVisuals({
          lanes,
          activeLane: 'lane_1',
          phase: 'GREEN',
          remainingSeconds: 18,
          emergency: false,
          emergencyLane: null,
        });
        const yellowState = mod.computeApproachVisuals({
          lanes,
          activeLane: 'lane_2',
          phase: 'YELLOW',
          remainingSeconds: 3,
          emergency: false,
          emergencyLane: null,
        });
        const allRedState = mod.computeApproachVisuals({
          lanes,
          activeLane: 'lane_2',
          phase: 'ALL_RED',
          remainingSeconds: 1,
          emergency: false,
          emergencyLane: null,
        });
        console.log(JSON.stringify({ greenState, yellowState, allRedState }));
        """
    )

    green = result["greenState"]
    assert green["phase"] == "GREEN"
    assert green["totalVehicles"] == 25
    assert green["approaches"]["lane_1"]["signal"] == "GREEN"
    assert green["approaches"]["lane_1"]["shape"] == "triangle"
    assert green["approaches"]["lane_1"]["code"] == "G"
    for other in ("lane_2", "lane_3", "lane_4"):
        assert green["approaches"][other]["signal"] == "RED"
        assert green["approaches"][other]["shape"] == "octagon"
        assert green["approaches"][other]["code"] == "R"

    yellow = result["yellowState"]
    assert yellow["approaches"]["lane_2"]["signal"] == "YELLOW"
    assert yellow["approaches"]["lane_2"]["shape"] == "diamond"
    assert yellow["approaches"]["lane_2"]["code"] == "Y"
    for other in ("lane_1", "lane_3", "lane_4"):
        assert yellow["approaches"][other]["signal"] == "RED"

    # Distinct colors and shapes across GREEN / YELLOW / RED
    colors = {
        green["approaches"]["lane_1"]["color"],
        yellow["approaches"]["lane_2"]["color"],
        green["approaches"]["lane_3"]["color"],
    }
    shapes = {
        green["approaches"]["lane_1"]["shape"],
        yellow["approaches"]["lane_2"]["shape"],
        green["approaches"]["lane_3"]["shape"],
    }
    assert len(colors) == 3
    assert len(shapes) == 3

    all_red = result["allRedState"]
    assert all(
        all_red["approaches"][lid]["signal"] == "RED"
        for lid in ("lane_1", "lane_2", "lane_3", "lane_4")
    )


def test_compute_approach_visuals_emergency_and_edge_cases():
    result = _run_node(
        """
        const mod = require(JS_PATH);
        const emergencyExplicit = mod.computeApproachVisuals({
          lanes: {
            lane_1: { count: -5, density: 'low' },
            lane_3: { count: 9.8, density: 'CONGESTED' },
          },
          activeLane: 'lane_1',
          phase: 'GREEN',
          remainingSeconds: 25.2,
          emergency: true,
          emergencyLane: 'lane_3',
        });
        const emptyState = mod.computeApproachVisuals(null);
        const unknownLane = mod.computeApproachVisuals({
          activeLane: 'lane_99',
          phase: 'GREEN',
        });
        console.log(JSON.stringify({ emergencyExplicit, emptyState, unknownLane }));
        """
    )

    em = result["emergencyExplicit"]
    assert em["emergency"] is True
    assert em["emergencyLane"] == "lane_3"
    assert em["activeLane"] == "lane_3"
    assert em["remainingSeconds"] == 26
    assert em["approaches"]["lane_3"]["signal"] == "GREEN"
    assert em["approaches"]["lane_3"]["isEmergency"] is True
    assert em["approaches"]["lane_3"]["count"] == 9
    assert em["approaches"]["lane_1"]["signal"] == "RED"
    assert em["approaches"]["lane_1"]["isEmergency"] is False
    assert em["approaches"]["lane_1"]["count"] == 0
    assert em["approaches"]["lane_1"]["density"] == "LOW"

    empty = result["emptyState"]
    assert empty["phase"] == "ALL_RED"
    assert empty["emergency"] is False
    assert empty["totalVehicles"] == 0
    assert all(
        empty["approaches"][lid]["signal"] == "RED"
        for lid in ("lane_1", "lane_2", "lane_3", "lane_4")
    )

    unk = result["unknownLane"]
    assert unk["activeLane"] is None
    assert all(
        unk["approaches"][lid]["signal"] == "RED"
        for lid in ("lane_1", "lane_2", "lane_3", "lane_4")
    )


def test_create_intersection_map_svg_structure_and_in_place_render():
    result = _run_node(
        """
        const doc = createMockDocument();
        const sandbox = { window: {}, document: doc };
        vm.runInNewContext(CODE, sandbox);
        const api = sandbox.window.TrafficIntersectionMap;

        const container = doc.createElement('div');
        const map = api.createIntersectionMap(container);

        const nsCountAfterInit = doc.getCreateElementNSCount();
        const svgBefore = map.svg;
        const childCountBefore = svgBefore.children.length;

        map.render({
          lanes: {
            lane_1: { count: 10, density: 'HIGH' },
            lane_2: { count: 2, density: 'LOW' },
            lane_3: { count: 5, density: 'MODERATE' },
            lane_4: { count: 0, density: 'CLEAR' },
          },
          activeLane: 'lane_1',
          phase: 'GREEN',
          remainingSeconds: 15,
          emergency: false,
          emergencyLane: null,
        });

        map.render({
          lanes: {
            lane_1: { count: 11, density: 'HIGH' },
            lane_2: { count: 3, density: 'LOW' },
            lane_3: { count: 5, density: 'MODERATE' },
            lane_4: { count: 1, density: 'LOW' },
          },
          activeLane: 'lane_2',
          phase: 'YELLOW',
          remainingSeconds: 2,
          emergency: true,
          emergencyLane: 'lane_2',
        });

        const nsCountAfterRenders = doc.getCreateElementNSCount();
        const laneGroups = map.svg.findAll((el) => el.getAttribute('data-lane') !== null);

        console.log(JSON.stringify({
          svgNamespace: map.svg.namespaceURI,
          svgRole: map.svg.getAttribute('role'),
          containerChildren: container.children.length,
          sameSvgInstance: svgBefore === map.svg,
          sameChildCount: childCountBefore === map.svg.children.length,
          nsCountUnchanged: nsCountAfterInit === nsCountAfterRenders,
          laneIds: laneGroups.map((g) => g.getAttribute('data-lane')),
          laneRoles: laneGroups.map((g) => g.getAttribute('role')),
          laneTabIndices: laneGroups.map((g) => g.getAttribute('tabindex')),
        }));
        """
    )
    assert result["svgNamespace"] == "http://www.w3.org/2000/svg"
    assert result["svgRole"] == "img"
    assert result["containerChildren"] == 1
    assert result["sameSvgInstance"] is True
    assert result["sameChildCount"] is True
    assert result["nsCountUnchanged"] is True
    assert result["laneIds"] == ["lane_1", "lane_2", "lane_3", "lane_4"]
    assert result["laneRoles"] == ["button", "button", "button", "button"]
    assert result["laneTabIndices"] == ["0", "0", "0", "0"]


def test_render_updates_lamp_mutual_exclusion_and_lane_counts():
    result = _run_node(
        """
        const doc = createMockDocument();
        const api = require(JS_PATH);
        const container = doc.createElement('div');
        const map = api.createIntersectionMap(container, { document: doc });

        function snapshot() {
          const out = {};
          ['lane_1', 'lane_2', 'lane_3', 'lane_4'].forEach((id) => {
            const g = map.svg.findOne((el) => el.getAttribute('data-lane') === id);
            const lamp = g.findOne((el) => el.getAttribute('data-role') === 'signal-lamp');
            const shape = g.findOne((el) => el.getAttribute('data-role') === 'signal-shape');
            const sigText = g.findOne((el) => el.getAttribute('data-role') === 'signal-text');
            const countText = g.findOne((el) => el.getAttribute('data-role') === 'count-text');
            out[id] = {
              signal: g.getAttribute('data-signal'),
              lampFill: lamp.getAttribute('fill'),
              shape: shape.getAttribute('data-shape'),
              signalText: sigText.textContent,
              countText: countText.textContent,
            };
          });
          out.phaseText = map.svg.findOne((el) => el.getAttribute('data-role') === 'phase-text').textContent;
          out.timerText = map.svg.findOne((el) => el.getAttribute('data-role') === 'timer-text').textContent;
          return out;
        }

        map.render({
          lanes: {
            lane_1: { count: 12, density: 'HIGH' },
            lane_2: { count: 4, density: 'LOW' },
            lane_3: { count: 0, density: 'CLEAR' },
            lane_4: { count: 7, density: 'MODERATE' },
          },
          activeLane: 'lane_1',
          phase: 'GREEN',
          remainingSeconds: 20,
          emergency: false,
        });
        const s1 = snapshot();

        map.render({
          lanes: {
            lane_1: { count: 15, density: 'CONGESTED' },
            lane_2: { count: 9, density: 'MODERATE' },
            lane_3: { count: 1, density: 'LOW' },
            lane_4: { count: 6, density: 'MODERATE' },
          },
          activeLane: 'lane_4',
          phase: 'YELLOW',
          remainingSeconds: 3,
          emergency: false,
        });
        const s2 = snapshot();

        console.log(JSON.stringify({ s1, s2 }));
        """
    )

    s1 = result["s1"]
    assert s1["phaseText"] == "GREEN"
    assert s1["timerText"] == "20s"
    assert s1["lane_1"]["signal"] == "GREEN"
    assert s1["lane_1"]["shape"] == "triangle"
    assert s1["lane_1"]["signalText"] == "GREEN"
    assert s1["lane_1"]["countText"] == "12 · HIGH"
    assert s1["lane_2"]["countText"] == "4 · LOW"
    assert s1["lane_3"]["countText"] == "0 · CLEAR"
    assert s1["lane_4"]["countText"] == "7 · MODERATE"
    for other in ("lane_2", "lane_3", "lane_4"):
        assert s1[other]["signal"] == "RED"
        assert s1[other]["shape"] == "octagon"
        assert s1[other]["signalText"] == "RED"

    s2 = result["s2"]
    assert s2["phaseText"] == "YELLOW"
    assert s2["timerText"] == "3s"
    assert s2["lane_4"]["signal"] == "YELLOW"
    assert s2["lane_4"]["shape"] == "diamond"
    assert s2["lane_4"]["signalText"] == "YELLOW"
    assert s2["lane_1"]["signal"] == "RED"
    assert s2["lane_1"]["countText"] == "15 · CONGESTED"
    assert s2["lane_2"]["countText"] == "9 · MODERATE"
    assert s2["lane_3"]["countText"] == "1 · LOW"


def test_render_emergency_highlight_ring_and_banner():
    result = _run_node(
        """
        const doc = createMockDocument();
        const api = require(JS_PATH);
        const container = doc.createElement('div');
        const map = api.createIntersectionMap(container, { document: doc });

        function emSnapshot() {
          const ring = map.svg.findOne((el) => el.getAttribute('data-role') === 'emergency-ring');
          const banner = map.svg.findOne((el) => el.getAttribute('data-role') === 'emergency-banner');
          const bannerText = map.svg.findOne((el) => el.getAttribute('data-role') === 'emergency-banner-text');
          const lane3 = map.svg.findOne((el) => el.getAttribute('data-lane') === 'lane_3');
          const lane3Ring = lane3.findOne((el) => el.getAttribute('data-role') === 'approach-emergency-ring');
          return {
            svgEmergency: map.svg.getAttribute('data-emergency'),
            ringVisibility: ring.getAttribute('visibility'),
            ringDisplay: ring.getAttribute('display'),
            bannerVisibility: banner.getAttribute('visibility'),
            bannerText: bannerText.textContent,
            lane3Emergency: lane3.getAttribute('data-emergency'),
            lane3RingVisibility: lane3Ring.getAttribute('visibility'),
          };
        }

        const before = emSnapshot();

        map.render({
          lanes: { lane_3: { count: 6, density: 'MODERATE' } },
          activeLane: 'lane_1',
          phase: 'GREEN',
          remainingSeconds: 30,
          emergency: true,
          emergencyLane: 'lane_3',
        });
        const during = emSnapshot();

        map.render({
          lanes: { lane_3: { count: 2, density: 'LOW' } },
          activeLane: 'lane_1',
          phase: 'GREEN',
          remainingSeconds: 12,
          emergency: false,
          emergencyLane: null,
        });
        const after = emSnapshot();

        console.log(JSON.stringify({ before, during, after }));
        """
    )

    assert result["before"]["svgEmergency"] == "false"
    assert result["before"]["ringVisibility"] == "hidden"
    assert result["before"]["bannerVisibility"] == "hidden"
    assert result["before"]["lane3RingVisibility"] == "hidden"

    assert result["during"]["svgEmergency"] == "true"
    assert result["during"]["ringVisibility"] == "visible"
    assert result["during"]["ringDisplay"] == "inline"
    assert result["during"]["bannerVisibility"] == "visible"
    assert "SOUTH" in result["during"]["bannerText"]
    assert "lane_3" in result["during"]["bannerText"]
    assert result["during"]["lane3Emergency"] == "true"
    assert result["during"]["lane3RingVisibility"] == "visible"

    assert result["after"]["svgEmergency"] == "false"
    assert result["after"]["ringVisibility"] == "hidden"
    assert result["after"]["bannerVisibility"] == "hidden"
    assert result["after"]["lane3Emergency"] == "false"
    assert result["after"]["lane3RingVisibility"] == "hidden"


def test_click_and_keyboard_lane_selection_callbacks():
    result = _run_node(
        """
        const doc = createMockDocument();
        const api = require(JS_PATH);
        const container = doc.createElement('div');
        const selected = [];
        const map = api.createIntersectionMap(container, {
          document: doc,
          onLaneSelect(laneId) {
            selected.push(laneId);
          },
        });

        const lane1 = map.svg.findOne((el) => el.getAttribute('data-lane') === 'lane_1');
        const lane2 = map.svg.findOne((el) => el.getAttribute('data-lane') === 'lane_2');
        const lane3 = map.svg.findOne((el) => el.getAttribute('data-lane') === 'lane_3');

        lane1.dispatchEvent('click', { type: 'click' });
        const afterClick = map.getSelectedLane();
        const lane1Pressed = lane1.getAttribute('aria-pressed');

        let enterPrevented = false;
        lane2.dispatchEvent('keydown', {
          type: 'keydown',
          key: 'Enter',
          preventDefault() { enterPrevented = true; },
        });
        const afterEnter = map.getSelectedLane();

        let spacePrevented = false;
        lane3.dispatchEvent('keydown', {
          type: 'keydown',
          key: ' ',
          preventDefault() { spacePrevented = true; },
        });
        const afterSpace = map.getSelectedLane();

        // Ignored key should not trigger callback
        let escapePrevented = false;
        lane1.dispatchEvent('keydown', {
          type: 'keydown',
          key: 'Escape',
          preventDefault() { escapePrevented = true; },
        });

        console.log(JSON.stringify({
          selected,
          afterClick,
          lane1Pressed,
          enterPrevented,
          afterEnter,
          spacePrevented,
          afterSpace,
          escapePrevented,
          lane1PressedFinal: lane1.getAttribute('aria-pressed'),
          lane3PressedFinal: lane3.getAttribute('aria-pressed'),
        }));
        """
    )

    assert result["selected"] == ["lane_1", "lane_2", "lane_3"]
    assert result["afterClick"] == "lane_1"
    assert result["lane1Pressed"] == "true"
    assert result["enterPrevented"] is True
    assert result["afterEnter"] == "lane_2"
    assert result["spacePrevented"] is True
    assert result["afterSpace"] == "lane_3"
    assert result["escapePrevented"] is False
    assert result["lane1PressedFinal"] == "false"
    assert result["lane3PressedFinal"] == "true"


def test_aria_label_updates_dynamically():
    result = _run_node(
        """
        const doc = createMockDocument();
        const api = require(JS_PATH);
        const container = doc.createElement('div');
        const map = api.createIntersectionMap(container, { document: doc });

        map.render({
          lanes: {
            lane_1: { count: 8, density: 'MODERATE' },
            lane_2: { count: 1, density: 'LOW' },
            lane_3: { count: 0, density: 'CLEAR' },
            lane_4: { count: 3, density: 'LOW' },
          },
          activeLane: 'lane_1',
          phase: 'GREEN',
          remainingSeconds: 14,
          emergency: false,
        });
        const normalRootAria = map.svg.getAttribute('aria-label');
        const lane1Aria = map.svg.findOne((el) => el.getAttribute('data-lane') === 'lane_1').getAttribute('aria-label');
        const lane2Aria = map.svg.findOne((el) => el.getAttribute('data-lane') === 'lane_2').getAttribute('aria-label');

        map.render({
          lanes: {
            lane_1: { count: 2, density: 'LOW' },
            lane_2: { count: 0, density: 'CLEAR' },
            lane_3: { count: 5, density: 'MODERATE' },
            lane_4: { count: 4, density: 'LOW' },
          },
          activeLane: 'lane_4',
          phase: 'GREEN',
          remainingSeconds: 29,
          emergency: true,
          emergencyLane: 'lane_4',
        });
        const emergencyRootAria = map.svg.getAttribute('aria-label');
        const lane4EmergencyAria = map.svg.findOne((el) => el.getAttribute('data-lane') === 'lane_4').getAttribute('aria-label');

        console.log(JSON.stringify({
          normalRootAria,
          lane1Aria,
          lane2Aria,
          emergencyRootAria,
          lane4EmergencyAria,
        }));
        """
    )

    assert "Phase GREEN on North (lane_1)" in result["normalRootAria"]
    assert "14s remaining" in result["normalRootAria"]
    assert "12 total" in result["normalRootAria"]
    assert "North 8" in result["normalRootAria"]

    assert "North approach (lane_1): GREEN, 8 vehicles, MODERATE density" == result["lane1Aria"]
    assert "East approach (lane_2): RED, 1 vehicle, LOW density" == result["lane2Aria"]

    assert "Emergency corridor active on West (lane_4)" in result["emergencyRootAria"]
    assert "29s remaining" in result["emergencyRootAria"]
    assert "11 total" in result["emergencyRootAria"]
    assert "emergency priority" in result["lane4EmergencyAria"]


def test_destroy_cleans_up_listeners_and_detaches_svg():
    result = _run_node(
        """
        const doc = createMockDocument();
        const api = require(JS_PATH);
        const container = doc.createElement('div');
        const clicks = [];
        const map = api.createIntersectionMap(container, {
          document: doc,
          onLaneSelect(id) { clicks.push(id); },
        });
        const lane1 = map.svg.findOne((el) => el.getAttribute('data-lane') === 'lane_1');
        lane1.dispatchEvent('click', { type: 'click' });
        map.destroy();
        lane1.dispatchEvent('click', { type: 'click' });

        console.log(JSON.stringify({
          clicks,
          containerChildrenAfterDestroy: container.children.length,
        }));
        """
    )
    assert result["clicks"] == ["lane_1"]
    assert result["containerChildrenAfterDestroy"] == 0


def test_static_csp_compliance():
    source = JS_FILE.read_text(encoding="utf-8")
    assert "'use strict'" in source

    # Strip the mandatory W3C SVG XML namespace URI before checking for external URLs.
    without_svg_ns = source.replace("http://www.w3.org/2000/svg", "")
    assert not re.search(r"https?://", without_svg_ns, re.IGNORECASE), (
        "Found external/CDN URL in intersection_map.js"
    )
    assert "//cdn" not in without_svg_ns.lower()

    forbidden_patterns = [
        (r"\binnerHTML\b", "innerHTML is disallowed under strict CSP"),
        (r"\bouterHTML\b", "outerHTML is disallowed under strict CSP"),
        (r"\beval\s*\(", "eval() is disallowed under strict CSP"),
        (r"\bnew\s+Function\b", "new Function() is disallowed under strict CSP"),
        (r"\bdocument\.write\b", "document.write is disallowed under strict CSP"),
        (r"\bon(?:click|keydown|keyup|load|error|mouseover)\s*=", "inline event handler is disallowed"),
    ]
    for pattern, msg in forbidden_patterns:
        assert not re.search(pattern, source), msg
