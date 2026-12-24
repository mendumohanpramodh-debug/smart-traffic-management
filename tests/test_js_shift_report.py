"""Unit tests for dashboard/static/js/shift_report.js using Node.js vm + mock DOM.

Strictly isolated: zero dependency on cv2, PyYAML, or YOLO weights.
"""

from __future__ import annotations

import csv
import io
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
JS_PATH = ROOT / "dashboard" / "static" / "js" / "shift_report.js"
NODE_BIN = shutil.which("node")

pytestmark = pytest.mark.skipif(NODE_BIN is None, reason="Node.js is required to test shift_report.js")


MOCK_DOM_HARNESS = r"""
const fs = require('fs');
const vm = require('vm');

function createMockDom() {
  let innerHtmlWriteAttempts = 0;

  class MockElement {
    constructor(tagName, ownerDocument) {
      this.tagName = String(tagName).toUpperCase();
      this.ownerDocument = ownerDocument;
      this.children = [];
      this.attributes = Object.create(null);
      this.listeners = Object.create(null);
      this.className = '';
      this._textContent = '';
    }

    get firstChild() {
      return this.children.length > 0 ? this.children[0] : null;
    }

    get textContent() {
      if (this.children.length === 0) {
        return this._textContent;
      }
      return this._textContent + this.children.map((c) => c.textContent).join('');
    }

    set textContent(val) {
      this._textContent = val == null ? '' : String(val);
      this.children = [];
    }

    get innerHTML() {
      return '';
    }

    set innerHTML(_val) {
      innerHtmlWriteAttempts += 1;
      throw new Error('CSP violation: innerHTML must not be used');
    }

    get outerHTML() {
      return '';
    }

    set outerHTML(_val) {
      innerHtmlWriteAttempts += 1;
      throw new Error('CSP violation: outerHTML must not be used');
    }

    setAttribute(name, value) {
      this.attributes[String(name)] = String(value);
    }

    getAttribute(name) {
      return Object.prototype.hasOwnProperty.call(this.attributes, name)
        ? this.attributes[name]
        : null;
    }

    appendChild(child) {
      child.parentNode = this;
      this.children.push(child);
      return child;
    }

    removeChild(child) {
      const idx = this.children.indexOf(child);
      if (idx !== -1) {
        this.children.splice(idx, 1);
        child.parentNode = null;
      }
      return child;
    }

    addEventListener(type, fn) {
      if (!this.listeners[type]) {
        this.listeners[type] = [];
      }
      this.listeners[type].push(fn);
    }

    click() {
      const handlers = this.listeners.click || [];
      for (const fn of handlers) {
        fn({ type: 'click', target: this, currentTarget: this });
      }
    }
  }

  const doc = {
    createElement(tag) {
      return new MockElement(tag, doc);
    },
    getInnerHtmlWriteAttempts() {
      return innerHtmlWriteAttempts;
    }
  };

  return { doc, MockElement };
}

function collectElements(node, predicate, out) {
  const results = out || [];
  if (predicate(node)) {
    results.push(node);
  }
  for (const child of node.children || []) {
    collectElements(child, predicate, results);
  }
  return results;
}

function loadShiftReport(mode) {
  const code = fs.readFileSync(process.env.SHIFT_REPORT_JS, 'utf8');
  const { doc } = createMockDom();
  const sandbox = {
    console,
    Date,
    Math,
    Number,
    String,
    Array,
    Object,
    RegExp,
    JSON,
    document: doc
  };
  if (mode === 'browser') {
    sandbox.window = { print: () => {} };
    sandbox.globalThis = sandbox.window;
  } else {
    sandbox.module = { exports: {} };
    sandbox.exports = sandbox.module.exports;
    sandbox.window = { print: () => {} };
    sandbox.globalThis = sandbox.window;
  }
  vm.createContext(sandbox);
  vm.runInContext(code, sandbox, { filename: 'shift_report.js' });
  const api = mode === 'browser' ? sandbox.window.TrafficShiftReport : sandbox.module.exports;
  return { api, doc, sandbox };
}
"""


def run_node(snippet: str) -> dict:
    script = MOCK_DOM_HARNESS + "\n" + snippet
    proc = subprocess.run(
        [NODE_BIN, "-e", script],
        capture_output=True,
        text=True,
        check=False,
        env={"SHIFT_REPORT_JS": str(JS_PATH)},
        timeout=15,
    )
    assert proc.returncode == 0, f"Node exited {proc.returncode}\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    return json.loads(proc.stdout)


# ---------------------------------------------------------------------------
# Static CSP & Hygiene Assertions
# ---------------------------------------------------------------------------


