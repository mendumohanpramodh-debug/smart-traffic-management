"""OpenAPI specification and zero-CDN local interactive API documentation routes."""

from __future__ import annotations

import html
import os
from functools import wraps
from pathlib import Path
from typing import Any

import yaml
from flask import Blueprint, Response, jsonify

from core.security import api_auth

docs_bp = Blueprint("docs", __name__)

SPEC_PATH = Path(__file__).resolve().parent.parent / "docs" / "openapi.yaml"
HTTP_METHODS = ("get", "post", "put", "patch", "delete", "head", "options")


def _docs_auth(view):
    """Require standard API auth unless TRAFFIC_DOCS_PUBLIC=1."""
    authed = api_auth(view)

    @wraps(view)
    def wrapped(*args, **kwargs):
        if os.environ.get("TRAFFIC_DOCS_PUBLIC") == "1":
            return view(*args, **kwargs)
        return authed(*args, **kwargs)

    return wrapped


def _read_spec_text() -> str | None:
    if not SPEC_PATH.is_file():
        return None
    return SPEC_PATH.read_text(encoding="utf-8")


def _resolve_ref(spec: dict[str, Any], obj: Any) -> Any:
    if not isinstance(obj, dict) or "$ref" not in obj:
        return obj
    ref = str(obj["$ref"])
    if not ref.startswith("#/"):
        return obj
    target: Any = spec
    for part in ref[2:].split("/"):
        if isinstance(target, dict) and part in target:
            target = target[part]
        else:
            return obj
    return target


def _schema_label(schema: Any) -> str:
    if not isinstance(schema, dict):
        return "any"
    if "$ref" in schema:
        return str(schema["$ref"]).rsplit("/", 1)[-1]
    schema_type = schema.get("type", "object")
    if schema_type == "array":
        return f"array[{_schema_label(schema.get('items', {}))}]"
    if "enum" in schema:
        vals = ", ".join(str(v) for v in schema["enum"])
        return f"{schema_type} ({vals})"
    fmt = schema.get("format")
    return f"{schema_type} ({fmt})" if fmt else str(schema_type)


def _auth_badge(operation: dict[str, Any]) -> tuple[str, str]:
    security = operation.get("security")
    if security == []:
        return "Public", "auth-public"
    if not security:
        return "Authenticated", "auth-cookie"
    names: list[str] = []
    for entry in security:
        if isinstance(entry, dict):
            names.extend(entry.keys())
    has_cookie = "cookieAuth" in names
    has_key = "apiKeyAuth" in names
    if has_cookie and has_key:
        return "Cookie / API Key", "auth-both"
    if has_key:
        return "API Key", "auth-key"
    if has_cookie:
        return "Session Cookie", "auth-cookie"
    return ", ".join(names) or "Authenticated", "auth-cookie"


def _slug(text: str) -> str:
    return "".join(ch.lower() if ch.isalnum() else "-" for ch in text).strip("-")


def _render_parameters(spec: dict[str, Any], params: list[Any]) -> str:
    if not params:
        return ""
    rows: list[str] = []
    for raw in params:
        param = _resolve_ref(spec, raw)
        if not isinstance(param, dict):
            continue
        name = html.escape(str(param.get("name", "")))
        location = html.escape(str(param.get("in", "")))
        req = "required" if param.get("required") else "optional"
        stype = html.escape(_schema_label(param.get("schema", {})))
        desc = html.escape(str(param.get("description", "")))
        rows.append(
            f"<tr><td><code>{name}</code></td><td>{location}</td>"
            f"<td><span class='req-{req}'>{req}</span></td>"
            f"<td><code>{stype}</code></td><td>{desc}</td></tr>"
        )
    if not rows:
        return ""
    return (
        "<div class='detail-block'><h4>Parameters</h4>"
        "<div class='table-wrap'><table><thead><tr>"
        "<th>Name</th><th>In</th><th>Required</th><th>Type</th><th>Description</th>"
        "</tr></thead><tbody>" + "".join(rows) + "</tbody></table></div></div>"
    )


def _render_request_body(spec: dict[str, Any], body: Any) -> str:
    body = _resolve_ref(spec, body)
    if not isinstance(body, dict):
        return ""
    content = body.get("content", {})
    if not isinstance(content, dict) or not content:
        return ""
    items: list[str] = []
    for media_type, media_obj in content.items():
        schema = media_obj.get("schema", {}) if isinstance(media_obj, dict) else {}
        label = html.escape(_schema_label(schema))
        mt = html.escape(str(media_type))
        items.append(f"<li><code>{mt}</code> &rarr; <code>{label}</code></li>")
    req_tag = " (required)" if body.get("required") else " (optional)"
    return (
        f"<div class='detail-block'><h4>Request Body{html.escape(req_tag)}</h4>"
        f"<ul class='media-list'>{''.join(items)}</ul></div>"
    )


