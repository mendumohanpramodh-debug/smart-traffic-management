"""Unit and CSP tests for dashboard/static/js/upload_history.js via Node.js vm."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
JS_PATH = ROOT / "dashboard" / "static" / "js" / "upload_history.js"

NODE_BIN = shutil.which("node")

# Reusable Node.js harness providing mock localStorage, mock DOM, and vm loader.
_VM_HARNESS = r"""
const fs = require('fs');
const vm = require('vm');

const code = fs.readFileSync(process.env.JS_PATH, 'utf8');

function createMockStorage(options = {}) {
  const data = new Map();
  if (options.initial) {
    for (const [k, v] of Object.entries(options.initial)) {
      data.set(k, v);
    }
  }
  return {
    _data: data,
    getItem(key) {
      if (options.throwOnGet) {
        const err = new Error('Storage read denied');
        err.name = 'SecurityError';
        throw err;
      }
      return data.has(key) ? data.get(key) : null;
    },
    setItem(key, value) {
      if (options.throwOnSet) {
        const err = new Error('Quota exceeded');
        err.name = 'QuotaExceededError';
        throw err;
      }
      data.set(key, String(value));
    },
    removeItem(key) {
      if (options.throwOnRemove) {
        const err = new Error('Storage remove denied');
        err.name = 'SecurityError';
        throw err;
      }
      data.delete(key);
    },
  };
}

class MockElement {
  constructor(tagName, ownerDocument) {
    this.tagName = String(tagName).toUpperCase();
    this.ownerDocument = ownerDocument;
    this.children = [];
    this.parentNode = null;
    this.attributes = Object.create(null);
    this.listeners = Object.create(null);
    this.style = {};
    this._textContent = '';
    this._className = '';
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
    this.children = [];
    this._textContent = val == null ? '' : String(val);
  }

  get className() {
    return this._className;
  }

  set className(val) {
    this._className = val == null ? '' : String(val);
    this.attributes['class'] = this._className;
  }

  setAttribute(name, value) {
    this.attributes[String(name)] = String(value);
    if (name === 'class') {
      this._className = String(value);
    }
  }

  getAttribute(name) {
    return Object.prototype.hasOwnProperty.call(this.attributes, name)
      ? this.attributes[name]
      : null;
  }

  hasAttribute(name) {
    return Object.prototype.hasOwnProperty.call(this.attributes, name);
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

  dispatchEvent(event) {
    const list = this.listeners[event.type] || [];
    for (const fn of list) {
      fn.call(this, event);
    }
  }

  click() {
    this.dispatchEvent({ type: 'click', target: this, preventDefault() {} });
  }
}

function createMockDocument() {
  const doc = {
    createElement(tag) {
      return new MockElement(tag, doc);
    },
  };
  return doc;
}

function findAll(root, predicate, acc = []) {
  if (predicate(root)) {
    acc.push(root);
  }
  for (const child of root.children || []) {
    findAll(child, predicate, acc);
  }
  return acc;
}

function loadModule(mode = 'both') {
  const doc = createMockDocument();
  const sandbox = {
    console,
    Date,
    Math,
    JSON,
    Array,
    Object,
    String,
    Number,
    Boolean,
    TypeError,
    Error,
    isFinite,
    isNaN,
    document: doc,
  };
  if (mode === 'both' || mode === 'browser') {
    sandbox.window = {};
  }
  if (mode === 'both' || mode === 'commonjs') {
    sandbox.module = { exports: {} };
    sandbox.exports = sandbox.module.exports;
  }
  vm.createContext(sandbox);
  vm.runInContext(code, sandbox, { filename: 'upload_history.js' });
  return {
    api: sandbox.module ? sandbox.module.exports : sandbox.window.TrafficUploadHistory,
    window: sandbox.window,
    moduleExports: sandbox.module ? sandbox.module.exports : undefined,
    document: doc,
  };
}
"""


def _run_node(script_body: str) -> dict:
    assert NODE_BIN, "Node.js is required to run JS vm tests"
    full_script = _VM_HARNESS + "\n" + script_body
    proc = subprocess.run(
        [NODE_BIN, "-e", full_script],
        env={"JS_PATH": str(JS_PATH)},
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, f"Node script failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    return json.loads(proc.stdout.strip())


def test_exports_browser_and_commonjs_modes():
    result = _run_node(
        """
        const both = loadModule('both');
        const browserOnly = loadModule('browser');
        const cjsOnly = loadModule('commonjs');
        console.log(JSON.stringify({
          bothMatch: both.window.TrafficUploadHistory === both.moduleExports,
          browserHasStore: typeof browserOnly.window.TrafficUploadHistory.createUploadHistoryStore === 'function',
          browserHasPanel: typeof browserOnly.window.TrafficUploadHistory.createUploadHistoryPanel === 'function',
          cjsHasStore: typeof cjsOnly.moduleExports.createUploadHistoryStore === 'function',
          cjsHasPanel: typeof cjsOnly.moduleExports.createUploadHistoryPanel === 'function',
        }));
        """
    )
    assert result == {
        "bothMatch": True,
        "browserHasStore": True,
        "browserHasPanel": True,
        "cjsHasStore": True,
        "cjsHasPanel": True,
    }


def test_persistence_round_trip():
    result = _run_node(
        """
        const { api } = loadModule();
        const storage = createMockStorage();

