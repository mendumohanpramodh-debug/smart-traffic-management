"""Unit tests for dashboard/static/js/command_palette.js.

Executes the command palette module inside Node.js ``vm`` with a lightweight
mock DOM — zero dependency on cv2, PyYAML, or YOLO weights.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
JS_PATH = ROOT / "dashboard" / "static" / "js" / "command_palette.js"

NODE_BIN = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE_BIN is None, reason="Node.js is required for JS tests")


MOCK_DOM_HARNESS = r"""
const fs = require("fs");
const vm = require("vm");

function createMockDOM() {
  const forbiddenHtmlWrites = [];

  class MockElement {
    constructor(tagName, ownerDocument) {
      this.tagName = String(tagName).toUpperCase();
      this.ownerDocument = ownerDocument;
      this.parentNode = null;
      this.children = [];
      this.attributes = Object.create(null);
      this.listeners = Object.create(null);
      this._textContent = "";
      this.className = "";
      this.id = "";
      this.value = "";
      this.hidden = false;
      this.focused = false;
    }

    get firstChild() {
      return this.children.length > 0 ? this.children[0] : null;
    }

    get textContent() {
      if (this.children.length === 0) return this._textContent;
      return this.children.map((c) => c.textContent).join("");
    }

    set textContent(val) {
      this.children = [];
      this._textContent = val == null ? "" : String(val);
    }

    get innerHTML() {
      return "";
    }

    set innerHTML(val) {
      forbiddenHtmlWrites.push({ prop: "innerHTML", val });
      throw new Error("CSP violation: innerHTML assignment is forbidden");
    }

    get outerHTML() {
      return "";
    }

    set outerHTML(val) {
      forbiddenHtmlWrites.push({ prop: "outerHTML", val });
      throw new Error("CSP violation: outerHTML assignment is forbidden");
    }

    setAttribute(name, value) {
      const key = String(name);
      const val = String(value);
      this.attributes[key] = val;
      if (key === "id") this.id = val;
      if (key === "hidden") this.hidden = true;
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
      const key = String(name);
      delete this.attributes[key];
      if (key === "hidden") this.hidden = false;
    }

    appendChild(child) {
      if (child.parentNode) {
        child.parentNode.removeChild(child);
      }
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
      if (!this.listeners[type]) this.listeners[type] = [];
      this.listeners[type].push(fn);
    }

    removeEventListener(type, fn) {
      const list = this.listeners[type];
      if (!list) return;
      const idx = list.indexOf(fn);
      if (idx !== -1) list.splice(idx, 1);
    }

    dispatchEvent(event) {
      const list = (this.listeners[event.type] || []).slice();
      for (const fn of list) {
        fn(event);
      }
    }

    focus() {
      this.focused = true;
    }
  }

  const winListeners = Object.create(null);
  const mockWindow = {
    addEventListener(type, fn) {
      if (!winListeners[type]) winListeners[type] = [];
      winListeners[type].push(fn);
    },
    removeEventListener(type, fn) {
      const list = winListeners[type];
      if (!list) return;
      const idx = list.indexOf(fn);
      if (idx !== -1) list.splice(idx, 1);
    },
    dispatchEvent(event) {
      const list = (winListeners[event.type] || []).slice();
      for (const fn of list) {
        fn(event);
      }
    },
  };

  const mockDocument = {
    defaultView: mockWindow,
    createElement(tag) {
      return new MockElement(tag, mockDocument);
    },
  };

  const body = mockDocument.createElement("body");
  mockDocument.body = body;
  mockWindow.document = mockDocument;

  return { mockWindow, mockDocument, body, forbiddenHtmlWrites };
}

