"""Tests for dashboard/static/js/session_manager_ui.js using Node.js vm + mock DOM."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
JS_PATH = ROOT / "dashboard" / "static" / "js" / "session_manager_ui.js"


def _run_node_vm(script_body: str) -> dict:
    """Execute a Node.js harness that loads session_manager_ui.js inside vm."""
    if shutil.which("node") is None:
        pytest.skip("node runtime not available")

    harness = f"""
const fs = require("fs");
const vm = require("vm");

const jsPath = {json.dumps(str(JS_PATH))};
const source = fs.readFileSync(jsPath, "utf8");

function createMockDOM() {{
  let innerHtmlWriteCount = 0;
  let outerHtmlWriteCount = 0;

  function makeNode(tagName, ownerDocument) {{
    const attrs = Object.create(null);
    const listeners = Object.create(null);
    const classSet = new Set();

    const node = {{
      tagName: String(tagName).toUpperCase(),
      ownerDocument,
      parentNode: null,
      children: [],
      value: "",
      disabled: false,
      _textContent: "",
      get className() {{
        return Array.from(classSet).join(" ");
      }},
      set className(val) {{
        classSet.clear();
        String(val || "")
          .split(/\\s+/)
          .filter(Boolean)
          .forEach((c) => classSet.add(c));
      }},
      classList: {{
        add(c) {{ classSet.add(c); }},
        remove(c) {{ classSet.delete(c); }},
        contains(c) {{ return classSet.has(c); }},
        toggle(c, force) {{
          if (force === undefined) {{
            if (classSet.has(c)) {{ classSet.delete(c); return false; }}
            classSet.add(c); return true;
          }}
          if (force) classSet.add(c);
          else classSet.delete(c);
          return Boolean(force);
        }},
      }},
      get textContent() {{
        if (this.children.length === 0) return this._textContent;
        return this.children.map((c) => c.textContent).join("");
      }},
      set textContent(val) {{
        this.children.forEach((c) => {{ c.parentNode = null; }});
        this.children = [];
        this._textContent = val === null || val === undefined ? "" : String(val);
      }},
      get innerHTML() {{
        return "";
      }},
      set innerHTML(_val) {{
        innerHtmlWriteCount += 1;
        throw new Error("CSP violation: innerHTML assignment is forbidden");
      }},
      get outerHTML() {{
        return "";
      }},
      set outerHTML(_val) {{
        outerHtmlWriteCount += 1;
        throw new Error("CSP violation: outerHTML assignment is forbidden");
      }},
      get firstChild() {{
        return this.children.length > 0 ? this.children[0] : null;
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
      setAttribute(k, v) {{
        attrs[k] = String(v);
        if (k === "disabled") this.disabled = true;
      }},
      getAttribute(k) {{
        return Object.prototype.hasOwnProperty.call(attrs, k) ? attrs[k] : null;
      }},
      hasAttribute(k) {{
        return Object.prototype.hasOwnProperty.call(attrs, k);
      }},
      removeAttribute(k) {{
        delete attrs[k];
        if (k === "disabled") this.disabled = false;
      }},
      addEventListener(type, fn) {{
        (listeners[type] = listeners[type] || []).push(fn);
      }},
      dispatchEvent(evt) {{
        const eventObj = Object.assign(
          {{
            defaultPrevented: false,
            preventDefault() {{ this.defaultPrevented = true; }},
            target: this,
          }},
          evt || {{}}
        );
        (listeners[eventObj.type] || []).forEach((fn) => fn(eventObj));
        return eventObj;
      }},
      click() {{
        return this.dispatchEvent({{ type: "click" }});
      }},
      _attrs: attrs,
    }};
    return node;
  }}

  const doc = {{
    createElement(tag) {{
      return makeNode(tag, doc);
    }},
  }};

  function walk(root, visitor) {{
    visitor(root);
    for (const child of root.children) {{
      walk(child, visitor);
    }}
  }}

  function findAll(root, predicate) {{
    const out = [];
    walk(root, (n) => {{
      if (predicate(n)) out.push(n);
    }});
    return out;
  }}

  function findOne(root, predicate) {{
    return findAll(root, predicate)[0] || null;
  }}

  function collectAllTextAndAttrs(root) {{
    const parts = [];
    walk(root, (n) => {{
      if (n.children.length === 0 && n._textContent) parts.push(n._textContent);
      for (const k of Object.keys(n._attrs)) {{
        parts.push(k + "=" + n._attrs[k]);
      }}
    }});
    return parts.join("\\n");
  }}

  return {{
    document: doc,
    findAll,
    findOne,
    collectAllTextAndAttrs,
    getForbiddenWrites: () => ({{ innerHtmlWriteCount, outerHtmlWriteCount }}),
  }};
}}

function loadModule(mode, extraGlobals) {{
  const sandbox = Object.assign({{ console, Date, Object, Array, String, Number, Boolean, RegExp, Error }}, extraGlobals || {{}});
  if (mode === "browser") {{
    sandbox.window = sandbox;
  }} else if (mode === "commonjs") {{
    sandbox.module = {{ exports: {{}} }};
    sandbox.exports = sandbox.module.exports;
  }} else {{
    sandbox.window = sandbox;
    sandbox.module = {{ exports: {{}} }};
    sandbox.exports = sandbox.module.exports;
  }}
  vm.runInNewContext(source, sandbox, {{ filename: jsPath }});
  return mode === "commonjs" ? sandbox.module.exports : sandbox.window.TrafficSessionManagerUI;
}}

(async () => {{
{script_body}
}})().catch((err) => {{
  console.error(err && err.stack ? err.stack : String(err));
  process.exit(1);
}});
"""
    proc = subprocess.run(
        ["node", "-e", harness],
        capture_output=True,
        text=True,
        check=False,
        timeout=20,
    )
    assert proc.returncode == 0, (
        f"Node harness failed (exit {proc.returncode}):\n"
        f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    )
    return json.loads(proc.stdout)


def test_static_csp_and_module_compliance():
    """Verify strict CSP compliance, IIFE + strict mode, and zero external URLs."""
    assert JS_PATH.exists(), f"Missing {JS_PATH}"
    code = JS_PATH.read_text(encoding="utf-8")

    assert re.search(r"""['"]use strict['"]""", code), "Must use strict mode"
    assert "TrafficSessionManagerUI" in code
    assert "module.exports" in code

    forbidden_patterns = [
        (r"\beval\s*\(", "eval() is forbidden by strict CSP"),
        (r"\bnew\s+Function\b", "new Function is forbidden by strict CSP"),
        (r"\.innerHTML\b", "innerHTML is forbidden"),
        (r"\.outerHTML\b", "outerHTML is forbidden"),
        (r"\.insertAdjacentHTML\b", "insertAdjacentHTML is forbidden"),
        (r"\bdocument\.write\b", "document.write is forbidden"),
        (r"""\bon[a-z]+\s*=\s*['"]""", "inline event handlers are forbidden"),
        (r"https?://", "external/CDN URLs are forbidden"),
        (r"javascript:", "javascript: URLs are forbidden"),
    ]
    for pattern, message in forbidden_patterns:
        assert not re.search(pattern, code, re.IGNORECASE), message


def test_dual_environment_exports():
    """Works in both browser (window.TrafficSessionManagerUI) and Node vm (module.exports)."""
    result = _run_node_vm(
        """
const browserApi = loadModule("browser");
const cjsApi = loadModule("commonjs");
console.log(JSON.stringify({
  browserKeys: Object.keys(browserApi).sort(),
  cjsKeys: Object.keys(cjsApi).sort(),
  sameFunctions: typeof browserApi.formatSessionRow === "function"
    && typeof browserApi.validateApiKeyRequest === "function"
    && typeof browserApi.createSessionManagerUI === "function"
    && typeof cjsApi.formatSessionRow === "function"
    && typeof cjsApi.validateApiKeyRequest === "function"
    && typeof cjsApi.createSessionManagerUI === "function",
}));
"""
    )
    assert result["browserKeys"] == result["cjsKeys"]
    assert result["sameFunctions"] is True


def test_format_session_row_masking_and_flags():
    """formatSessionRow masks sensitive IDs, flags current session, and formats client/timestamp."""
    result = _run_node_vm(
        """
const api = loadModule("commonjs");
const current = api.formatSessionRow({
  id: "sess_9f8e7d6c5b4a3210",
  isCurrent: true,
  ip: "10.24.0.12",
  userAgent: "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/126.0.0.0 Safari/537.36",
  lastSeen: "2026-05-01T14:22:09Z",
});
const other = api.formatSessionRow({
  session_id: "abcdef1234567890",
  is_current: false,
  ip_address: "192.168.1.55",
  user_agent: "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) Gecko/20100101 Firefox/127.0",
  last_seen: 1777645329,
});
const shortId = api.formatSessionRow({ id: "ab12" });
const mediumId = api.formatSessionRow({ id: "12345678" });
const emptyRow = api.formatSessionRow(null);

console.log(JSON.stringify({ current, other, shortId, mediumId, emptyRow }));
"""
    )
    cur = result["current"]
    assert cur["maskedId"] == "sess_••••3210"
    assert "9f8e7d6c5b4a" not in cur["maskedId"]
    assert cur["isCurrent"] is True
    assert cur["canRevoke"] is False
    assert cur["statusLabel"] == "Current session"
    assert cur["ip"] == "10.24.0.12"
    assert cur["userAgentSummary"] == "Chrome / Linux"
    assert "10.24.0.12" in cur["clientSummary"]
    assert "Chrome / Linux" in cur["clientSummary"]
    assert cur["lastSeen"] == "2026-05-01 14:22:09 UTC"

    other = result["other"]
    assert other["maskedId"] == "abcd••••7890"
    assert "ef123456" not in other["maskedId"]
    assert other["isCurrent"] is False
    assert other["canRevoke"] is True
    assert other["userAgentSummary"] == "Firefox / macOS"
    assert other["lastSeen"].endswith(" UTC")

    assert result["shortId"]["maskedId"] == "••••"
    assert result["mediumId"]["maskedId"] == "••••5678"
    assert result["emptyRow"]["maskedId"] == "—"
    assert result["emptyRow"]["isCurrent"] is False


def test_validate_api_key_request():
    """validateApiKeyRequest validates name length (3-64), role, and non-empty scopes."""
    result = _run_node_vm(
        """
const api = loadModule("commonjs");
const cases = {
  validArray: api.validateApiKeyRequest({
    name: "  Dispatch Console Key  ",
    role: "Operator",
    scopes: ["read:status", "write:override", "read:status"],
  }),
  validMinMax: [
    api.validateApiKeyRequest({ name: "abc", role: "viewer", scopes: ["read:metrics"] }),
    api.validateApiKeyRequest({ name: "a".repeat(64), role: "admin", scopes: ["admin:*"] }),
  ],
  tooShort: api.validateApiKeyRequest({ name: "ab", role: "viewer", scopes: ["read:status"] }),
  tooLong: api.validateApiKeyRequest({ name: "a".repeat(65), role: "viewer", scopes: ["read:status"] }),
  emptyName: api.validateApiKeyRequest({ name: "   ", role: "viewer", scopes: ["read:status"] }),
  controlChars: api.validateApiKeyRequest({ name: "bad\\nname", role: "viewer", scopes: ["read:status"] }),
  badRole: api.validateApiKeyRequest({ name: "Valid Name", role: "superadmin", scopes: ["read:status"] }),
  emptyScopes: api.validateApiKeyRequest({ name: "Valid Name", role: "viewer", scopes: [] }),
  whitespaceScopes: api.validateApiKeyRequest({ name: "Valid Name", role: "viewer", scopes: ["   ", ""] }),
  missingAll: api.validateApiKeyRequest(null),
};
console.log(JSON.stringify(cases));
"""
    )
    assert result["validArray"]["valid"] is True
    assert result["validArray"]["errors"] == []
    assert result["validArray"]["normalized"] == {
        "name": "Dispatch Console Key",
        "role": "operator",
        "scopes": ["read:status", "write:override"],
    }
    assert result["validMinMax"][0]["valid"] is True
    assert result["validMinMax"][1]["valid"] is True

    for invalid_key in (
        "tooShort",
        "tooLong",
        "emptyName",
        "controlChars",
        "badRole",
        "emptyScopes",
        "whitespaceScopes",
        "missingAll",
    ):
        assert result[invalid_key]["valid"] is False, f"Expected {invalid_key} to be invalid"
        assert len(result[invalid_key]["errors"]) >= 1
        assert result[invalid_key]["normalized"] is None


def test_session_manager_ui_sessions_and_revoke_flows():
    """Tests session rendering, current-session protection, individual revoke, and revoke-others."""
    result = _run_node_vm(
        """
const dom = createMockDOM();
const api = loadModule("browser", { document: dom.document });
const container = dom.document.createElement("div");

const revokedIds = [];
let revokeOthersCalls = 0;

const ui = api.createSessionManagerUI(container, {
  onRevokeSession(id) { revokedIds.push(id); },
  onRevokeOthers() { revokeOthersCalls += 1; },
});

const sessions = [
  {
    id: "sess_current_secret_1111",
    isCurrent: true,
    ip: "10.0.0.1",
    userAgent: "Chrome/125.0 Linux",
    lastSeen: "2026-05-01T10:00:00Z",
  },
  {
    id: "sess_other_secret_2222",
    isCurrent: false,
    ip: "10.0.0.2",
    userAgent: "Firefox/126.0 Windows",
    lastSeen: "2026-05-01T09:50:00Z",
  },
];

ui.renderSessions(sessions);

const allDomText = dom.collectAllTextAndAttrs(container);
const rows = dom.findAll(container, (n) => n.tagName === "LI" && n.classList.contains("sm-session-row"));
const revokeBtns = rows.map((r) => dom.findOne(r, (n) => n.getAttribute("data-action") === "revoke-session"));
const revokeOthersBtn = dom.findOne(container, (n) => n.getAttribute("data-action") === "revoke-others");

// Clicking disabled current-session button should not revoke
revokeBtns[0].click();
// Clicking non-current session button revokes it
revokeBtns[1].click();
// Clicking revoke-others triggers callback
const revokeOthersDisabledBefore = revokeOthersBtn.disabled;
revokeOthersBtn.click();

// Re-render with only current session -> revoke-others becomes disabled
ui.renderSessions([sessions[0]]);
const revokeOthersDisabledOnlyCurrent = revokeOthersBtn.disabled;
revokeOthersBtn.click();

console.log(JSON.stringify({
  rowCount: rows.length,
  currentDisabled: revokeBtns[0].disabled,
  otherDisabled: revokeBtns[1].disabled,
  currentFlag: rows[0].getAttribute("data-current"),
  revokedIds,
  revokeOthersCalls,
  revokeOthersDisabledBefore,
  revokeOthersDisabledOnlyCurrent,
  rawSecretLeakedInDom: allDomText.includes("current_secret") || allDomText.includes("other_secret"),
  maskedPresentInDom: allDomText.includes("sess_••••1111") && allDomText.includes("sess_••••2222"),
  forbiddenWrites: dom.getForbiddenWrites(),
}));
"""
    )
    assert result["rowCount"] == 2
    assert result["currentDisabled"] is True
    assert result["otherDisabled"] is False
    assert result["currentFlag"] == "true"
    assert result["revokedIds"] == ["sess_other_secret_2222"]
    assert result["revokeOthersCalls"] == 1
    assert result["revokeOthersDisabledBefore"] is False
    assert result["revokeOthersDisabledOnlyCurrent"] is True
    assert result["rawSecretLeakedInDom"] is False
    assert result["maskedPresentInDom"] is True
    assert result["forbiddenWrites"] == {"innerHtmlWriteCount": 0, "outerHtmlWriteCount": 0}


def test_session_manager_ui_api_keys_and_one_time_secret_wipe():
    """Tests API key creation/revocation and immediate DOM+memory wipe on secret banner dismiss."""
    result = _run_node_vm(
        """
const dom = createMockDOM();
const copiedValues = [];
const api = loadModule("browser", {
  document: dom.document,
  navigator: {
    clipboard: {
      writeText(val) {
        copiedValues.push(val);
        return Promise.resolve();
      },
    },
  },
});

const container = dom.document.createElement("div");
const createdPayloads = [];
const revokedKeyIds = [];

const ui = api.createSessionManagerUI(container, {
  onCreateKey(payload) {
    createdPayloads.push(payload);
  },
  onRevokeKey(id) {
    revokedKeyIds.push(id);
  },
});

const form = dom.findOne(container, (n) => n.getAttribute("data-testid") === "create-key-form");
const nameInput = dom.findOne(form, (n) => n.getAttribute("name") === "name");
const roleSelect = dom.findOne(form, (n) => n.getAttribute("name") === "role");
const scopesInput = dom.findOne(form, (n) => n.getAttribute("name") === "scopes");
const errorBox = dom.findOne(form, (n) => n.getAttribute("data-testid") === "key-form-error");

// 1. Invalid submission (too short name, empty scopes)
nameInput.value = "no";
roleSelect.value = "operator";
scopesInput.value = "";
form.dispatchEvent({ type: "submit" });
const errorShownOnInvalid = !errorBox.classList.contains("hidden") && errorBox.textContent.length > 0;

// 2. Valid submission
nameInput.value = "Telemetry Exporter";
roleSelect.value = "operator";
scopesInput.value = "read:status, read:metrics";
form.dispatchEvent({ type: "submit" });
const errorHiddenOnValid = errorBox.classList.contains("hidden");

// 3. Render keys & revoke one
ui.renderApiKeys([
  { id: "key_live_0001", name: "Telemetry Exporter", role: "operator", scopes: ["read:status"], revoked: false },
  { id: "key_dead_0002", name: "Old Key", role: "viewer", scopes: ["read:status"], revoked: true },
]);
const keyButtons = dom.findAll(container, (n) => n.getAttribute("data-action") === "revoke-key");
keyButtons[0].click();
keyButtons[1].click();

// 4. One-time secret banner display, copy, and dismiss wipe
const secret = "stm_live_SUPER_SECRET_KEY_9876543210";
const banner = dom.findOne(container, (n) => n.getAttribute("data-testid") === "secret-key-banner");
const secretCode = dom.findOne(container, (n) => n.getAttribute("data-testid") === "secret-key-value");
const copyBtn = dom.findOne(container, (n) => n.getAttribute("data-action") === "copy-secret");
const dismissBtn = dom.findOne(container, (n) => n.getAttribute("data-action") === "dismiss-secret");

ui.showCreatedKeyOnce(secret);
const visibleWhenShown = !banner.classList.contains("hidden");
const codeTextWhenShown = secretCode.textContent;
const hasSecretWhenShown = ui.hasActiveSecret();

copyBtn.click();
await Promise.resolve();

dismissBtn.click();
const hiddenAfterDismiss = banner.classList.contains("hidden");
const codeTextAfterDismiss = secretCode.textContent;
const hasSecretAfterDismiss = ui.hasActiveSecret();
const domSnapshotAfterDismiss = dom.collectAllTextAndAttrs(container);

// Copy after dismiss must NOT copy anything
copyBtn.click();

console.log(JSON.stringify({
  errorShownOnInvalid,
  errorHiddenOnValid,
  createdPayloads,
  revokedKeyIds,
  revokedBtnDisabled: keyButtons[1].disabled,
  visibleWhenShown,
  codeTextWhenShown,
  hasSecretWhenShown,
  copiedValues,
  hiddenAfterDismiss,
  codeTextAfterDismiss,
  hasSecretAfterDismiss,
  secretStillInDomAfterDismiss: domSnapshotAfterDismiss.includes(secret),
}));
"""
    )
    assert result["errorShownOnInvalid"] is True
    assert result["errorHiddenOnValid"] is True
    assert result["createdPayloads"] == [
        {
            "name": "Telemetry Exporter",
            "role": "operator",
            "scopes": ["read:status", "read:metrics"],
        }
    ]
    assert result["revokedKeyIds"] == ["key_live_0001"]
    assert result["revokedBtnDisabled"] is True
    assert result["visibleWhenShown"] is True
    assert result["codeTextWhenShown"] == "stm_live_SUPER_SECRET_KEY_9876543210"
    assert result["hasSecretWhenShown"] is True
    assert result["copiedValues"] == ["stm_live_SUPER_SECRET_KEY_9876543210"]
    assert result["hiddenAfterDismiss"] is True
    assert result["codeTextAfterDismiss"] == ""
    assert result["hasSecretAfterDismiss"] is False
    assert result["secretStillInDomAfterDismiss"] is False


def test_xss_safe_rendering_of_user_agent_and_key_names():
    """Malicious HTML/JS strings in user-agent, IP, and key names are rendered safely as text."""
    result = _run_node_vm(
        """
const dom = createMockDOM();
const api = loadModule("browser", { document: dom.document });
const container = dom.document.createElement("div");
const ui = api.createSessionManagerUI(container, {});

const xssUa = '<script>alert("ua")</script>';
const xssIp = '<img src=x onerror=alert("ip")>';
const xssKeyName = '<svg onload=alert("key")>KeyName</svg>';

ui.render({
  sessions: [
    {
      id: "sess_xss_1234567890",
      isCurrent: false,
      ip: xssIp,
      userAgent: xssUa,
      lastSeen: "2026-05-01T12:00:00Z",
    },
  ],
  apiKeys: [
    {
      id: "key_xss_1234567890",
      name: xssKeyName,
      role: "viewer",
      scopes: ["read:status"],
    },
  ],
});

const injectedTags = dom.findAll(container, (n) =>
  ["SCRIPT", "IMG", "SVG", "IFRAME"].includes(n.tagName)
);
const clientEl = dom.findOne(container, (n) => n.classList.contains("sm-session-client"));
const keyNameEl = dom.findOne(container, (n) => n.classList.contains("sm-key-name"));

console.log(JSON.stringify({
  injectedTagCount: injectedTags.length,
  clientText: clientEl ? clientEl.textContent : "",
  keyNameText: keyNameEl ? keyNameEl.textContent : "",
  forbiddenWrites: dom.getForbiddenWrites(),
}));
"""
    )
    assert result["injectedTagCount"] == 0
    assert '<script>alert("ua")</script>' in result["clientText"]
    assert '<img src=x onerror=alert("ip")>' in result["clientText"]
    assert result["keyNameText"] == '<svg onload=alert("key")>KeyName</svg>'
    assert result["forbiddenWrites"] == {"innerHtmlWriteCount": 0, "outerHtmlWriteCount": 0}
