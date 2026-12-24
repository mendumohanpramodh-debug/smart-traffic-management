from __future__ import annotations

import re
from pathlib import Path

import yaml

SPEC_PATH = Path(__file__).resolve().parent.parent / "docs" / "openapi.yaml"
HTTP_METHODS = {"get", "post", "put", "patch", "delete", "head", "options", "trace"}


def _iter_refs(node):
    if isinstance(node, dict):
        if "$ref" in node:
            yield node["$ref"]
        for value in node.values():
            yield from _iter_refs(value)
    elif isinstance(node, list):
        for item in node:
            yield from _iter_refs(item)


def _resolve_pointer(doc: dict, pointer: str):
    assert pointer.startswith("#/"), f"unsupported external ref: {pointer}"
    current = doc
    for segment in pointer[2:].split("/"):
        assert isinstance(current, dict) and segment in current, f"unresolved $ref: {pointer}"
        current = current[segment]
    return current


def test_openapi_spec_parses_and_conforms_to_303():
    assert SPEC_PATH.is_file(), "docs/openapi.yaml must exist"
    spec = yaml.safe_load(SPEC_PATH.read_text(encoding="utf-8"))
    assert isinstance(spec, dict)
    assert spec.get("openapi") == "3.0.3"

    info = spec.get("info")
    assert isinstance(info, dict)
    assert info.get("title")
    assert info.get("version")

    paths = spec.get("paths")
    assert isinstance(paths, dict) and paths

    expected_paths = {
        "/healthz",
        "/readyz",
        "/metrics",
        "/api/status",
        "/api/stats",
        "/api/violations",
        "/api/signals",
        "/api/override",
        "/api/override/clear",
        "/upload",
        "/api/jobs/{job_id}",
        "/output/{name}",
        "/api/audit",
        "/api/users",
        "/api/purge",
        "/api/openapi.yaml",
        "/api/docs",
    }
    missing = expected_paths - set(paths.keys())
    assert not missing, f"missing documented paths: {sorted(missing)}"

    for path, path_item in paths.items():
        assert path.startswith("/"), f"path must start with '/': {path}"
        assert isinstance(path_item, dict)
        ops = {k: v for k, v in path_item.items() if k in HTTP_METHODS}
        assert ops, f"path {path} defines no HTTP operations"
        for method, operation in ops.items():
            assert isinstance(operation, dict)
            assert operation.get("summary"), f"{method.upper()} {path} missing summary"
            responses = operation.get("responses")
            assert isinstance(responses, dict) and responses, f"{method.upper()} {path} missing responses"
            for code, resp in responses.items():
                assert re.fullmatch(r"[1-5]\d\d|default", str(code)), f"invalid status code {code} on {path}"
                resolved = _resolve_pointer(spec, resp["$ref"]) if isinstance(resp, dict) and "$ref" in resp else resp
                assert isinstance(resolved, dict) and resolved.get("description"), (
                    f"{method.upper()} {path} response {code} missing description"
                )

    components = spec.get("components", {})
    schemes = components.get("securitySchemes", {})
    assert "cookieAuth" in schemes
    assert schemes["cookieAuth"]["type"] == "apiKey"
    assert schemes["cookieAuth"]["in"] == "cookie"
    assert "apiKeyAuth" in schemes
    assert schemes["apiKeyAuth"]["type"] == "apiKey"
    assert schemes["apiKeyAuth"]["in"] == "header"
    assert schemes["apiKeyAuth"]["name"] == "X-API-Key"

    schemas = components.get("schemas", {})
    for required_schema in ("ErrorResponse", "HealthResponse", "ReadyResponse", "StatusResponse", "JobStatus"):
        assert required_schema in schemas, f"missing schema {required_schema}"

    # Verify every local $ref pointer resolves cleanly.
    for ref in _iter_refs(spec):
        _resolve_pointer(spec, ref)