function loadPaletteModule(jsPath, withWindow) {
  const code = fs.readFileSync(jsPath, "utf8");
  const dom = createMockDOM();
  const moduleObj = { exports: {} };
  const sandbox = {
    module: moduleObj,
    exports: moduleObj.exports,
    console,
  };
  if (withWindow) {
    sandbox.window = dom.mockWindow;
    sandbox.document = dom.mockDocument;
  }
  vm.runInNewContext(code, sandbox, { filename: jsPath });
  return {
    api: withWindow ? sandbox.window.TrafficCommandPalette : moduleObj.exports,
    moduleExports: moduleObj.exports,
    dom,
  };
}
"""


def run_node_script(script_body: str) -> dict:
    """Run a JS snippet that prints a JSON object to stdout and return it."""
    full_script = (
        MOCK_DOM_HARNESS
        + "\nconst JS_PATH = "
        + json.dumps(str(JS_PATH))
        + ";\n"
        + script_body
    )
    proc = subprocess.run(
        [NODE_BIN, "-e", full_script],
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
    )
    assert proc.returncode == 0, f"Node script failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    return json.loads(proc.stdout)


def test_module_exports_in_browser_and_node_vm():
    result = run_node_script(
        r"""
        const browser = loadPaletteModule(JS_PATH, true);
        const nodeOnly = loadPaletteModule(JS_PATH, false);
        console.log(JSON.stringify({
          browserHasApi: Boolean(browser.api),
          browserMatchesExports: browser.api === browser.moduleExports,
          browserFns: Object.keys(browser.api).sort(),
          nodeFns: Object.keys(nodeOnly.api).sort(),
        }));
        """
    )
    assert result["browserHasApi"] is True
    assert result["browserMatchesExports"] is True
    expected = ["createCommandPalette", "mountCommandPalette", "searchCommands"]
    assert result["browserFns"] == expected
    assert result["nodeFns"] == expected


def test_search_commands_ranking_prefix_substring_subsequence():
    result = run_node_script(
        r"""
        const { api } = loadPaletteModule(JS_PATH, false);
        const commands = [
          { id: "subseq", title: "O-p-e-r-a-t-o-r View", category: "General" },
          { id: "substr", title: "Toggle Signal Override", category: "Signals" },
          { id: "prefix", title: "Signal Priority North", category: "Signals" },
          { id: "kw", title: "Emergency Corridor", category: "Safety", keywords: ["signal", "ambulance"] },
          { id: "shortcut", title: "Export CSV Report", category: "Analytics", shortcut: "Ctrl+Shift+E" },
          { id: "disabled", title: "Signal Reset All", category: "Signals", disabled: true },
        ];

        const emptyAll = api.searchCommands(commands, "").map((c) => c.id);
        const emptyNoDisabled = api.searchCommands(commands, "   ", { skipDisabled: true }).map((c) => c.id);

        // Ranking test specifically for "sig" -> prefix ("Signal Priority North") > substring ("Toggle Signal Override") > subsequence
        const rankInputs = [
          { id: "subseq_only", title: "Start Incident Grid", category: "Ops" },
          { id: "substr_only", title: "Assign Lane Priority", category: "Ops" },
          { id: "prefix_only", title: "Signal Phase Hold", category: "Ops" },
        ];
        const rankedSig = api.searchCommands(rankInputs, "sig").map((c) => c.id);

        const keywordHit = api.searchCommands(commands, "AMBULANCE").map((c) => c.id);
        const categoryHit = api.searchCommands(commands, "analytics").map((c) => c.id);
        const shortcutHit = api.searchCommands(commands, "shift+e").map((c) => c.id);
        const skipDisabledHit = api.searchCommands(commands, "signal", { skipDisabled: true }).map((c) => c.id);
        const includeDisabledFalseHit = api.searchCommands(commands, "signal", { includeDisabled: false }).map((c) => c.id);

        console.log(JSON.stringify({
          emptyAll,
          emptyNoDisabled,
          rankedSig,
          keywordHit,
          categoryHit,
          shortcutHit,
          skipDisabledHit,
          includeDisabledFalseHit,
        }));
        """
    )
    assert result["emptyAll"] == ["subseq", "substr", "prefix", "kw", "shortcut", "disabled"]
    assert result["emptyNoDisabled"] == ["subseq", "substr", "prefix", "kw", "shortcut"]
    assert result["rankedSig"] == ["prefix_only", "substr_only", "subseq_only"]
    assert result["keywordHit"] == ["kw"]
    assert result["categoryHit"] == ["shortcut"]
    assert result["shortcutHit"] == ["shortcut"]
    assert "disabled" not in result["skipDisabledHit"]
    assert "disabled" not in result["includeDisabledFalseHit"]
    assert result["skipDisabledHit"][0] == "prefix"


def test_create_command_palette_navigation_execution_and_registry():
    result = run_node_script(
        r"""
        const { api } = loadPaletteModule(JS_PATH, false);
        const executed = [];
        let closeCount = 0;

        const palette = api.createCommandPalette({
          commands: [
            { id: "north", title: "Force North Green", action: (c) => executed.push("action:" + c.id) },
            { id: "south", title: "Force South Green", action: (c) => executed.push("action:" + c.id) },
            { id: "locked", title: "Maintenance Lock", disabled: true, action: () => executed.push("bad") },
          ],
          onExecute: (c) => executed.push("onExecute:" + c.id),
          onClose: () => { closeCount += 1; },
        });

        const initialOpen = palette.isOpen();
        palette.open();
        const afterOpen = palette.isOpen();
        const startIdx = palette.getActiveIndex();

        // ArrowUp from 0 wraps to last (2)
        palette.handleKeyDown({ key: "ArrowUp", preventDefault() {} });
        const afterWrapUp = palette.getActiveIndex();

        // ArrowDown from last (2) wraps to 0
        palette.handleKeyDown({ key: "ArrowDown", preventDefault() {} });
        const afterWrapDown = palette.getActiveIndex();

        // Move to index 1 ("south") and press Enter
        palette.handleKeyDown({ key: "ArrowDown", preventDefault() {} });
        palette.handleKeyDown({ key: "Enter", preventDefault() {} });
        const openAfterEnter = palette.isOpen();

        // Reopen and test Escape
        palette.open();
        palette.handleKeyDown({ key: "Escape", preventDefault() {} });
        const openAfterEscape = palette.isOpen();

        // Test registerCommand, setQuery, getResults, unregisterCommand
        palette.open();
        palette.registerCommand({ id: "east", title: "Force East Green" });
        const queryEast = palette.setQuery("east").map((c) => c.id);
        const removedEast = palette.unregisterCommand("east");
        const removedMissing = palette.unregisterCommand("nonexistent");
        const queryAfterRemove = palette.getResults().map((c) => c.id);

        // Disabled command should not execute
        palette.setQuery("maintenance");
        const disabledExec = palette.executeSelected();

        console.log(JSON.stringify({
          initialOpen,
          afterOpen,
          startIdx,
          afterWrapUp,
          afterWrapDown,
          openAfterEnter,
          openAfterEscape,
          executed,
          closeCount,
          queryEast,
          removedEast,
          removedMissing,
          queryAfterRemove,
          disabledExec,
        }));
        """
    )
    assert result["initialOpen"] is False
    assert result["afterOpen"] is True
    assert result["startIdx"] == 0
    assert result["afterWrapUp"] == 2
    assert result["afterWrapDown"] == 0
    assert result["openAfterEnter"] is False
    assert result["openAfterEscape"] is False
    assert result["executed"] == ["action:south", "onExecute:south"]
    assert result["closeCount"] == 2
    assert result["queryEast"] == ["east"]
    assert result["removedEast"] is True
    assert result["removedMissing"] is False
    assert result["queryAfterRemove"] == []
    assert result["disabledExec"] is None


def test_mount_command_palette_aria_shortcuts_xss_and_teardown():
    result = run_node_script(
        r"""
        const { api, dom } = loadPaletteModule(JS_PATH, true);
        const executed = [];
        const xssTitle = '<img src=x onerror="alert(1)"><script>alert(2)</script>';

        const palette = api.createCommandPalette({
          commands: [
            { id: "xss", title: xssTitle, category: "<b>Alerts</b>", shortcut: "Ctrl+1" },
            { id: "safe", title: "Clear Priority Override", category: "Signals", shortcut: "Ctrl+2" },
          ],
          onExecute: (c) => executed.push(c.id),
        });

        const mounted = api.mountCommandPalette(dom.body, palette);
        const dialog = mounted.element;
        const input = mounted.input;
        const listbox = mounted.listbox;

        const closedAria = {
          dialogRole: dialog.getAttribute("role"),
          dialogModal: dialog.getAttribute("aria-modal"),
          dialogHidden: dialog.hidden,
          inputRole: input.getAttribute("role"),
          expanded: input.getAttribute("aria-expanded"),
          controls: input.getAttribute("aria-controls"),
          listboxId: listbox.getAttribute("id"),
          listboxRole: listbox.getAttribute("role"),
        };

        // Trigger Ctrl+K on window to open
        let prevented = false;
        dom.mockWindow.dispatchEvent({
          type: "keydown",
          key: "k",
          ctrlKey: true,
          metaKey: false,
          altKey: false,
          preventDefault() { prevented = true; },
        });

        const openAria = {
          prevented,
          dialogHidden: dialog.hidden,
          expanded: input.getAttribute("aria-expanded"),
          activeDescendant: input.getAttribute("aria-activedescendant"),
          focused: input.focused,
          optionCount: listbox.children.length,
          firstOptionRole: listbox.children[0].getAttribute("role"),
          firstOptionSelected: listbox.children[0].getAttribute("aria-selected"),
          firstOptionId: listbox.children[0].getAttribute("id"),
          secondOptionSelected: listbox.children[1].getAttribute("aria-selected"),
          // Verify XSS payload is rendered strictly as textContent with no injected tags
          firstTitleTag: listbox.children[0].children[0].tagName,
          firstTitleText: listbox.children[0].children[0].textContent,
          firstTitleChildCount: listbox.children[0].children[0].children.length,
        };

        // ArrowDown via input keydown moves aria-selected & aria-activedescendant
        input.dispatchEvent({ type: "keydown", key: "ArrowDown", preventDefault() {} });
        const afterNav = {
          activeDescendant: input.getAttribute("aria-activedescendant"),
          firstSelected: listbox.children[0].getAttribute("aria-selected"),
          secondSelected: listbox.children[1].getAttribute("aria-selected"),
          secondId: listbox.children[1].getAttribute("id"),
        };

        // Cmd+K closes the open palette
        dom.mockWindow.dispatchEvent({
          type: "keydown",
          key: "K",
          ctrlKey: false,
          metaKey: true,
          altKey: false,
          preventDefault() {},
        });
        const closedAfterCmdK = !palette.isOpen() && input.getAttribute("aria-expanded") === "false";

        // Teardown via destroy() unmounts DOM and unbinds Ctrl+K
        mounted.destroy();
        const childrenAfterDestroy = dom.body.children.length;
        dom.mockWindow.dispatchEvent({
          type: "keydown",
          key: "k",
          ctrlKey: true,
          metaKey: false,
          altKey: false,
          preventDefault() {},
        });
        const openAfterDestroyShortcut = palette.isOpen();

        console.log(JSON.stringify({
          closedAria,
          openAria,
          afterNav,
          closedAfterCmdK,
          childrenAfterDestroy,
          openAfterDestroyShortcut,
          forbiddenHtmlWrites: dom.forbiddenHtmlWrites.length,
        }));
        """
    )
    assert result["closedAria"]["dialogRole"] == "dialog"
    assert result["closedAria"]["dialogModal"] == "true"
    assert result["closedAria"]["dialogHidden"] is True
    assert result["closedAria"]["inputRole"] == "combobox"
    assert result["closedAria"]["expanded"] == "false"
    assert result["closedAria"]["controls"] == result["closedAria"]["listboxId"]
    assert result["closedAria"]["listboxRole"] == "listbox"

    assert result["openAria"]["prevented"] is True
    assert result["openAria"]["dialogHidden"] is False
    assert result["openAria"]["expanded"] == "true"
    assert result["openAria"]["focused"] is True
    assert result["openAria"]["optionCount"] == 2
    assert result["openAria"]["firstOptionRole"] == "option"
    assert result["openAria"]["firstOptionSelected"] == "true"
    assert result["openAria"]["secondOptionSelected"] == "false"
    assert result["openAria"]["activeDescendant"] == result["openAria"]["firstOptionId"]
    assert result["openAria"]["firstTitleTag"] == "SPAN"
    assert result["openAria"]["firstTitleText"] == '<img src=x onerror="alert(1)"><script>alert(2)</script>'
    assert result["openAria"]["firstTitleChildCount"] == 0

    assert result["afterNav"]["firstSelected"] == "false"
    assert result["afterNav"]["secondSelected"] == "true"
    assert result["afterNav"]["activeDescendant"] == result["afterNav"]["secondId"]

    assert result["closedAfterCmdK"] is True
    assert result["childrenAfterDestroy"] == 0
    assert result["openAfterDestroyShortcut"] is False
    assert result["forbiddenHtmlWrites"] == 0


def test_mount_command_palette_input_filtering_empty_state_and_click():
    result = run_node_script(
        r"""
        const { api, dom } = loadPaletteModule(JS_PATH, true);
        const executed = [];
        const palette = api.createCommandPalette({
          commands: [
            { id: "north", title: "Priority North 30s", category: "Signals" },
            { id: "audit", title: "Open Audit Log", category: "Admin" },
          ],
          onExecute: (c) => executed.push(c.id),
        });

        const mounted = api.mountCommandPalette(dom.body, palette);
        palette.open();

        // Filter to no matches -> empty state rendered and aria-activedescendant cleared
        mounted.input.value = "zzzz-no-match";
        mounted.input.dispatchEvent({ type: "input" });
        const emptyState = {
          childCount: mounted.listbox.children.length,
          role: mounted.listbox.children[0].getAttribute("role"),
          text: mounted.listbox.children[0].textContent,
          activeDescendant: mounted.input.getAttribute("aria-activedescendant"),
        };

        // Filter to "audit" and click the matching option
        mounted.input.value = "audit";
        mounted.input.dispatchEvent({ type: "input" });
        const filteredCount = mounted.listbox.children.length;
        mounted.listbox.children[0].dispatchEvent({ type: "click" });

        console.log(JSON.stringify({
          emptyState,
          filteredCount,
          executed,
          openAfterClick: palette.isOpen(),
          inputValueAfterClose: mounted.input.value,
        }));
        """
    )
    assert result["emptyState"]["childCount"] == 1
    assert result["emptyState"]["role"] == "presentation"
    assert result["emptyState"]["text"] == "No matching commands"
    assert result["emptyState"]["activeDescendant"] is None
    assert result["filteredCount"] == 1
    assert result["executed"] == ["audit"]
    assert result["openAfterClick"] is False
    assert result["inputValueAfterClose"] == ""


def test_static_csp_and_isolation_assertions():
    source = JS_PATH.read_text(encoding="utf-8")

    assert '"use strict"' in source or "'use strict'" in source
    assert "window.TrafficCommandPalette" in source
    assert "module.exports" in source

    forbidden_patterns = [
        (r"\beval\s*\(", "eval() is forbidden under strict CSP"),
        (r"\bnew\s+Function\b", "new Function is forbidden under strict CSP"),
        (r"\binnerHTML\b", "innerHTML is forbidden (use createElement + textContent)"),
        (r"\bouterHTML\b", "outerHTML is forbidden"),
        (r"\binsertAdjacentHTML\b", "insertAdjacentHTML is forbidden"),
        (r"\bdocument\.write\b", "document.write is forbidden"),
        (r"\bon[a-z]+\s*=\s*['\"]", "inline HTML event handlers are forbidden"),
        (r"https?://", "external CDN or network URLs are forbidden"),
    ]
    for pattern, reason in forbidden_patterns:
        assert re.search(pattern, source) is None, f"CSP check failed: {reason}"
