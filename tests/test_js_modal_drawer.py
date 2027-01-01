from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
JS_PATH = REPO_ROOT / "dashboard" / "static" / "js" / "modal_drawer.js"
CSS_PATH = REPO_ROOT / "dashboard" / "static" / "css" / "modal_drawer.css"

NODE_HARNESS_PREAMBLE = r"""
const fs = require('fs');
const vm = require('vm');
const assert = require('assert');

function createMockDOM() {
  class MockClassList {
    constructor(el) {
      this._el = el;
      this._set = new Set();
    }
    _syncFromAttr(val) {
      this._set = new Set(String(val || '').split(/\s+/).filter(Boolean));
    }
    _syncToAttr() {
      this._el._attrs.set('class', Array.from(this._set).join(' '));
    }
    add(...names) {
      for (const n of names) this._set.add(n);
      this._syncToAttr();
    }
    remove(...names) {
      for (const n of names) this._set.delete(n);
      this._syncToAttr();
    }
    contains(name) {
      return this._set.has(name);
    }
  }

  class MockTextNode {
    constructor(text) {
      this.nodeType = 3;
      this.textContent = String(text);
      this.parentNode = null;
    }
  }

  class MockElement {
    constructor(tagName, ownerDocument) {
      this.nodeType = 1;
      this.tagName = String(tagName).toUpperCase();
      this.ownerDocument = ownerDocument;
      this._attrs = new Map();
      this.children = [];
      this.childNodes = [];
      this.parentNode = null;
      this._listeners = new Map();
      this._textContent = '';
      this.disabled = false;
      this.classList = new MockClassList(this);
    }
    get firstChild() {
      return this.childNodes.length > 0 ? this.childNodes[0] : null;
    }
    get textContent() {
      if (this.childNodes.length === 0) return this._textContent;
      return this.childNodes.map((n) => n.textContent || '').join('');
    }
    set textContent(val) {
      this.childNodes = [];
      this.children = [];
      this._textContent = val == null ? '' : String(val);
    }
    setAttribute(name, value) {
      const k = String(name);
      const v = String(value);
      this._attrs.set(k, v);
      if (k === 'class') this.classList._syncFromAttr(v);
      if (k === 'disabled') this.disabled = true;
    }
    getAttribute(name) {
      const k = String(name);
      return this._attrs.has(k) ? this._attrs.get(k) : null;
    }
    hasAttribute(name) {
      return this._attrs.has(String(name));
    }
    removeAttribute(name) {
      const k = String(name);
      this._attrs.delete(k);
      if (k === 'disabled') this.disabled = false;
    }
    appendChild(child) {
      if (child.parentNode && typeof child.parentNode.removeChild === 'function') {
        child.parentNode.removeChild(child);
      }
      child.parentNode = this;
      this.childNodes.push(child);
      if (child.nodeType === 1) this.children.push(child);
      return child;
    }
    removeChild(child) {
      const idx = this.childNodes.indexOf(child);
      if (idx !== -1) this.childNodes.splice(idx, 1);
      const cidx = this.children.indexOf(child);
      if (cidx !== -1) this.children.splice(cidx, 1);
      child.parentNode = null;
      return child;
    }
    addEventListener(type, fn) {
      if (!this._listeners.has(type)) this._listeners.set(type, []);
      this._listeners.get(type).push(fn);
    }
    removeEventListener(type, fn) {
      const list = this._listeners.get(type);
      if (!list) return;
      const idx = list.indexOf(fn);
      if (idx !== -1) list.splice(idx, 1);
    }
    dispatchEvent(event) {
      const ev = Object.assign({
        target: this,
        defaultPrevented: false,
        preventDefault() { this.defaultPrevented = true; }
      }, event || {});
      const list = (this._listeners.get(ev.type) || []).slice();
      for (const fn of list) fn(ev);
      return ev;
    }
    focus() {
      this.ownerDocument.activeElement = this;
    }
    _isFocusableMatch() {
      if (this.disabled || this.hasAttribute('disabled') || this.hasAttribute('hidden')) return false;
      if (this.getAttribute('aria-hidden') === 'true') return false;
      const tag = this.tagName;
      if (tag === 'BUTTON' || tag === 'SELECT' || tag === 'TEXTAREA') return true;
      if (tag === 'INPUT') return this.getAttribute('type') !== 'hidden';
      if (tag === 'A' || tag === 'AREA') return this.hasAttribute('href');
      if (this.hasAttribute('tabindex') && this.getAttribute('tabindex') !== '-1') return true;
      return false;
    }
    querySelectorAll(_selector) {
      const out = [];
      const walk = (node) => {
        for (const ch of node.children) {
          if (ch._isFocusableMatch()) out.push(ch);
          walk(ch);
        }
      };
      walk(this);
      return out;
    }
    listenerCount(type) {
      return (this._listeners.get(type) || []).length;
    }
  }

  const doc = {
    activeElement: null,
    _listeners: new Map(),
    createElement(tag) {
      return new MockElement(tag, doc);
    },
    createTextNode(text) {
      return new MockTextNode(text);
    },
    addEventListener(type, fn) {
      if (!doc._listeners.has(type)) doc._listeners.set(type, []);
      doc._listeners.get(type).push(fn);
    },
    removeEventListener(type, fn) {
      const list = doc._listeners.get(type);
      if (!list) return;
      const idx = list.indexOf(fn);
      if (idx !== -1) list.splice(idx, 1);
    },
    dispatchEvent(event) {
      const ev = Object.assign({
        target: doc,
        defaultPrevented: false,
        preventDefault() { this.defaultPrevented = true; }
      }, event || {});
      const list = (doc._listeners.get(ev.type) || []).slice();
      for (const fn of list) fn(ev);
      return ev;
    },
    listenerCount(type) {
      return (doc._listeners.get(type) || []).length;
    }
  };
  doc.body = new MockElement('body', doc);
  return doc;
}

function loadComponent(jsPath) {
  const code = fs.readFileSync(jsPath, 'utf8');
  const document = createMockDOM();
  const windowObj = { document };
  const moduleObj = { exports: {} };
  const sandbox = {
    window: windowObj,
    document,
    module: moduleObj,
    exports: moduleObj.exports,
    console,
  };
  sandbox.globalThis = sandbox;
  vm.createContext(sandbox);
  vm.runInContext(code, sandbox, { filename: jsPath });
  return {
    document,
    window: windowObj,
    moduleExports: moduleObj.exports,
    TrafficModalDrawer: windowObj.TrafficModalDrawer,
  };
}
"""