def test_static_csp_and_hygiene():
    source = JS_PATH.read_text(encoding="utf-8")

    assert "'use strict'" in source or '"use strict"' in source
    assert "TrafficShiftReport" in source
    assert "module.exports" in source

    forbidden_patterns = [
        (r"\beval\s*\(", "eval() is forbidden under strict CSP"),
        (r"\bnew\s+Function\s*\(", "new Function() is forbidden under strict CSP"),
        (r"\binnerHTML\b", "innerHTML is forbidden"),
        (r"\bouterHTML\b", "outerHTML is forbidden"),
        (r"\binsertAdjacentHTML\b", "insertAdjacentHTML is forbidden"),
        (r"\bdocument\.write\b", "document.write is forbidden"),
        (r"javascript\s*:", "javascript: URI is forbidden"),
        (r"\bon(?:click|load|error|mouseover|focus)\s*=", "inline event handlers are forbidden"),
        (r"https?://", "external/CDN URLs are forbidden"),
    ]
    for pattern, reason in forbidden_patterns:
        assert not re.search(pattern, source, re.IGNORECASE), f"{reason}: matched {pattern!r}"


def test_dual_environment_exports():
    result = run_node(
        """
        const browserEnv = loadShiftReport('browser');
        const nodeEnv = loadShiftReport('node');
        const expectedKeys = [
          'buildShiftReport',
          'formatShiftReportText',
          'formatShiftReportCsv',
          'renderShiftReport'
        ];
        console.log(JSON.stringify({
          browserHasAll: expectedKeys.every((k) => typeof browserEnv.api[k] === 'function'),
          nodeHasAll: expectedKeys.every((k) => typeof nodeEnv.api[k] === 'function'),
          windowBoundInNode: Boolean(nodeEnv.sandbox.window.TrafficShiftReport)
        }));
        """
    )
    assert result["browserHasAll"] is True
    assert result["nodeHasAll"] is True
    assert result["windowBoundInNode"] is True


# ---------------------------------------------------------------------------
# buildShiftReport
# ---------------------------------------------------------------------------


def test_build_shift_report_defaults_and_determinism():
    result = run_node(
        """
        const { api } = loadShiftReport('node');
        const r1 = api.buildShiftReport({});
        const r2 = api.buildShiftReport({});
        console.log(JSON.stringify({ r1, r2, deterministic: JSON.stringify(r1) === JSON.stringify(r2) }));
        """
    )
    assert result["deterministic"] is True
    report = result["r1"]
    assert report["metadata"]["intersectionName"] == "Main Intersection"
    assert report["metadata"]["operatorName"] == "Unknown Operator"
    assert report["metadata"]["durationMinutes"] is None
    assert report["summary"] == {
        "totalVehicles": 0,
        "totalViolations": 0,
        "overrideCount": 0,
        "emergencyCount": 0,
        "avgFps": 0,
    }
    assert report["events"] == []
    assert report["notes"] == ""


def test_build_shift_report_normalization_and_chronological_order():
    result = run_node(
        """
        const { api } = loadShiftReport('node');
        const input = {
          operatorName: '  Priya Sharma  ',
          shiftStart: '2026-06-01T08:00:00Z',
          shiftEnd: '2026-06-01T16:00:00Z',
          intersectionName: '  MG Road & Brigade  ',
          stats: {
            totalVehicles: 1420,
            avgFps: 24.567
          },
          overrides: [
            { timestamp: '2026-06-01T12:15:00Z', lane: 'north', duration: 30, reason: 'School bus queue' }
          ],
          emergencies: [
            { timestamp: '2026-06-01T09:05:00Z', lane: 'east', type: 'ambulance', details: 'Priority corridor cleared' }
          ],
          violations: [
            { timestamp: '2026-06-01T14:30:00Z', lane: 'south', type: 'red_light', details: 'Track #42' },
            { timestamp: '2026-06-01T08:45:00Z', lane: 'west', type: 'footpath', details: 'Track #7' }
          ],
          notes: '   Camera 2 lens cleaned at 11:00. Watch north loop sensor.   '
        };
        const r1 = api.buildShiftReport(input);
        const r2 = api.buildShiftReport(input);
        console.log(JSON.stringify({ report: r1, deterministic: JSON.stringify(r1) === JSON.stringify(r2) }));
        """
    )
    assert result["deterministic"] is True
    report = result["report"]
    assert report["metadata"] == {
        "operatorName": "Priya Sharma",
        "intersectionName": "MG Road & Brigade",
        "shiftStart": "2026-06-01T08:00:00.000Z",
        "shiftEnd": "2026-06-01T16:00:00.000Z",
        "durationMinutes": 480,
    }
    assert report["summary"] == {
        "totalVehicles": 1420,
        "totalViolations": 2,
        "overrideCount": 1,
        "emergencyCount": 1,
        "avgFps": 24.57,
    }
    assert report["notes"] == "Camera 2 lens cleaned at 11:00. Watch north loop sensor."

    timestamps = [ev["timestamp"] for ev in report["events"]]
    assert timestamps == sorted(timestamps)
    assert [ev["category"] for ev in report["events"]] == [
        "violation",
        "emergency",
        "override",
        "violation",
    ]