        const storeA = api.createUploadHistoryStore({ storage, storageKey: 'test_hist' });
        storeA.upsert({
          jobId: 'job-1',
          filename: 'intersection_am.mp4',
          status: 'processing',
          progress: 45,
          uploadedAt: '2026-06-01T08:00:00Z',
          summary: { frames_processed: 120, violations_total: 2 },
          error: null,
        });
        storeA.upsert({
          jobId: 'job-2',
          filename: 'intersection_pm.mp4',
          status: 'completed',
          progress: 100,
          uploadedAt: '2026-06-01T17:30:00Z',
          summary: 'Processed 300 frames',
          error: null,
        });

        const storeB = api.createUploadHistoryStore({ storage, storageKey: 'test_hist' });
        console.log(JSON.stringify({
          rawStored: storage.getItem('test_hist') !== null,
          allB: storeB.getAll(),
          byId1: storeB.getById('job-1'),
          missing: storeB.getById('does-not-exist'),
        }));
        """
    )
    assert result["rawStored"] is True
    assert [e["jobId"] for e in result["allB"]] == ["job-2", "job-1"]
    assert result["byId1"]["filename"] == "intersection_am.mp4"
    assert result["byId1"]["progress"] == 45
    assert result["byId1"]["summary"] == {"frames_processed": 120, "violations_total": 2}
    assert result["missing"] is None


def test_corrupt_storage_recovery():
    result = _run_node(
        """
        const { api } = loadModule();

        const badJsonStorage = createMockStorage({
          initial: { smart_traffic_upload_history: '{not valid json!!!' },
        });
        const store1 = api.createUploadHistoryStore({ storage: badJsonStorage });

        const nonArrayStorage = createMockStorage({
          initial: { smart_traffic_upload_history: JSON.stringify({ unexpected: true }) },
        });
        const store2 = api.createUploadHistoryStore({ storage: nonArrayStorage });

        const mixedEntriesStorage = createMockStorage({
          initial: {
            smart_traffic_upload_history: JSON.stringify([
              null,
              { filename: 'missing_id.mp4' },
              { jobId: 'ok-1', filename: 'good.mp4', status: 'invalid-status', progress: 180 },
              { jobId: 'ok-1', filename: 'duplicate.mp4', status: 'completed', progress: 100 },
            ]),
          },
        });
        const store3 = api.createUploadHistoryStore({ storage: mixedEntriesStorage });

        store1.upsert({ jobId: 'recovered-1', filename: 'clip.mp4', status: 'queued', progress: 0 });

        console.log(JSON.stringify({
          store1AfterUpsert: store1.getAll(),
          store2Initial: store2.getAll(),
          store3Recovered: store3.getAll(),
        }));
        """
    )
    assert len(result["store1AfterUpsert"]) == 1
    assert result["store1AfterUpsert"][0]["jobId"] == "recovered-1"
    assert result["store2Initial"] == []
    assert len(result["store3Recovered"]) == 1
    assert result["store3Recovered"][0]["jobId"] == "ok-1"
    assert result["store3Recovered"][0]["status"] == "queued"
    assert result["store3Recovered"][0]["progress"] == 100


def test_throwing_and_missing_storage_fallback():
    result = _run_node(
        """
        const { api } = loadModule();

        const quotaStorage = createMockStorage({ throwOnSet: true, throwOnRemove: true });
        const storeQuota = api.createUploadHistoryStore({ storage: quotaStorage });
        storeQuota.upsert({ jobId: 'q-1', filename: 'big.mp4', status: 'processing', progress: 30 });
        const afterUpsert = storeQuota.getById('q-1');
        storeQuota.clear();
        const afterClear = storeQuota.getAll();

        const readThrowStorage = createMockStorage({ throwOnGet: true });
        const storeReadThrow = api.createUploadHistoryStore({ storage: readThrowStorage });
        storeReadThrow.upsert({ jobId: 'r-1', filename: 'clip.mp4', status: 'queued', progress: 0 });

