from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
INCIDENT_FEED_JS = REPO_ROOT / "dashboard" / "static" / "js" / "incident_feed.js"


def _run_node(script: str) -> dict:
    """Execute a Node.js snippet that prints JSON to stdout and return the parsed payload."""
    proc = subprocess.run(
        ["node", "-e", script],
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
    )
    assert proc.returncode == 0, (
        f"Node script failed (rc={proc.returncode})\n"
        f"STDOUT:\n{proc.stdout}\n"
        f"STDERR:\n{proc.stderr}"
    )
    return json.loads(proc.stdout)


MOCK_DOM_HELPER = r"""
function createMockDocument() {
  class MockElement {
    constructor(tagName, ownerDocument) {
      this.tagName = String(tagName).toUpperCase();
      this.ownerDocument = ownerDocument;
      this.attributes = Object.create(null);
      this.children = [];
      this.listeners = Object.create(null);
      this._textContent = '';
      this.className = '';
      this.htmlMutationAttempted = false;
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
      this._textContent = val === null || val === undefined ? '' : String(val);
      this.children = [];
    }

    get innerHTML() {
      return '';
    }

    set innerHTML(_val) {
      this.htmlMutationAttempted = true;
      throw new Error('CSP violation: innerHTML assignment is forbidden');
    }

    get outerHTML() {
      return '';
    }

    set outerHTML(_val) {
      this.htmlMutationAttempted = true;
      throw new Error('CSP violation: outerHTML assignment is forbidden');
    }

    insertAdjacentHTML() {
      this.htmlMutationAttempted = true;
      throw new Error('CSP violation: insertAdjacentHTML is forbidden');
    }

    setAttribute(name, value) {
      if (/^on/i.test(String(name))) {
        throw new Error('CSP violation: inline event attribute ' + name + ' is forbidden');
      }
      this.attributes[String(name)] = String(value);
    }

    getAttribute(name) {
      return Object.prototype.hasOwnProperty.call(this.attributes, String(name))
        ? this.attributes[String(name)]
        : null;
    }

    appendChild(child) {
      this.children.push(child);
      return child;
    }

    removeChild(child) {
      const idx = this.children.indexOf(child);
      if (idx !== -1) {
        this.children.splice(idx, 1);
      }
      return child;
    }

    addEventListener(type, fn) {
      if (!this.listeners[type]) {
        this.listeners[type] = [];
      }
      this.listeners[type].push(fn);
    }

    dispatchEvent(type, eventObj) {
      const handlers = this.listeners[type] || [];
      for (const fn of handlers) {
        fn(eventObj || { type });
      }
    }

    findByClass(cls) {
      const found = [];
      const walk = (node) => {
        const classes = (node.className || '').split(/\s+/);
        if (classes.includes(cls)) {
          found.push(node);
        }
        for (const child of node.children) {
          walk(child);
        }
      };
      walk(this);
      return found;
    }
  }

  const doc = {
    createElement(tag) {
      return new MockElement(tag, doc);
    },
  };
  return { doc, MockElement };
}
"""


def _build_vm_harness(body: str) -> str:
    js_path_json = json.dumps(str(INCIDENT_FEED_JS))
    return f"""
const fs = require('fs');
const vm = require('vm');
const code = fs.readFileSync({js_path_json}, 'utf8');
{MOCK_DOM_HELPER}

function loadInWindow(doc) {{
  const win = {{}};
  const sandbox = {{ window: win, document: doc, globalThis: win }};
  vm.runInNewContext(code, sandbox);
  return win.TrafficIncidentFeed;
}}

function loadInCommonJS(doc) {{
  const mod = {{ exports: {{}} }};
  const sandbox = {{ module: mod, exports: mod.exports, document: doc }};
  vm.runInNewContext(code, sandbox);
  return mod.exports;
}}

{body}
"""


