"""Shared Node.js ``vm.runInNewContext`` DOM harness for dashboard JS unit tests."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
APP_JS = ROOT / "dashboard" / "static" / "js" / "app.js"
DASHBOARD_JS = ROOT / "dashboard" / "static" / "js" / "dashboard.js"


def build_dashboard_harness(
    script: str,
    *,
    role: str = "",
    elements_js: str = "{}",
    fetch_handler_js: str | None = None,
    extra_setup_js: str = "",
    csrf_token: str = "test-csrf",
) -> str:
    """Build a Node.js script that loads ``app.js`` and ``dashboard.js`` in a fake DOM."""
    fetch_impl = fetch_handler_js if fetch_handler_js is not None else "() => ({})"
    return f"""
const fs = require("fs");
const vm = require("vm");

const [appPath, dashboardPath] = process.argv.slice(1);

const activeTimers = new Map();
let nextTimerId = 1;
const clearedIds = [];
const fetchCalls = [];
const documentListeners = {{}};
let attachedOverrideButtons = [];

function unescapeHtml(value) {{
  return String(value)
    .replace(/&quot;/g, '"')
    .replace(/&#39;/g, "'")
    .replace(/&lt;/g, "<")
    .replace(/&gt;/g, ">")
    .replace(/&amp;/g, "&");
}}

function makeElement(id = "", attrs = {{}}) {{
  const attrMap = Object.assign({{}}, attrs);
  const classSet = new Set(
    String(attrMap.className || "")
      .split(/\\s+/)
      .filter(Boolean)
  );
  const subElements = {{}};

  const el = {{
    id,
    className: attrMap.className || "",
    textContent: attrMap.textContent || "",
    innerHTML: attrMap.innerHTML || "",
    src: attrMap.src || "",
    alt: attrMap.alt || "",
    value: attrMap.value || "",
    href: attrMap.href || "",
    checked: Boolean(attrMap.checked),
    disabled: Boolean(attrMap.disabled),
    dataset: Object.assign({{}}, attrMap.dataset || {{}}),
    style: Object.assign({{}}, attrMap.style || {{}}),
    children: [],
    listeners: {{}},
    classList: {{
      _set: classSet,
      add(name) {{
        this._set.add(name);
      }},
      remove(name) {{
        this._set.delete(name);
      }},
      contains(name) {{
        return this._set.has(name);
      }},
      toggle(name, force) {{
        if (force === undefined) {{
          if (this._set.has(name)) {{
            this._set.delete(name);
            return false;
          }}
          this._set.add(name);
          return true;
        }}
        if (force) {{
          this._set.add(name);
          return true;
        }}
        this._set.delete(name);
        return false;
      }},
    }},
    setAttribute(k, v) {{
      attrMap[k] = String(v);
      if (k === "src") this.src = String(v);
    }},
    getAttribute(k) {{
      return Object.prototype.hasOwnProperty.call(attrMap, k) ? attrMap[k] : null;
    }},
    hasAttribute(k) {{
      return Object.prototype.hasOwnProperty.call(attrMap, k);
    }},
    removeAttribute(k) {{
      delete attrMap[k];
      if (k === "src") this.src = "";
    }},
    addEventListener(type, fn) {{
      (this.listeners[type] = this.listeners[type] || []).push(fn);
    }},
    dispatch(type, extra = {{}}) {{
      (this.listeners[type] || []).forEach((fn) =>
        fn(Object.assign({{ type, target: el }}, extra))
      );
    }},
    appendChild(child) {{
      this.children.push(child);
      return child;
    }},
    querySelector(sel) {{
      if (!subElements[sel]) {{
        subElements[sel] = makeElement("");
      }}
      return subElements[sel];
    }},
    querySelectorAll(sel) {{
      if (sel !== ".override") return [];
      if (this._overrideButtons) {{
        attachedOverrideButtons = this._overrideButtons;
        return this._overrideButtons;
      }}
      const buttons = [];
      for (const card of this.children) {{
        const re = /<button\\b([^>]*)>([\\s\\S]*?)<\\/button>/g;
        let match;
        while ((match = re.exec(card.innerHTML)) !== null) {{
          const rawAttrs = match[1];
          if (!rawAttrs.includes("override")) continue;
          const laneMatch = rawAttrs.match(/data-lane="([^"]*)"/);
          const btn = makeElement("", {{
            dataset: {{
              lane: laneMatch ? unescapeHtml(laneMatch[1]) : "",
            }},
          }});
          buttons.push(btn);
        }}
      }}
      attachedOverrideButtons = buttons;
      return buttons;
    }},
  }};
  return el;
}}