        const memStore = api.createUploadHistoryStore({ storage: null });
        memStore.upsert({ jobId: 'm-1', filename: 'mem.mp4', status: 'completed', progress: 100 });

        console.log(JSON.stringify({
          afterUpsert,
          afterClear,
          readThrowAll: storeReadThrow.getAll(),
          memAll: memStore.getAll(),
        }));
        """
    )
    assert result["afterUpsert"]["jobId"] == "q-1"
    assert result["afterUpsert"]["progress"] == 30
    assert result["afterClear"] == []
    assert [e["jobId"] for e in result["readThrowAll"]] == ["r-1"]
    assert [e["jobId"] for e in result["memAll"]] == ["m-1"]


def test_upsert_deduplication_progress_clamping_and_max_entries():
    result = _run_node(
        """
        const { api } = loadModule();
        const store = api.createUploadHistoryStore({ maxEntries: 3 });

        store.upsert({ jobId: 'j1', filename: 'a.mp4', status: 'queued', progress: -25 });
        store.upsert({ jobId: 'j2', filename: 'b.mp4', status: 'processing', progress: 50.6 });
        store.upsert({ jobId: 'j3', filename: 'c.mp4', status: 'completed', progress: 250 });
        store.upsert({ jobId: 'j4', filename: 'd.mp4', status: 'failed', progress: NaN, error: 'Decode error' });

        // Update existing j2 in place without creating duplicates or evicting entries
        store.upsert({ jobId: 'j2', status: 'completed', progress: 100, summary: 'Done' });

        // Verify defensive cloning on getAll()
        const snapshot = store.getAll();
        snapshot[0].filename = 'MUTATED.mp4';

        console.log(JSON.stringify({
          entries: store.getAll(),
          j1Evicted: store.getById('j1'),
        }));
        """
    )
    entries = result["entries"]
    assert len(entries) == 3
    assert [e["jobId"] for e in entries] == ["j4", "j3", "j2"]
    assert result["j1Evicted"] is None
    assert entries[0]["filename"] == "d.mp4"  # defensive clone protected internal state
    assert entries[0]["progress"] == 0
    assert entries[0]["error"] == "Decode error"
    assert entries[1]["progress"] == 100
    assert entries[2]["filename"] == "b.mp4"
    assert entries[2]["status"] == "completed"
    assert entries[2]["progress"] == 100
    assert entries[2]["summary"] == "Done"


def test_remove_clear_and_subscribe():
    result = _run_node(
        """
        const { api } = loadModule();
        const storage = createMockStorage();
        const store = api.createUploadHistoryStore({ storage });

        const notifications = [];
        const unsub = store.subscribe((items) => {
          notifications.push(items.map((x) => x.jobId));
        });

        store.upsert({ jobId: 'a', filename: 'a.mp4', status: 'queued', progress: 0 });
        store.upsert({ jobId: 'b', filename: 'b.mp4', status: 'processing', progress: 20 });
        const removedMissing = store.remove('nope');
        const removedA = store.remove('a');

        unsub();
        unsub(); // idempotent

        store.clear();

        console.log(JSON.stringify({
          notifications,
          removedMissing,
          removedA,
          finalCount: store.getAll().length,
          storageAfterClear: storage.getItem('smart_traffic_upload_history'),
        }));
        """
    )
    assert result["removedMissing"] is False
    assert result["removedA"] is True
    assert result["notifications"] == [["a"], ["b", "a"], ["b"]]
    assert result["finalCount"] == 0
    assert result["storageAfterClear"] is None


def test_panel_rendering_accessibility_xss_safety_and_callbacks():
    result = _run_node(
        """
        const { api, document } = loadModule();
        const store = api.createUploadHistoryStore();
        const container = document.createElement('div');

        const inspected = [];
        const retried = [];

        const panel = api.createUploadHistoryPanel(container, store, {
          onInspect: (job) => inspected.push(job),
          onRetry: (job) => retried.push(job),
        });

        const emptyRegion = findAll(container, (el) => el.getAttribute('role') === 'region');
        const emptyText = container.textContent;

        const xssFilename = '<img src=x onerror=alert(1)><script>alert("xss")</script>.mp4';
        const xssError = '<svg onload=alert(2)>corrupt frame';

        store.upsert({
          jobId: 'job-xss',
          filename: xssFilename,
          status: 'failed',
          progress: 64,
          uploadedAt: '2026-06-01T10:15:00Z',
          error: xssError,
        });