# ---------------------------------------------------------------------------
# formatShiftReportText
# ---------------------------------------------------------------------------


def test_format_shift_report_text():
    result = run_node(
        """
        const { api } = loadShiftReport('node');
        const report = api.buildShiftReport({
          operatorName: 'Alex Rivera',
          shiftStart: '2026-06-01T06:00:00Z',
          shiftEnd: '2026-06-01T14:00:00Z',
          intersectionName: 'Central Plaza',
          stats: { totalVehicles: 850, avgFps: 29.5 },
          overrides: [{ timestamp: '2026-06-01T09:00:00Z', lane: 'north', duration: 30, reason: 'Parade' }],
          emergencies: [],
          violations: [{ timestamp: '2026-06-01T10:00:00Z', lane: 'south', type: 'red_light' }],
          notes: '  All signals nominal.  '
        });
        const emptyReport = api.buildShiftReport({});
        console.log(JSON.stringify({
          text: api.formatShiftReportText(report),
          emptyText: api.formatShiftReportText(emptyReport)
        }));
        """
    )
    text = result["text"]
    assert "# Shift Handover Report — Central Plaza" in text
    assert "Operator: Alex Rivera" in text
    assert "(480 min)" in text
    assert "- Total Vehicles: 850" in text
    assert "- Total Violations: 1" in text
    assert "- Manual Overrides: 1" in text
    assert "- Emergency Events: 0" in text
    assert "- Average FPS: 29.50" in text
    assert "[OVERRIDE]" in text
    assert "[VIOLATION]" in text
    assert "All signals nominal." in text

    empty_text = result["emptyText"]
    assert "No key events recorded during this shift." in empty_text
    assert "None." in empty_text


# ---------------------------------------------------------------------------
# formatShiftReportCsv (RFC-4180 + formula injection sanitization)
# ---------------------------------------------------------------------------


def test_format_shift_report_csv_rfc4180_and_formula_injection():
    result = run_node(
        """
        const { api } = loadShiftReport('node');
        const report = api.buildShiftReport({
          operatorName: '=SUM(A1:A10)',
          shiftStart: '2026-06-01T08:00:00Z',
          shiftEnd: '2026-06-01T10:00:00Z',
          intersectionName: '+cmd|" /C calc"!A0',
          stats: { totalVehicles: 312, avgFps: 20.1 },
          overrides: [
            { timestamp: '2026-06-01T08:30:00Z', lane: '-north', summary: '@HYPERLINK("http://evil")', reason: 'Comma, "quoted", and\\nmultiline' }
          ],
          emergencies: [
            { timestamp: '2026-06-01T09:00:00Z', lane: 'east', summary: 'Normal summary', details: '\\t=1+1' }
          ],
          violations: [
            { timestamp: '2026-06-01T09:15:00Z', lane: 'west', summary: 'Red light', details: '\\r=2+2' }
          ],
          notes: '@SUM(1+1)'
        });
        console.log(JSON.stringify({ csv: api.formatShiftReportCsv(report) }));
        """
    )
    csv_text = result["csv"]
    assert "\r\n" in csv_text

    # Parse with Python's RFC-4180 csv.reader to confirm valid quoting/escaping
    rows = list(csv.reader(io.StringIO(csv_text, newline="")))
    assert rows[0] == ["section", "timestamp", "category", "lane", "metric_or_summary", "value_or_details"]

    # Map metadata / notes / event cells for verification
    by_metric = {row[4]: row[5] for row in rows[1:] if row[0] in ("metadata", "kpi", "notes")}
    assert by_metric["operator_name"] == "'=SUM(A1:A10)"
    assert by_metric["intersection_name"] == '\'+cmd|" /C calc"!A0'
    assert by_metric["operator_notes"] == "'@SUM(1+1)"
    assert by_metric["total_vehicles"] == "312"
    assert by_metric["avg_fps"] == "20.10"

    event_rows = [row for row in rows[1:] if row[0] == "event"]
    assert len(event_rows) == 3

    # '-' prefix in lane, '@' prefix in summary, and RFC-4180 comma/quote/newline in details
    assert event_rows[0][3] == "'-north"
    assert event_rows[0][4] == '\'@HYPERLINK("http://evil")'
    assert event_rows[0][5] == 'Comma, "quoted", and\nmultiline'

    # '\t' and '\r' formula-prefix neutralization (note: buildShiftReport trims details;
    # test direct CSV call with raw leading \t and \r as well below)
    # Verify NO cell in the entire CSV begins with an unescaped formula trigger
    for row in rows:
        for cell in row:
            assert not re.match(r"^[=+\-@\t\r]", cell), f"Unsanitized formula cell: {cell!r}"