def _run_node_script(script_body: str) -> dict:
    assert shutil.which("node"), "Node.js is required to run JS component tests"
    full_script = NODE_HARNESS_PREAMBLE + "\n" + script_body
    proc = subprocess.run(
        ["node", "-e", full_script, str(JS_PATH)],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise AssertionError(
            f"Node test script failed (rc={proc.returncode}):\n"
            f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )
    return json.loads(proc.stdout.strip()) if proc.stdout.strip() else {}


def test_exports_in_window_and_module_exports():
    result = _run_node_script(
        r"""
        const env = loadComponent(process.argv[1]);
        assert.strictEqual(typeof env.TrafficModalDrawer.createModalDrawer, 'function');
        assert.strictEqual(typeof env.moduleExports.createModalDrawer, 'function');
        assert.strictEqual(env.TrafficModalDrawer.createModalDrawer, env.moduleExports.createModalDrawer);
        console.log(JSON.stringify({ ok: true }));
        """
    )
    assert result["ok"] is True


def test_open_close_aria_and_focus_restoration():
    result = _run_node_script(
        r"""
        const env = loadComponent(process.argv[1]);
        const { document, TrafficModalDrawer } = env;
        const trigger = document.createElement('button');
        trigger.textContent = 'Open Modal';
        document.body.appendChild(trigger);
        trigger.focus();

        let closeCount = 0;
        const modal = TrafficModalDrawer.createModalDrawer({
          id: 'incident-modal',
          title: 'Incident Details',
          variant: 'modal',
          onClose: () => { closeCount += 1; }
        });

        // Initial closed ARIA state
        assert.strictEqual(modal.element.getAttribute('role'), 'dialog');
        assert.strictEqual(modal.element.getAttribute('aria-modal'), 'true');
        assert.strictEqual(modal.element.getAttribute('aria-labelledby'), 'incident-modal-title');
        assert.strictEqual(modal.titleElement.getAttribute('id'), 'incident-modal-title');
        assert.strictEqual(modal.titleElement.textContent, 'Incident Details');
        assert.strictEqual(modal.element.getAttribute('aria-hidden'), 'true');
        assert.strictEqual(modal.backdrop.getAttribute('aria-hidden'), 'true');
        assert.strictEqual(modal.backdrop.hasAttribute('hidden'), true);
        assert.strictEqual(modal.isOpen(), false);

        // Open moves focus to first focusable (close button) and updates ARIA
        modal.open(trigger);
        assert.strictEqual(modal.isOpen(), true);
        assert.strictEqual(modal.element.getAttribute('aria-hidden'), 'false');
        assert.strictEqual(modal.backdrop.getAttribute('aria-hidden'), 'false');
        assert.strictEqual(modal.backdrop.hasAttribute('hidden'), false);
        assert.strictEqual(modal.backdrop.classList.contains('tm-open'), true);
        assert.strictEqual(document.activeElement, modal.closeButton);

        // Close hides dialog, restores focus to trigger, and invokes onClose
        modal.close();
        assert.strictEqual(modal.isOpen(), false);
        assert.strictEqual(modal.element.getAttribute('aria-hidden'), 'true');
        assert.strictEqual(modal.backdrop.getAttribute('aria-hidden'), 'true');
        assert.strictEqual(modal.backdrop.hasAttribute('hidden'), true);
        assert.strictEqual(document.activeElement, trigger);
        assert.strictEqual(closeCount, 1);

        // Calling close() again is a no-op
        modal.close();
        assert.strictEqual(closeCount, 1);

        console.log(JSON.stringify({ closeCount }));
        """
    )
    assert result["closeCount"] == 1


def test_escape_key_and_backdrop_click_dismissal():
    result = _run_node_script(
        r"""
        const env = loadComponent(process.argv[1]);
        const { document, TrafficModalDrawer } = env;
        const trigger = document.createElement('button');
        document.body.appendChild(trigger);

        let closeCount = 0;
        const drawer = TrafficModalDrawer.createModalDrawer({
          id: 'alerts-drawer',
          title: 'Active Alerts',
          variant: 'drawer',
          onClose: () => { closeCount += 1; }
        });

        assert.strictEqual(drawer.element.classList.contains('tm-drawer'), true);
        assert.strictEqual(drawer.backdrop.classList.contains('tm-backdrop--drawer'), true);

        // Escape dismisses drawer and restores focus
        drawer.open(trigger);
        const escEvent = document.dispatchEvent({ type: 'keydown', key: 'Escape' });
        assert.strictEqual(escEvent.defaultPrevented, true);
        assert.strictEqual(drawer.isOpen(), false);
        assert.strictEqual(document.activeElement, trigger);
        assert.strictEqual(closeCount, 1);

        // Clicking inside dialog does NOT dismiss
        drawer.open(trigger);
        drawer.backdrop.dispatchEvent({ type: 'click', target: drawer.element });
        assert.strictEqual(drawer.isOpen(), true);
        assert.strictEqual(closeCount, 1);

        // Clicking backdrop itself DOES dismiss
        drawer.backdrop.dispatchEvent({ type: 'click', target: drawer.backdrop });
        assert.strictEqual(drawer.isOpen(), false);
        assert.strictEqual(document.activeElement, trigger);
        assert.strictEqual(closeCount, 2);

        console.log(JSON.stringify({ closeCount }));
        """
    )
    assert result["closeCount"] == 2


def test_tab_and_shift_tab_focus_trap_wraparound():
    result = _run_node_script(
        r"""
        const env = loadComponent(process.argv[1]);
        const { document, TrafficModalDrawer } = env;
        const trigger = document.createElement('button');
        document.body.appendChild(trigger);

        const modal = TrafficModalDrawer.createModalDrawer({
          id: 'trap-modal',
          title: 'Focus Trap Test'
        });

        const container = document.createElement('div');
        const input = document.createElement('input');
        input.setAttribute('type', 'text');
        const saveBtn = document.createElement('button');
        saveBtn.textContent = 'Save';
        container.appendChild(input);
        container.appendChild(saveBtn);
        modal.setBody(container);

        // Focusable order: [closeButton, input, saveBtn]
        modal.open(trigger);
        assert.strictEqual(document.activeElement, modal.closeButton);

        // Shift+Tab from first element wraps to last (saveBtn)
        const shiftTabWrap = document.dispatchEvent({ type: 'keydown', key: 'Tab', shiftKey: true });
        assert.strictEqual(shiftTabWrap.defaultPrevented, true);
        assert.strictEqual(document.activeElement, saveBtn);

        // Tab from last element wraps to first (closeButton)
        const tabWrap = document.dispatchEvent({ type: 'keydown', key: 'Tab', shiftKey: false });
        assert.strictEqual(tabWrap.defaultPrevented, true);
        assert.strictEqual(document.activeElement, modal.closeButton);

        // Tab from middle element (input) lets native focus advance (not prevented)
        input.focus();
        const middleTab = document.dispatchEvent({ type: 'keydown', key: 'Tab', shiftKey: false });
        assert.strictEqual(middleTab.defaultPrevented, false);

        console.log(JSON.stringify({ wrapped: true }));
        """
    )
    assert result["wrapped"] is True


def test_safe_set_title_and_set_body_prevents_xss():
    result = _run_node_script(
        r"""
        const env = loadComponent(process.argv[1]);
        const { document, TrafficModalDrawer } = env;

        const modal = TrafficModalDrawer.createModalDrawer({
          id: 'xss-modal',
          title: 'Initial'
        });

        const xssTitle = '<img src=x onerror=alert(1)>';
        const xssBody = '<script>alert("xss")</script><b>bold</b>';

        modal.setTitle(xssTitle);
        assert.strictEqual(modal.titleElement.textContent, xssTitle);
        assert.strictEqual(modal.titleElement.children.length, 0);

        modal.setBody(xssBody);
        assert.strictEqual(modal.bodyElement.textContent, xssBody);
        assert.strictEqual(modal.bodyElement.children.length, 0);

        // Replacing body with a safe DOM node clears previous text and appends node
        const p = document.createElement('p');
        p.textContent = 'Safe paragraph';
        modal.setBody(p);
        assert.strictEqual(modal.bodyElement.children.length, 1);
        assert.strictEqual(modal.bodyElement.children[0], p);
        assert.strictEqual(modal.bodyElement.textContent, 'Safe paragraph');

        console.log(JSON.stringify({ safe: true }));
        """
    )
    assert result["safe"] is True


def test_destroy_removes_listeners_and_detaches():
    result = _run_node_script(
        r"""
        const env = loadComponent(process.argv[1]);
        const { document, TrafficModalDrawer } = env;
        const trigger = document.createElement('button');
        document.body.appendChild(trigger);

        let closeCount = 0;
        const modal = TrafficModalDrawer.createModalDrawer({
          id: 'destroy-modal',
          title: 'Cleanup Test',
          onClose: () => { closeCount += 1; }
        });

        modal.open(trigger);
        assert.strictEqual(document.listenerCount('keydown'), 1);
        assert.strictEqual(modal.backdrop.listenerCount('click'), 1);
        assert.strictEqual(modal.closeButton.listenerCount('click'), 1);
        assert.strictEqual(modal.backdrop.parentNode, document.body);

        modal.destroy();
        assert.strictEqual(document.listenerCount('keydown'), 0);
        assert.strictEqual(modal.backdrop.listenerCount('click'), 0);
        assert.strictEqual(modal.closeButton.listenerCount('click'), 0);
        assert.strictEqual(modal.backdrop.parentNode, null);
        assert.strictEqual(modal.isOpen(), false);

        // Subsequent interactions after destroy do nothing
        modal.open(trigger);
        assert.strictEqual(modal.isOpen(), false);
        document.dispatchEvent({ type: 'keydown', key: 'Escape' });
        assert.strictEqual(closeCount, 0);

        console.log(JSON.stringify({ destroyed: true }));
        """
    )
    assert result["destroyed"] is True


def test_static_csp_and_css_hygiene():
    js_src = JS_PATH.read_text(encoding="utf-8")
    css_src = CSS_PATH.read_text(encoding="utf-8")

    # Strict CSP checks on JS
    assert "'use strict'" in js_src
    for forbidden in ("innerHTML", "outerHTML", "eval(", "new Function", "onclick=", "http://", "https://"):
        assert forbidden not in js_src, f"Forbidden pattern {forbidden!r} found in modal_drawer.js"

    # Static CSS checks: zero external imports/CDNs, required variants & accessibility rules
    assert "@import" not in css_src
    assert not re.search(r"https?://|//cdn\.", css_src, re.IGNORECASE)
    assert ".tm-modal" in css_src
    assert ".tm-drawer" in css_src
    assert ":focus-visible" in css_src
    assert "prefers-reduced-motion: reduce" in css_src
    assert "backdrop-filter" in css_src
    assert re.search(r"min-width:\s*44px", css_src)
    assert re.search(r"min-height:\s*44px", css_src)
