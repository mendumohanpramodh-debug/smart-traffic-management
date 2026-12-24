"""Pure-Python validation suite for docs/postman_collection.json.

Validates JSON syntax, Postman Collection v2.1.0 schema structure, required
folders/endpoints/variables, HTTP methods, {{base_url}} usage, absence of
hardcoded credentials/secrets, and unique request names across the collection.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
COLLECTION_PATH = REPO_ROOT / "docs" / "postman_collection.json"
EXPECTED_SCHEMA = "https://schema.getpostman.com/json/collection/v2.1.0/collection.json"
VALID_HTTP_METHODS = {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"}

EXPECTED_FOLDERS = {
    "Health & Observability",
    "Authentication & Sessions",
    "Traffic Telemetry & Analytics",
    "Signal Control",
    "Uploads & Exports",
}

EXPECTED_ENDPOINTS = {
    ("GET", "{{base_url}}/health"),
    ("GET", "{{base_url}}/ready"),
    ("GET", "{{base_url}}/metrics"),
    ("POST", "{{base_url}}/api/login"),
    ("POST", "{{base_url}}/api/logout"),
    ("GET", "{{base_url}}/api/me"),
    ("GET", "{{base_url}}/api/stats"),
    ("GET", "{{base_url}}/api/stats?compact=1"),
    ("GET", "{{base_url}}/api/violations"),
    ("GET", "{{base_url}}/api/signals"),
    ("GET", "{{base_url}}/api/analytics/summary"),
    ("POST", "{{base_url}}/api/signal/override"),
    ("POST", "{{base_url}}/api/upload"),
    ("GET", "{{base_url}}/api/export/stats?format=csv"),
    ("GET", "{{base_url}}/api/export/violations?format=json"),
}

SECRET_PATTERNS = [
    re.compile(r"sk-[A-Za-z0-9]{16,}"),
    re.compile(r"ghp_[A-Za-z0-9]{20,}"),
    re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(r"AIza[0-9A-Za-z\-_]{35}"),
    re.compile(r"-----BEGIN [A-Z ]+ PRIVATE KEY-----"),
    re.compile(r"Bearer\s+(?!\{\{)[A-Za-z0-9\-._~+/]+=*", re.IGNORECASE),
]


@pytest.fixture(scope="module")
def collection() -> dict[str, Any]:
    assert COLLECTION_PATH.is_file(), f"Missing Postman collection at {COLLECTION_PATH}"
    raw_text = COLLECTION_PATH.read_text(encoding="utf-8")
    data = json.loads(raw_text)
    assert isinstance(data, dict), "Postman collection root must be a JSON object"
    return data


def _iter_requests(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    requests: list[dict[str, Any]] = []
    for entry in items:
        if "item" in entry and isinstance(entry["item"], list):
            requests.extend(_iter_requests(entry["item"]))
        elif "request" in entry:
            requests.append(entry)
    return requests


def _extract_raw_url(request_obj: dict[str, Any]) -> str:
    url = request_obj.get("url")
    if isinstance(url, str):
        return url
    if isinstance(url, dict):
        return str(url.get("raw", ""))
    return ""


def test_postman_v21_schema_fields(collection: dict[str, Any]) -> None:
    info = collection.get("info")
    assert isinstance(info, dict), "Top-level 'info' must be a JSON object"
    assert isinstance(info.get("name"), str) and info["name"].strip(), "info.name must be a non-empty string"
    assert info.get("schema") == EXPECTED_SCHEMA, f"info.schema must equal {EXPECTED_SCHEMA}"
    assert isinstance(collection.get("item"), list) and collection["item"], "Top-level 'item' must be a non-empty list"
    assert isinstance(collection.get("variable"), list) and collection["variable"], (
        "Top-level 'variable' must be a non-empty list"
    )


def test_collection_variables_and_safe_defaults(collection: dict[str, Any]) -> None:
    variables = {var["key"]: var for var in collection["variable"] if isinstance(var, dict) and "key" in var}
    for required_key in ("base_url", "api_key", "csrf_token", "lane"):
        assert required_key in variables, f"Missing required collection variable '{required_key}'"

    assert variables["base_url"]["value"] == "http://127.0.0.1:5000"
    assert variables["lane"]["value"] == "lane_1"
    assert variables["api_key"]["value"] == "", "api_key variable must be an empty placeholder"
    assert variables["csrf_token"]["value"] == "", "csrf_token variable must be an empty placeholder"


def test_folders_are_non_empty_and_complete(collection: dict[str, Any]) -> None:
    folder_names: set[str] = set()
    for folder in collection["item"]:
        assert isinstance(folder, dict)
        name = folder.get("name", "")
        assert isinstance(name, str) and name.strip(), "Every folder must have a non-empty name"
        folder_names.add(name)
        children = folder.get("item")
        assert isinstance(children, list) and len(children) > 0, f"Folder '{name}' must contain at least one request"

    assert EXPECTED_FOLDERS.issubset(folder_names), (
        f"Missing expected folders: {sorted(EXPECTED_FOLDERS - folder_names)}"
    )


def test_all_expected_endpoints_present(collection: dict[str, Any]) -> None:
    requests = _iter_requests(collection["item"])
    assert requests, "Collection must contain at least one request"

    discovered: set[tuple[str, str]] = set()
    for entry in requests:
        req = entry["request"]
        method = str(req.get("method", "")).upper()
        raw_url = _extract_raw_url(req)
        discovered.add((method, raw_url))

    missing = EXPECTED_ENDPOINTS - discovered
    assert not missing, f"Missing expected endpoints from Postman collection: {sorted(missing)}"


def test_valid_http_methods_base_url_and_descriptions(collection: dict[str, Any]) -> None:
    requests = _iter_requests(collection["item"])
    for entry in requests:
        name = entry.get("name", "<unnamed>")
        req = entry["request"]
        method = req.get("method")
        assert method in VALID_HTTP_METHODS, f"Request '{name}' has invalid HTTP method: {method!r}"

        raw_url = _extract_raw_url(req)
        assert raw_url.startswith("{{base_url}}/"), (
            f"Request '{name}' URL must use '{{{{base_url}}}}' prefix, got: {raw_url!r}"
        )

        description = req.get("description")
        assert isinstance(description, str) and description.strip(), (
            f"Request '{name}' must include a non-empty description"
        )

        body = req.get("body")
        if isinstance(body, dict) and body.get("mode") == "raw":
            raw_body = body.get("raw", "")
            assert isinstance(raw_body, str) and raw_body.strip(), f"Request '{name}' has empty raw body"
            parsed_body = json.loads(raw_body)
            assert isinstance(parsed_body, (dict, list)), f"Request '{name}' raw JSON body must be object or array"


def test_signal_override_headers_and_payload(collection: dict[str, Any]) -> None:
    requests = _iter_requests(collection["item"])
    override_entries = [
        entry
        for entry in requests
        if entry["request"].get("method") == "POST"
        and _extract_raw_url(entry["request"]) == "{{base_url}}/api/signal/override"
    ]
    assert len(override_entries) == 1, "Expected exactly one POST {{base_url}}/api/signal/override request"

    req = override_entries[0]["request"]
    headers = {h["key"].lower(): h["value"] for h in req.get("header", []) if isinstance(h, dict) and "key" in h}
    assert headers.get("x-api-key") == "{{api_key}}", "Signal override must send X-API-Key: {{api_key}}"
    assert headers.get("x-csrf-token") == "{{csrf_token}}", "Signal override must send X-CSRF-Token: {{csrf_token}}"
    assert headers.get("content-type") == "application/json"

    body = req.get("body", {})
    assert body.get("mode") == "raw"
    payload = json.loads(body["raw"])
    assert payload.get("lane") == "{{lane}}"
    assert isinstance(payload.get("duration"), int) and payload["duration"] > 0


def test_unique_request_names_across_collection(collection: dict[str, Any]) -> None:
    requests = _iter_requests(collection["item"])
    names = [entry.get("name", "") for entry in requests]
    assert all(isinstance(n, str) and n.strip() for n in names), "Every request must have a non-empty name"
    duplicates = sorted({n for n in names if names.count(n) > 1})
    assert not duplicates, f"Duplicate request names found: {duplicates}"


def test_no_hardcoded_credentials_or_secrets(collection: dict[str, Any]) -> None:
    raw_text = COLLECTION_PATH.read_text(encoding="utf-8")
    for pattern in SECRET_PATTERNS:
        match = pattern.search(raw_text)
        assert match is None, f"Potential hardcoded secret matched pattern {pattern.pattern!r}"

    for entry in _iter_requests(collection["item"]):
        req = entry["request"]
        for header in req.get("header", []):
            key = str(header.get("key", "")).lower()
            value = str(header.get("value", ""))
            if key in {"x-api-key", "x-csrf-token", "authorization"}:
                assert value == "" or (value.startswith("{{") and value.endswith("}}")), (
                    f"Auth header '{key}' in '{entry.get('name')}' must use a Postman variable or be empty, got {value!r}"
                )

        body = req.get("body")
        if isinstance(body, dict) and body.get("mode") == "raw":
            parsed = json.loads(body["raw"])
            if isinstance(parsed, dict) and "password" in parsed:
                pwd = str(parsed["password"])
                assert pwd == "" or (pwd.startswith("{{") and pwd.endswith("}}")), (
                    f"Request '{entry.get('name')}' must not hardcode a password literal"
                )