def test_openapi_paths_match_registered_flask_routes(app):
    spec = yaml.safe_load(SPEC_PATH.read_text(encoding="utf-8"))
    flask_paths = {
        re.sub(r"<(?:[^:>]+:)?([^>]+)>", r"{\1}", rule.rule)
        for rule in app.url_map.iter_rules()
        if rule.endpoint != "static"
    }
    for documented_path in spec["paths"]:
        assert documented_path in flask_paths, f"documented path {documented_path} is not registered in Flask"


def test_openapi_yaml_endpoint_auth_and_content(app, admin_client, monkeypatch):
    monkeypatch.delenv("TRAFFIC_DOCS_PUBLIC", raising=False)
    anon = app.test_client()

    # Unauthenticated request is rejected by default
    unauth = anon.get("/api/openapi.yaml")
    assert unauth.status_code == 401
    assert unauth.json["error"] == "authentication required"

    # Session-authenticated request succeeds
    session_resp = admin_client.get("/api/openapi.yaml")
    assert session_resp.status_code == 200
    assert session_resp.content_type == "application/yaml; charset=utf-8"
    assert session_resp.headers["X-Content-Type-Options"] == "nosniff"
    assert session_resp.headers["Cache-Control"] == "no-store"
    parsed = yaml.safe_load(session_resp.get_data(as_text=True))
    assert parsed["openapi"] == "3.0.3"

    # API-key-authenticated request succeeds
    api_key_resp = anon.get("/api/openapi.yaml", headers={"X-API-Key": "test-api-key"})
    assert api_key_resp.status_code == 200
    assert api_key_resp.content_type == "application/yaml; charset=utf-8"

    # Public override allows unauthenticated access
    monkeypatch.setenv("TRAFFIC_DOCS_PUBLIC", "1")
    public_resp = anon.get("/api/openapi.yaml")
    assert public_resp.status_code == 200
    assert public_resp.content_type == "application/yaml; charset=utf-8"


def test_api_docs_endpoint_auth_csp_and_content(app, admin_client, monkeypatch):
    monkeypatch.delenv("TRAFFIC_DOCS_PUBLIC", raising=False)
    anon = app.test_client()

    # Unauthenticated request is rejected by default
    unauth = anon.get("/api/docs")
    assert unauth.status_code == 401
    assert unauth.json["error"] == "authentication required"

    # Session-authenticated request returns self-contained HTML
    resp = admin_client.get("/api/docs")
    assert resp.status_code == 200
    assert resp.content_type == "text/html; charset=utf-8"
    assert "script-src 'self'" in resp.headers["Content-Security-Policy"]
    assert resp.headers["Cache-Control"] == "no-store"

    body = resp.get_data(as_text=True)
    assert 'href="/api/openapi.yaml"' in body
    assert "/healthz" in body
    assert "/api/status" in body
    assert "/api/stats" in body
    assert "/api/violations" in body
    assert "/api/override" in body
    assert "/api/jobs/{job_id}" in body
    assert "cookieAuth" in body
    assert "apiKeyAuth" in body

    # Strict zero-CDN and zero-inline-script verification
    lower = body.lower()
    assert "<script" not in lower
    for forbidden in ("cdn.jsdelivr", "unpkg.com", "cdnjs.cloudflare", "fonts.googleapis", "swagger-ui"):
        assert forbidden not in lower, f"forbidden external reference {forbidden!r} found in /api/docs"
    assert not re.search(r'(?:src|href)=["\']https?://', body, flags=re.IGNORECASE)

    # API-key-authenticated request succeeds
    api_key_resp = anon.get("/api/docs", headers={"X-API-Key": "test-api-key"})
    assert api_key_resp.status_code == 200

    # Public override allows unauthenticated access
    monkeypatch.setenv("TRAFFIC_DOCS_PUBLIC", "1")
    public_resp = anon.get("/api/docs")
    assert public_resp.status_code == 200