def test_module_exports_in_browser_and_node_vm():
    script = _build_vm_harness(
        """
const { doc } = createMockDocument();
const winApi = loadInWindow(doc);
const cjsApi = loadInCommonJS(doc);
console.log(JSON.stringify({
  winHasFilter: typeof winApi.filterIncidents === 'function',
  winHasCreate: typeof winApi.createIncidentFeed === 'function',
  cjsHasFilter: typeof cjsApi.filterIncidents === 'function',
  cjsHasCreate: typeof cjsApi.createIncidentFeed === 'function',
}));
"""
    )
    result = _run_node(script)
    assert result == {
        "winHasFilter": True,
        "winHasCreate": True,
        "cjsHasFilter": True,
        "cjsHasCreate": True,
    }


def test_filter_incidents_axes_combined_sorting_and_limit():
    script = _build_vm_harness(
        """
const { doc } = createMockDocument();
const { filterIncidents } = loadInCommonJS(doc);

const sample = [
  { id: '1', kind: 'violation', severity: 'high', lane: 'North-1', title: 'Red light jump', message: 'Vehicle crossed stop line', timestamp: '2026-05-01T10:00:00Z' },
  { id: '2', kind: 'signal', severity: 'warning', lane: 'East-2', title: 'Phase delay', message: 'Signal controller drift detected', timestamp: '2026-05-01T10:05:00Z' },
  { id: '3', kind: 'emergency', severity: 'critical', lane: 'North-1', title: 'Ambulance corridor', message: 'Preemption active on North-1', timestamp: '2026-05-01T10:10:00Z' },
  { id: '4', kind: 'system', severity: 'info', lane: 'West-3', title: 'Camera heartbeat', message: 'All feeds nominal', timestamp: '2026-05-01T09:55:00Z' },
  { id: '5', kind: 'violation', severity: 'critical', lane: 'South-4', title: 'Wrong way', message: 'Counterflow vehicle on South-4', timestamp: '2026-05-01T10:08:00Z' },
];
const snapshotBefore = JSON.stringify(sample);

const sortedAll = filterIncidents(sample, {});
const byKind = filterIncidents(sample, { kind: 'VIOLATION' });
const bySeverity = filterIncidents(sample, { severity: 'CrItIcAl' });
const byLane = filterIncidents(sample, { lane: 'north-1' });
const bySearchTitle = filterIncidents(sample, { search: 'AMBULANCE' });
const bySearchMessage = filterIncidents(sample, { search: 'drift' });
const bySearchLane = filterIncidents(sample, { search: 'west-3' });
const combined = filterIncidents(sample, { kind: 'violation', severity: 'critical', lane: 'south-4', search: 'counterflow' });
const limited = filterIncidents(sample, { limit: 2 });
const zeroLimit = filterIncidents(sample, { limit: 0 });

const many = [];
for (let i = 0; i < 130; i += 1) {
  many.push({
    id: 'm-' + i,
    kind: 'system',
    severity: 'info',
    lane: 'Lane-1',
    title: 'Event ' + i,
    message: 'Msg ' + i,
    timestamp: 1700000000000 + i * 1000,
  });
}
const defaultCapped = filterIncidents(many);

console.log(JSON.stringify({
  mutated: JSON.stringify(sample) !== snapshotBefore,
  sortedAllIds: sortedAll.map((x) => x.id),
  byKindIds: byKind.map((x) => x.id),
  bySeverityIds: bySeverity.map((x) => x.id),
  byLaneIds: byLane.map((x) => x.id),
  bySearchTitleIds: bySearchTitle.map((x) => x.id),
  bySearchMessageIds: bySearchMessage.map((x) => x.id),
  bySearchLaneIds: bySearchLane.map((x) => x.id),
  combinedIds: combined.map((x) => x.id),
  limitedIds: limited.map((x) => x.id),
  zeroLimitLen: zeroLimit.length,
  defaultCapLen: defaultCapped.length,
  defaultCapFirstId: defaultCapped[0].id,
  defaultCapLastId: defaultCapped[defaultCapped.length - 1].id,
}));
"""
    )
    result = _run_node(script)
    assert result["mutated"] is False
    assert result["sortedAllIds"] == ["3", "5", "2", "1", "4"]
    assert result["byKindIds"] == ["5", "1"]
    assert result["bySeverityIds"] == ["3", "5"]
    assert result["byLaneIds"] == ["3", "1"]
    assert result["bySearchTitleIds"] == ["3"]
    assert result["bySearchMessageIds"] == ["2"]
    assert result["bySearchLaneIds"] == ["4"]
    assert result["combinedIds"] == ["5"]
    assert result["limitedIds"] == ["3", "5"]
    assert result["zeroLimitLen"] == 0
    assert result["defaultCapLen"] == 100
    assert result["defaultCapFirstId"] == "m-129"
    assert result["defaultCapLastId"] == "m-30"