def _render_responses(spec: dict[str, Any], responses: dict[str, Any]) -> str:
    if not isinstance(responses, dict) or not responses:
        return ""
    rows: list[str] = []
    for code, raw_resp in responses.items():
        resp = _resolve_ref(spec, raw_resp)
        if not isinstance(resp, dict):
            continue
        code_str = str(code)
        code_cls = "code-2xx" if code_str.startswith("2") else "code-4xx" if code_str.startswith("4") else "code-5xx"
        desc = html.escape(str(resp.get("description", "")))
        content = resp.get("content", {})
        media_parts: list[str] = []
        if isinstance(content, dict):
            for mt, media_obj in content.items():
                schema = media_obj.get("schema", {}) if isinstance(media_obj, dict) else {}
                media_parts.append(f"<code>{html.escape(str(mt))}</code> (<code>{html.escape(_schema_label(schema))}</code>)")
        media_html = "<br>".join(media_parts) if media_parts else "<span class='muted'>—</span>"
        rows.append(
            f"<tr><td><span class='status-code {code_cls}'>{html.escape(code_str)}</span></td>"
            f"<td>{desc}</td><td>{media_html}</td></tr>"
        )
    return (
        "<div class='detail-block'><h4>Responses</h4>"
        "<div class='table-wrap'><table><thead><tr>"
        "<th>Status</th><th>Description</th><th>Content</th>"
        "</tr></thead><tbody>" + "".join(rows) + "</tbody></table></div></div>"
    )


def _render_schemas(spec: dict[str, Any]) -> str:
    schemas = spec.get("components", {}).get("schemas", {})
    if not isinstance(schemas, dict) or not schemas:
        return ""
    cards: list[str] = []
    for name, schema in schemas.items():
        if not isinstance(schema, dict):
            continue
        required = set(schema.get("required", []))
        props = schema.get("properties", {})
        rows: list[str] = []
        if isinstance(props, dict):
            for prop_name, prop_def in props.items():
                req = "required" if prop_name in required else "optional"
                ptype = html.escape(_schema_label(prop_def))
                pdesc = html.escape(str(prop_def.get("description", ""))) if isinstance(prop_def, dict) else ""
                rows.append(
                    f"<tr><td><code>{html.escape(str(prop_name))}</code></td>"
                    f"<td><code>{ptype}</code></td>"
                    f"<td><span class='req-{req}'>{req}</span></td>"
                    f"<td>{pdesc}</td></tr>"
                )
        body_html = (
            "<div class='table-wrap'><table><thead><tr>"
            "<th>Field</th><th>Type</th><th>Required</th><th>Description</th>"
            "</tr></thead><tbody>" + "".join(rows) + "</tbody></table></div>"
            if rows
            else f"<p class='muted'>Type: <code>{html.escape(_schema_label(schema))}</code></p>"
        )
        cards.append(
            f"<details class='schema-card'><summary>"
            f"<code class='schema-name'>{html.escape(str(name))}</code>"
            f"<span class='muted small'>{len(rows)} field{'s' if len(rows) != 1 else ''}</span>"
            f"</summary><div class='endpoint-body'>{body_html}</div></details>"
        )
    return (
        "<section id='schemas' class='group'>"
        "<h2>Schemas</h2>"
        "<div class='schema-list'>" + "".join(cards) + "</div></section>"
    )