        const regions = findAll(container, (el) => el.getAttribute('role') === 'region');
        const progressbars = findAll(container, (el) => el.getAttribute('role') === 'progressbar');
        const badges = findAll(container, (el) => el.hasAttribute('data-status'));
        const scriptsOrImgs = findAll(container, (el) => el.tagName === 'SCRIPT' || el.tagName === 'IMG' || el.tagName === 'SVG');
        const filenameEl = findAll(container, (el) => el.className.includes('upload-history-filename'))[0];
        const errorEl = findAll(container, (el) => el.className.includes('upload-history-error'))[0];

        const inspectBtn = findAll(container, (el) => el.getAttribute('data-action') === 'inspect')[0];
        const retryBtn = findAll(container, (el) => el.getAttribute('data-action') === 'retry')[0];

        inspectBtn.click();
        retryBtn.click();

        // Destroy should unsubscribe and clear container
        panel.destroy();
        const childrenAfterDestroy = container.children.length;
        store.upsert({ jobId: 'after-destroy', filename: 'z.mp4', status: 'queued', progress: 0 });
        const childrenAfterPostDestroyUpsert = container.children.length;

        console.log(JSON.stringify({
          emptyRegionCount: emptyRegion.length,
          emptyRegionLabel: emptyRegion[0] ? emptyRegion[0].getAttribute('aria-label') : null,
          hasEmptyMessage: emptyText.includes('No upload jobs'),
          regionLabel: regions[0] ? regions[0].getAttribute('aria-label') : null,
          progressbarCount: progressbars.length,
          progressbarAttrs: progressbars[0] ? {
            valuemin: progressbars[0].getAttribute('aria-valuemin'),
            valuemax: progressbars[0].getAttribute('aria-valuemax'),
            valuenow: progressbars[0].getAttribute('aria-valuenow'),
            valuetext: progressbars[0].getAttribute('aria-valuetext'),
          } : null,
          badgeStatus: badges[0] ? badges[0].getAttribute('data-status') : null,
          badgeText: badges[0] ? badges[0].textContent : null,
          scriptsOrImgsCount: scriptsOrImgs.length,
          renderedFilename: filenameEl ? filenameEl.textContent : null,
          renderedError: errorEl ? errorEl.textContent : null,
          inspectedIds: inspected.map((j) => j.jobId),
          retriedIds: retried.map((j) => j.jobId),
          childrenAfterDestroy,
          childrenAfterPostDestroyUpsert,
        }));
        """
    )
    assert result["emptyRegionCount"] == 1
    assert result["emptyRegionLabel"] == "Upload History"
    assert result["hasEmptyMessage"] is True
    assert result["regionLabel"] == "Upload History"
    assert result["progressbarCount"] == 1
    assert result["progressbarAttrs"] == {
        "valuemin": "0",
        "valuemax": "100",
        "valuenow": "64",
        "valuetext": "64%",
    }
    assert result["badgeStatus"] == "failed"
    assert result["badgeText"] == "Failed"
    assert result["scriptsOrImgsCount"] == 0
    assert result["renderedFilename"] == '<img src=x onerror=alert(1)><script>alert("xss")</script>.mp4'
    assert result["renderedError"] == "<svg onload=alert(2)>corrupt frame"
    assert result["inspectedIds"] == ["job-xss"]
    assert result["retriedIds"] == ["job-xss"]
    assert result["childrenAfterDestroy"] == 0
    assert result["childrenAfterPostDestroyUpsert"] == 0


def test_static_csp_and_isolation_compliance():
    source = JS_PATH.read_text(encoding="utf-8")

    assert "'use strict'" in source
    assert "window.TrafficUploadHistory" in source or "TrafficUploadHistory" in source
    assert "module.exports" in source

    forbidden_patterns = [
        (r"\beval\s*\(", "eval() is forbidden under strict CSP"),
        (r"\bnew\s+Function\s*\(", "new Function() is forbidden under strict CSP"),
        (r"\binnerHTML\b", "innerHTML is forbidden (XSS / strict CSP)"),
        (r"\bouterHTML\b", "outerHTML is forbidden (XSS / strict CSP)"),
        (r"\binsertAdjacentHTML\b", "insertAdjacentHTML is forbidden (XSS / strict CSP)"),
        (r"\bdocument\.write\b", "document.write is forbidden"),
        (r"""\bon(?:click|load|error|change|submit|mouseover|focus)\s*=""", "inline event handlers are forbidden"),
        (r"https?://", "external CDN or network URLs are forbidden"),
    ]
    for pattern, message in forbidden_patterns:
        assert re.search(pattern, source, re.IGNORECASE) is None, message