def test_create_incident_feed_aria_dedup_filters_empty_xss_and_onselect():
    script = _build_vm_harness(
        """
const { doc } = createMockDocument();
const { createIncidentFeed } = loadInWindow(doc);
const container = doc.createElement('div');
const selected = [];

const feed = createIncidentFeed(container, {
  maxItems: 5,
  onSelect: (incident) => selected.push(incident.id),
});

const listEl = container.children[0];
const ariaAttrs = {
  role: listEl.getAttribute('role'),
  ariaLive: listEl.getAttribute('aria-live'),
  ariaRelevant: listEl.getAttribute('aria-relevant'),
};

const initialEmptyCount = listEl.findByClass('incident-feed-empty').length;
const initialEmptyFlag = listEl.children[0].getAttribute('data-empty-state');

const xssPayload = '<img src=x onerror="alert(1)"><script>evil()</script>';
feed.setIncidents([
  { id: 'inc-1', kind: 'violation', severity: 'high', lane: 'North-1', title: xssPayload, message: xssPayload, timestamp: '2026-05-01T12:00:00Z' },
  { id: 'inc-2', kind: 'emergency', severity: 'critical', lane: 'East-2', title: 'Fire truck', message: 'Priority green', timestamp: '2026-05-01T12:05:00Z' },
]);

// Deduplicate by id when adding an updated version of inc-1
feed.addIncident({
  id: 'inc-1',
  kind: 'violation',
  severity: 'critical',
  lane: 'North-1',
  title: xssPayload,
  message: 'Updated: ' + xssPayload,
  timestamp: '2026-05-01T12:10:00Z',
});

// Add an item without an id (should not collide with id-bearing items)
feed.addIncident({
  kind: 'system',
  severity: 'info',
  lane: 'West-3',
  title: 'Heartbeat',
  message: 'OK',
  timestamp: '2026-05-01T11:50:00Z',
});

const afterAddIds = feed.getFilteredIncidents().map((x) => x.id || 'no-id');
const renderedItems = listEl.findByClass('incident-feed-item');
const firstItem = renderedItems[0];
const firstSeverityBadge = firstItem.findByClass('incident-severity-badge')[0].textContent;
const firstKind = firstItem.findByClass('incident-kind')[0].textContent;
const firstLane = firstItem.findByClass('incident-lane')[0].textContent;
const firstTimestamp = firstItem.findByClass('incident-timestamp')[0].textContent;
const firstMessage = firstItem.findByClass('incident-message')[0].textContent;

// Trigger click on first item and Enter keydown on second item; Space should not trigger
firstItem.dispatchEvent('click', { type: 'click' });
let preventDefaultCalled = false;
renderedItems[1].dispatchEvent('keydown', {
  type: 'keydown',
  key: 'Enter',
  preventDefault() { preventDefaultCalled = true; },
});
renderedItems[1].dispatchEvent('keydown', {
  type: 'keydown',
  key: 'Escape',
  preventDefault() {},
});

// Filter to match zero items -> empty state returns
feed.setFilters({ kind: 'signal' });
const filteredEmptyCount = listEl.findByClass('incident-feed-empty').length;
const filteredListCount = feed.getFilteredIncidents().length;

// Clear kind filter and filter by severity
feed.setFilters({ kind: '', severity: 'critical' });
const criticalIds = feed.getFilteredIncidents().map((x) => x.id);

console.log(JSON.stringify({
  ariaAttrs,
  initialEmptyCount,
  initialEmptyFlag,
  afterAddIds,
  renderedCount: renderedItems.length,
  firstSeverityBadge,
  firstKind,
  firstLane,
  firstTimestamp,
  firstMessage,
  selected,
  preventDefaultCalled,
  filteredEmptyCount,
  filteredListCount,
  criticalIds,
}));
"""
    )
    result = _run_node(script)
    assert result["ariaAttrs"] == {
        "role": "log",
        "ariaLive": "polite",
        "ariaRelevant": "additions text",
    }
    assert result["initialEmptyCount"] == 1
    assert result["initialEmptyFlag"] == "true"
    assert result["afterAddIds"] == ["inc-1", "inc-2", "no-id"]
    assert result["renderedCount"] == 3
    assert result["firstSeverityBadge"] == "CRITICAL"
    assert result["firstKind"] == "violation"
    assert result["firstLane"] == "North-1"
    assert result["firstTimestamp"] == "2026-05-01T12:10:00Z"
    assert result["firstMessage"] == 'Updated: <img src=x onerror="alert(1)"><script>evil()</script>'
    assert result["selected"] == ["inc-1", "inc-2"]
    assert result["preventDefaultCalled"] is True
    assert result["filteredEmptyCount"] == 1
    assert result["filteredListCount"] == 0
    assert result["criticalIds"] == ["inc-1", "inc-2"]