def test_format_shift_report_csv_tab_and_cr_prefixes_direct():
    result = run_node(
        """
        const { api } = loadShiftReport('node');
        const rawReport = {
          metadata: {
            operatorName: '\\t=IMPORTXML()',
            intersectionName: '\\r+1+1',
            shiftStart: '2026-06-01T08:00:00Z',
            shiftEnd: '2026-06-01T09:00:00Z',
            durationMinutes: 60
          },
          summary: {
            totalVehicles: 10,
            totalViolations: 0,
            overrideCount: 0,
            emergencyCount: 0,
            avgFps: 15
          },
          events: [],
          notes: ''
        };
        console.log(JSON.stringify({ csv: api.formatShiftReportCsv(rawReport) }));
        """
    )
    rows = list(csv.reader(io.StringIO(result["csv"], newline="")))
    by_metric = {row[4]: row[5] for row in rows[1:] if row[0] == "metadata"}
    assert by_metric["operator_name"] == "'\t=IMPORTXML()"
    assert by_metric["intersection_name"] == "'\r+1+1"


# ---------------------------------------------------------------------------
# renderShiftReport (XSS safety, ARIA label, Print callback)
# ---------------------------------------------------------------------------


def test_render_shift_report_dom_xss_safe_and_print_callback():
    result = run_node(
        """
        const { api, doc } = loadShiftReport('browser');
        const container = doc.createElement('div');
        // Pre-populate stale child to verify clearing without innerHTML
        container.appendChild(doc.createElement('span'));

        const xssOperator = '<img src=x onerror=alert(1)>';
        const xssNotes = '<script>alert("xss")</script>Check east sensor';

        const report = api.buildShiftReport({
          operatorName: xssOperator,
          shiftStart: '2026-06-01T08:00:00Z',
          shiftEnd: '2026-06-01T16:00:00Z',
          intersectionName: 'Junction 5',
          stats: { totalVehicles: 500, avgFps: 25 },
          overrides: [
            { timestamp: '2026-06-01T10:00:00Z', lane: 'north', duration: 30, reason: 'Congestion' }
          ],
          notes: xssNotes
        });

        let printCallCount = 0;
        let printedIntersection = null;
        const rootEl = api.renderShiftReport(container, report, {
          onPrint: (r) => {
            printCallCount += 1;
            printedIntersection = r.metadata.intersectionName;
          }
        });

        const buttons = collectElements(rootEl, (el) => el.tagName === 'BUTTON');
        buttons[0].click();

        const forbiddenTags = collectElements(
          rootEl,
          (el) => el.tagName === 'SCRIPT' || el.tagName === 'IMG' || el.tagName === 'IFRAME'
        );
        const rows = collectElements(rootEl, (el) => el.tagName === 'TR');

        console.log(JSON.stringify({
          containerChildCount: container.children.length,
          ariaLabel: rootEl.getAttribute('aria-label'),
          role: rootEl.getAttribute('role'),
          buttonCount: buttons.length,
          buttonType: buttons[0].getAttribute('type'),
          printCallCount,
          printedIntersection,
          forbiddenTagCount: forbiddenTags.length,
          innerHtmlWrites: doc.getInnerHtmlWriteAttempts(),
          fullText: rootEl.textContent,
          tableRowCount: rows.length
        }));
        """
    )
    assert result["containerChildCount"] == 1
    assert result["ariaLabel"] == "Shift Handover Report"
    assert result["role"] == "region"
    assert result["buttonCount"] == 1
    assert result["buttonType"] == "button"
    assert result["printCallCount"] == 1
    assert result["printedIntersection"] == "Junction 5"
    assert result["forbiddenTagCount"] == 0
    assert result["innerHtmlWrites"] == 0
    assert "<img src=x onerror=alert(1)>" in result["fullText"]
    assert '<script>alert("xss")</script>Check east sensor' in result["fullText"]
    assert result["tableRowCount"] == 2  # 1 header row + 1 event row