def _render_docs_html(spec: dict[str, Any]) -> str:
    info = spec.get("info", {}) if isinstance(spec.get("info"), dict) else {}
    title = html.escape(str(info.get("title", "API Documentation")))
    version = html.escape(str(info.get("version", "")))
    openapi_ver = html.escape(str(spec.get("openapi", "3.0.3")))

    # Group operations by tag while preserving declared tag order.
    tag_descriptions: dict[str, str] = {}
    grouped: dict[str, list[tuple[str, str, dict[str, Any]]]] = {}
    for tag in spec.get("tags", []):
        if isinstance(tag, dict) and tag.get("name"):
            tname = str(tag["name"])
            tag_descriptions[tname] = str(tag.get("description", ""))
            grouped[tname] = []

    paths = spec.get("paths", {})
    total_ops = 0
    if isinstance(paths, dict):
        for path, path_item in paths.items():
            if not isinstance(path_item, dict):
                continue
            for method in HTTP_METHODS:
                op = path_item.get(method)
                if not isinstance(op, dict):
                    continue
                total_ops += 1
                op_tags = op.get("tags") or ["General"]
                tag_name = str(op_tags[0])
                grouped.setdefault(tag_name, []).append((method.upper(), str(path), op))

    # Auth schemes overview
    schemes = spec.get("components", {}).get("securitySchemes", {})
    auth_cards: list[str] = []
    if isinstance(schemes, dict):
        for sname, sdef in schemes.items():
            if not isinstance(sdef, dict):
                continue
            loc = html.escape(str(sdef.get("in", "")))
            param_name = html.escape(str(sdef.get("name", "")))
            sdesc = html.escape(str(sdef.get("description", "")))
            auth_cards.append(
                f"<div class='auth-card'>"
                f"<div class='auth-head'><code>{html.escape(str(sname))}</code>"
                f"<span class='pill'>{loc}: {param_name}</span></div>"
                f"<p class='muted small'>{sdesc}</p></div>"
            )

    nav_links = [
        f"<a href='#tag-{html.escape(_slug(tname))}'>{html.escape(tname)} "
        f"<span class='count'>{len(ops)}</span></a>"
        for tname, ops in grouped.items()
        if ops
    ]
    nav_links.append("<a href='#schemas'>Schemas</a>")

    sections_html: list[str] = []
    for tname, ops in grouped.items():
        if not ops:
            continue
        tdesc = html.escape(tag_descriptions.get(tname, ""))
        cards: list[str] = []
        for method, path, op in ops:
            summary = html.escape(str(op.get("summary", "")))
            desc = html.escape(str(op.get("description", "")))
            auth_text, auth_cls = _auth_badge(op)
            method_cls = f"method-{method.lower()}"
            params_html = _render_parameters(spec, op.get("parameters", []))
            req_html = _render_request_body(spec, op.get("requestBody"))
            resp_html = _render_responses(spec, op.get("responses", {}))
            desc_html = f"<p class='op-desc'>{desc}</p>" if desc else ""
            cards.append(
                f"<details class='endpoint'>"
                f"<summary>"
                f"<span class='method {method_cls}'>{html.escape(method)}</span>"
                f"<code class='path'>{html.escape(path)}</code>"
                f"<span class='summary'>{summary}</span>"
                f"<span class='auth-pill {auth_cls}'>{html.escape(auth_text)}</span>"
                f"</summary>"
                f"<div class='endpoint-body'>{desc_html}{params_html}{req_html}{resp_html}</div>"
                f"</details>"
            )
        desc_block = f"<p class='muted group-desc'>{tdesc}</p>" if tdesc else ""
        sections_html.append(
            f"<section id='tag-{html.escape(_slug(tname))}' class='group'>"
            f"<h2>{html.escape(tname)}</h2>{desc_block}"
            f"<div class='endpoint-list'>{''.join(cards)}</div></section>"
        )

    schemas_html = _render_schemas(spec)

    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{title} — API Reference</title>
  <style>
    :root {{
      --bg: #0b1220;
      --bg-soft: #111b2e;
      --panel: #131f35;
      --panel-2: #17243d;
      --line: #2b3f60;
      --text: #e6edf7;
      --muted: #8ba0bf;
      --accent: #2dd4bf;
      --accent-2: #38bdf8;
      --green: #22c55e;
      --yellow: #f59e0b;
      --red: #ef4444;
      --radius: 12px;
    }}
    * {{ box-sizing: border-box; }}
    html, body {{ margin: 0; padding: 0; }}
    body {{
      background: radial-gradient(1200px 600px at 20% -10%, #16304d 0%, transparent 60%), var(--bg);
      color: var(--text);
      font-family: "Inter", "Segoe UI", system-ui, -apple-system, sans-serif;
      font-size: 15px;
      line-height: 1.5;
      min-height: 100vh;
    }}
    a {{ color: var(--accent-2); text-decoration: none; }}
    a:hover {{ text-decoration: underline; }}
    a:focus-visible, summary:focus-visible {{
      outline: 2px solid var(--accent);
      outline-offset: 2px;
    }}
    code {{
      font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
      font-size: .88em;
      background: rgba(15, 23, 42, .65);
      padding: 2px 6px;
      border-radius: 6px;
    }}
    .topbar {{
      display: flex; flex-wrap: wrap; align-items: center; gap: 16px;
      padding: 16px 26px;
      border-bottom: 1px solid var(--line);
      background: rgba(11, 18, 32, .88);
      position: sticky; top: 0; z-index: 10;
    }}
    .brand {{ display: flex; align-items: center; gap: 10px; font-weight: 700; font-size: 1.05rem; color: var(--text); }}
    .brand-mark {{ color: var(--accent); font-size: 1.25rem; }}
    .tag {{
      font-size: .74rem; color: var(--muted);
      border: 1px solid var(--line); border-radius: 999px; padding: 2px 9px;
    }}
    .top-actions {{ margin-left: auto; display: flex; gap: 10px; flex-wrap: wrap; }}
    .btn {{
      display: inline-flex; align-items: center; gap: 6px;
      padding: 7px 14px; border-radius: 9px; font-weight: 600; font-size: .88rem;
      border: 1px solid var(--line); background: var(--panel); color: var(--text);
    }}
    .btn:hover {{ background: var(--panel-2); text-decoration: none; }}
    .btn-primary {{ border-color: var(--accent); color: var(--accent); }}
    .layout {{ max-width: 1180px; margin: 0 auto; padding: 26px 22px 56px; }}
    .hero {{
      background: linear-gradient(180deg, var(--panel) 0%, var(--panel-2) 100%);
      border: 1px solid var(--line); border-radius: var(--radius);
      padding: 22px 24px; margin-bottom: 20px;
    }}
    .hero h1 {{ margin: 0 0 8px; font-size: 1.55rem; }}
    .hero-meta {{ display: flex; flex-wrap: wrap; gap: 10px; margin-top: 12px; }}
    .auth-grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(260px, 1fr)); gap: 12px; margin-top: 16px; }}
    .auth-card {{
      background: rgba(11, 18, 32, .55); border: 1px solid var(--line);
      border-radius: 10px; padding: 12px 14px;
    }}
    .auth-head {{ display: flex; align-items: center; justify-content: space-between; gap: 8px; margin-bottom: 6px; }}
    .pill {{ font-size: .76rem; color: var(--muted); border: 1px solid var(--line); border-radius: 999px; padding: 1px 8px; }}
    .tag-nav {{
      display: flex; flex-wrap: wrap; gap: 8px; margin-bottom: 24px;
    }}
    .tag-nav a {{
      background: var(--bg-soft); border: 1px solid var(--line); border-radius: 999px;
      padding: 5px 12px; font-size: .86rem; color: var(--text);
    }}
    .tag-nav a:hover {{ border-color: var(--accent); text-decoration: none; }}
    .count {{ color: var(--muted); font-size: .8em; margin-left: 4px; }}
    .group {{ margin-bottom: 28px; }}
    .group h2 {{ font-size: 1.15rem; margin: 0 0 4px; }}
    .group-desc {{ margin: 0 0 12px; font-size: .9rem; }}
    .endpoint-list, .schema-list {{ display: flex; flex-direction: column; gap: 10px; }}
    details.endpoint, details.schema-card {{
      background: var(--panel); border: 1px solid var(--line);
      border-radius: var(--radius); overflow: hidden;
    }}
    details.endpoint[open], details.schema-card[open] {{ border-color: var(--accent-2); }}
    details > summary {{
      list-style: none; cursor: pointer;
      display: flex; flex-wrap: wrap; align-items: center; gap: 12px;
      padding: 12px 16px;
    }}
    details > summary::-webkit-details-marker {{ display: none; }}
    .method {{
      min-width: 58px; text-align: center; font-weight: 700; font-size: .75rem;
      letter-spacing: .06em; padding: 3px 8px; border-radius: 7px; text-transform: uppercase;
    }}
    .method-get {{ background: rgba(56, 189, 248, .18); color: #7dd3fc; border: 1px solid rgba(56, 189, 248, .4); }}
    .method-post {{ background: rgba(34, 197, 94, .18); color: #86efac; border: 1px solid rgba(34, 197, 94, .4); }}
    .method-put, .method-patch {{ background: rgba(245, 158, 11, .18); color: #fcd34d; border: 1px solid rgba(245, 158, 11, .4); }}
    .method-delete {{ background: rgba(239, 68, 68, .18); color: #fca5a5; border: 1px solid rgba(239, 68, 68, .4); }}
    .path {{ font-weight: 600; color: var(--text); }}
    .summary {{ color: var(--muted); flex: 1 1 200px; }}
    .auth-pill {{
      font-size: .74rem; padding: 2px 9px; border-radius: 999px;
      border: 1px solid var(--line); white-space: nowrap;
    }}
    .auth-public {{ color: #86efac; border-color: rgba(34, 197, 94, .45); }}
    .auth-both {{ color: #7dd3fc; border-color: rgba(56, 189, 248, .45); }}
    .auth-cookie {{ color: #fcd34d; border-color: rgba(245, 158, 11, .45); }}
    .auth-key {{ color: #c4b5fd; border-color: rgba(196, 181, 253, .45); }}
    .endpoint-body {{
      border-top: 1px solid var(--line);
      padding: 14px 18px 16px;
      background: rgba(11, 18, 32, .45);
    }}
    .op-desc {{ margin: 0 0 12px; color: var(--text); font-size: .92rem; }}
    .detail-block {{ margin-top: 12px; }}
    .detail-block h4 {{ margin: 0 0 8px; font-size: .82rem; text-transform: uppercase; letter-spacing: .07em; color: var(--muted); }}
    .media-list {{ margin: 0; padding-left: 18px; }}
    .table-wrap {{ overflow-x: auto; }}
    table {{ width: 100%; border-collapse: collapse; font-size: .88rem; }}
    th, td {{ text-align: left; padding: 7px 10px; border-bottom: 1px solid rgba(43, 63, 96, .7); vertical-align: top; }}
    th {{ color: var(--muted); font-weight: 600; font-size: .78rem; text-transform: uppercase; letter-spacing: .05em; }}
    .status-code {{ font-weight: 700; font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; }}
    .code-2xx {{ color: var(--green); }}
    .code-4xx {{ color: var(--yellow); }}
    .code-5xx {{ color: var(--red); }}
    .req-required {{ color: #fca5a5; font-weight: 600; font-size: .8rem; }}
    .req-optional {{ color: var(--muted); font-size: .8rem; }}
    .schema-name {{ font-weight: 600; }}
    .muted {{ color: var(--muted); }}
    .small {{ font-size: .84rem; }}
    .footer {{
      border-top: 1px solid var(--line); padding: 16px 26px;
      color: var(--muted); font-size: .84rem; display: flex; justify-content: space-between; flex-wrap: wrap; gap: 10px;
    }}
  </style>
</head>
<body>
  <header class="topbar">
    <div class="brand">
      <span class="brand-mark" aria-hidden="true">◈</span>
      <span>{title}</span>
      <span class="tag">v{version}</span>
      <span class="tag">OpenAPI {openapi_ver}</span>
    </div>
    <div class="top-actions">
      <a class="btn" href="/">Dashboard</a>
      <a class="btn btn-primary" href="/api/openapi.yaml">OpenAPI YAML</a>
    </div>
  </header>
  <main class="layout">
    <section class="hero">
      <h1>{title}</h1>
      <p class="muted">Self-contained local API reference rendered directly from <code>docs/openapi.yaml</code> with zero external CDN dependencies. Click any endpoint or schema below to inspect parameters, payloads, and responses.</p>
      <div class="hero-meta">
        <span class="tag">{total_ops} operations</span>
        <span class="tag">Spec: <a href="/api/openapi.yaml">/api/openapi.yaml</a></span>
        <span class="tag">CSRF required on session mutations (X-CSRF-Token)</span>
      </div>
      <div class="auth-grid">{''.join(auth_cards)}</div>
    </section>
    <nav class="tag-nav" aria-label="API sections">{''.join(nav_links)}</nav>
    {''.join(sections_html)}
    {schemas_html}
  </main>
  <footer class="footer">
    <span>{title} · v{version}</span>
    <span><a href="/api/openapi.yaml">/api/openapi.yaml</a></span>
  </footer>
</body>
</html>
"""


@docs_bp.route("/api/openapi.yaml", methods=["GET"])
@_docs_auth
def api_openapi_spec():
    raw = _read_spec_text()
    if raw is None:
        return jsonify({"error": "OpenAPI specification not found"}), 404
    return Response(raw, status=200, content_type="application/yaml; charset=utf-8")


@docs_bp.route("/api/docs", methods=["GET"])
@_docs_auth
def api_docs():
    raw = _read_spec_text()
    if raw is None:
        return jsonify({"error": "OpenAPI specification not found"}), 404
    spec = yaml.safe_load(raw) or {}
    return Response(_render_docs_html(spec), status=200, content_type="text/html; charset=utf-8")