async function flushMicrotasks(turns = 6) {{
  for (let i = 0; i < turns; i += 1) {{
    await new Promise((resolve) => setImmediate(resolve));
  }}
}}

{extra_setup_js}

const elements = ({elements_js});
const fetchHandler = ({fetch_impl});

const sandbox = {{
  console,
  Date,
  Math,
  JSON,
  Number,
  String,
  Boolean,
  Object,
  Array,
  Set,
  Map,
  Promise,
  Error,
  RegExp,
  encodeURIComponent,
  decodeURIComponent,
  isNaN,
  isFinite,
  parseInt,
  parseFloat,
  setTimeout(fn, ms) {{
    const id = nextTimerId++;
    activeTimers.set(id, {{ fn, ms }});
    return id;
  }},
  clearTimeout(id) {{
    clearedIds.push(id);
    activeTimers.delete(id);
  }},
  setInterval(fn, ms) {{
    const id = nextTimerId++;
    activeTimers.set(id, {{ fn, ms }});
    return id;
  }},
  clearInterval(id) {{
    clearedIds.push(id);
    activeTimers.delete(id);
  }},
  fetch(url, opts) {{
    fetchCalls.push({{
      url,
      method: (opts && opts.method) || "GET",
      body: opts && opts.body,
    }});
    const handled = fetchHandler(url, opts);
    if (handled && typeof handled.then === "function") {{
      return handled;
    }}
    if (handled && typeof handled.json === "function" && "ok" in handled) {{
      return Promise.resolve(handled);
    }}
    return Promise.resolve({{
      ok: true,
      status: 200,
      json: () => Promise.resolve(handled == null ? {{}} : handled),
    }});
  }},
  document: {{
    hidden: false,
    body: {{ dataset: {{ role: {json.dumps(role)} }} }},
    querySelector(sel) {{
      if (sel === 'meta[name="csrf-token"]') {{
        return {{ content: {json.dumps(csrf_token)} }};
      }}
      return null;
    }},
    getElementById(id) {{
      return Object.prototype.hasOwnProperty.call(elements, id) ? elements[id] : null;
    }},
    createElement(tag) {{
      return makeElement(tag);
    }},
    addEventListener(type, fn) {{
      (documentListeners[type] = documentListeners[type] || []).push(fn);
    }},
    dispatch(type, extra = {{}}) {{
      (documentListeners[type] || []).forEach((fn) =>
        fn(Object.assign({{ type }}, extra))
      );
    }},
  }},
  window: {{
    location: {{ pathname: "/", href: "/" }},
  }},
}};
sandbox.globalThis = sandbox;

(async () => {{
  vm.runInNewContext(fs.readFileSync(appPath, "utf8"), sandbox, {{ filename: appPath }});
  vm.runInNewContext(fs.readFileSync(dashboardPath, "utf8"), sandbox, {{ filename: dashboardPath }});

  const result = await (async () => {{
{script}
  }})();

  process.stdout.write(JSON.stringify(result));
}})().catch((err) => {{
  console.error(err);
  process.exit(1);
}});
"""


def run_dashboard_harness(
    script: str,
    *,
    role: str = "",
    elements_js: str = "{}",
    fetch_handler_js: str | None = None,
    extra_setup_js: str = "",
    csrf_token: str = "test-csrf",
    node: str | None = None,
    timeout: float = 15,
) -> Any:
    """Execute ``app.js`` and ``dashboard.js`` in Node.js and return the parsed JSON output."""
    node_bin = node or shutil.which("node")
    assert node_bin, "node is required to execute dashboard.js in unit tests"

    harness = build_dashboard_harness(
        script,
        role=role,
        elements_js=elements_js,
        fetch_handler_js=fetch_handler_js,
        extra_setup_js=extra_setup_js,
        csrf_token=csrf_token,
    )
    proc = subprocess.run(
        [node_bin, "-e", harness, str(APP_JS), str(DASHBOARD_JS)],
        check=True,
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    return json.loads(proc.stdout)