def test_static_csp_compliance():
    source = INCIDENT_FEED_JS.read_text(encoding="utf-8")

    # Must use strict mode inside an IIFE
    assert "'use strict';" in source or '"use strict";' in source
    assert re.search(r"\(\s*function\s*\(", source), "Expected IIFE wrapper"

    # Zero CDN or external URLs
    assert not re.search(r"https?://", source, re.IGNORECASE), "External URL found"
    assert not re.search(r"//cdn\.", source, re.IGNORECASE), "Protocol-relative CDN URL found"

    # Zero unsafe DOM/JS sinks or inline handlers
    forbidden_patterns = [
        r"\binnerHTML\b",
        r"\bouterHTML\b",
        r"\binsertAdjacentHTML\b",
        r"\bdocument\.write\b",
        r"\beval\s*\(",
        r"\bnew\s+Function\b",
        r"\bon(?:click|keydown|keyup|keypress|load|error|mouseover)\s*=",
    ]
    for pattern in forbidden_patterns:
        assert not re.search(pattern, source, re.IGNORECASE), (
            f"Forbidden CSP pattern matched in incident_feed.js: {pattern}"
        )


def test_edge_cases_max_items_invalid_timestamps_and_non_array():
    script = _build_vm_harness(
        """
const { doc } = createMockDocument();
const { filterIncidents, createIncidentFeed } = loadInCommonJS(doc);

const nonArrayResult = filterIncidents(null, { kind: 'violation' });

const tsSorted = filterIncidents([
  { id: 'bad-ts', kind: 'system', severity: 'info', lane: 'L1', message: 'no ts', timestamp: 'not-a-date' },
  { id: 'old', kind: 'system', severity: 'info', lane: 'L1', message: 'old', timestamp: '2026-01-01T00:00:00Z' },
  { id: 'missing-ts', kind: 'system', severity: 'info', lane: 'L1', message: 'missing' },
  { id: 'new', kind: 'system', severity: 'info', lane: 'L1', message: 'new', timestamp: '2026-06-01T00:00:00Z' },
]);

const container = doc.createElement('div');
const feed = createIncidentFeed(container, { maxItems: 2 });
feed.setIncidents([
  { id: 'a', kind: 'signal', severity: 'info', lane: 'L1', message: '1', timestamp: '2026-05-01T01:00:00Z' },
  { id: 'b', kind: 'signal', severity: 'warning', lane: 'L1', message: '2', timestamp: '2026-05-01T02:00:00Z' },
  { id: 'c', kind: 'signal', severity: 'high', lane: 'L1', message: '3', timestamp: '2026-05-01T03:00:00Z' },
]);

const rendered = container.children[0].findByClass('incident-feed-item');
console.log(JSON.stringify({
  nonArrayResult,
  tsSortedIds: tsSorted.map((x) => x.id),
  cappedIds: feed.getFilteredIncidents().map((x) => x.id),
  renderedCount: rendered.length,
}));
"""
    )
    result = _run_node(script)
    assert result["nonArrayResult"] == []
    assert result["tsSortedIds"] == ["new", "old", "bad-ts", "missing-ts"]
    assert result["cappedIds"] == ["c", "b"]
    assert result["renderedCount"] == 2

