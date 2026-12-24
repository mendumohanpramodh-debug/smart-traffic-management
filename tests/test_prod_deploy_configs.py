from __future__ import annotations

import ast
import re
from pathlib import Path
from typing import Any

try:
    import yaml  # type: ignore[import-not-found]
except ModuleNotFoundError:  # pragma: no cover - exercised in CI where PyYAML is not installed
    yaml = None

ROOT = Path(__file__).resolve().parent.parent
COMPOSE_PROD_PATH = ROOT / "docker-compose.prod.yml"
NGINX_CONF_PATH = ROOT / "deploy" / "nginx" / "smart-traffic.conf"

_MAPPING_RE = re.compile(r"^([^:\s][^:]*):(?:\s+(.*))?$")


def _parse_scalar(raw: str) -> Any:
    value = raw.strip()
    if not value or value in ("null", "~"):
        return None
    if value == "true":
        return True
    if value == "false":
        return False
    if (value.startswith('"') and value.endswith('"')) or (
        value.startswith("'") and value.endswith("'")
    ):
        return value[1:-1]
    if value.startswith("[") and value.endswith("]"):
        return ast.literal_eval(value)
    if re.fullmatch(r"-?\d+", value):
        return int(value)
    return value


def _collect_flow_sequence(lines: list[tuple[int, str]], start_idx: int, initial: str = "") -> tuple[Any, int]:
    parts: list[str] = []
    idx = start_idx
    if initial:
        parts.append(initial)
    while idx < len(lines):
        chunk = lines[idx][1]
        parts.append(chunk)
        idx += 1
        if chunk.endswith("]"):
            break
    return ast.literal_eval(" ".join(parts)), idx


def _parse_yaml_block(lines: list[tuple[int, str]], idx: int, base_indent: int) -> tuple[Any, int]:
    if lines[idx][1].startswith("- ") or lines[idx][1] == "-":
        items: list[Any] = []
        while idx < len(lines) and lines[idx][0] == base_indent:
            content = lines[idx][1]
            if not (content.startswith("- ") or content == "-"):
                break
            rest = content[2:].strip() if content.startswith("- ") else ""
            idx += 1
            if not rest:
                if idx < len(lines) and lines[idx][0] > base_indent:
                    item, idx = _parse_yaml_block(lines, idx, lines[idx][0])
                    items.append(item)
                else:
                    items.append(None)
                continue
            mapping_match = _MAPPING_RE.match(rest)
            if mapping_match and not (rest.startswith('"') or rest.startswith("'")):
                item_dict: dict[str, Any] = {}
                key, val = mapping_match.group(1), mapping_match.group(2)
                item_dict[key] = _parse_scalar(val) if val is not None else None
                if idx < len(lines) and lines[idx][0] > base_indent:
                    extra, idx = _parse_yaml_block(lines, idx, lines[idx][0])
                    if isinstance(extra, dict):
                        item_dict.update(extra)
                items.append(item_dict)
            else:
                items.append(_parse_scalar(rest))
        return items, idx

    mapping: dict[str, Any] = {}
    while idx < len(lines) and lines[idx][0] == base_indent:
        content = lines[idx][1]
        match = _MAPPING_RE.match(content)
        if not match:
            raise ValueError(f"Unsupported YAML line: {content!r}")
        key, val = match.group(1), match.group(2)
        idx += 1
        if val is not None:
            if val.startswith("[") and not val.endswith("]"):
                parsed, idx = _collect_flow_sequence(lines, idx, initial=val)
                mapping[key] = parsed
            else:
                mapping[key] = _parse_scalar(val)
        else:
            if idx < len(lines) and lines[idx][0] > base_indent:
                if lines[idx][1].startswith("["):
                    parsed, idx = _collect_flow_sequence(lines, idx)
                    mapping[key] = parsed
                else:
                    parsed, idx = _parse_yaml_block(lines, idx, lines[idx][0])
                    mapping[key] = parsed
            else:
                mapping[key] = None
    return mapping, idx


def _parse_simple_yaml(text: str) -> dict:
    lines: list[tuple[int, str]] = []
    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(raw_line) - len(raw_line.lstrip(" "))
        lines.append((indent, stripped))
    if not lines:
        return {}
    parsed, _ = _parse_yaml_block(lines, 0, lines[0][0])
    assert isinstance(parsed, dict)
    return parsed


def _load_compose() -> dict:
    assert COMPOSE_PROD_PATH.is_file(), f"Missing {COMPOSE_PROD_PATH}"
    text = COMPOSE_PROD_PATH.read_text(encoding="utf-8")
    data = yaml.safe_load(text) if yaml is not None else _parse_simple_yaml(text)
    assert isinstance(data, dict)
    return data


def _load_nginx_conf() -> str:
    assert NGINX_CONF_PATH.is_file(), f"Missing {NGINX_CONF_PATH}"
    return NGINX_CONF_PATH.read_text(encoding="utf-8")


def _extract_location_block(conf: str, path: str) -> str:
    pattern = re.compile(
        rf"location\s+{re.escape(path)}\s*\{{(?P<body>[^}}]*)\}}",
        re.DOTALL,
    )
    match = pattern.search(conf)
    assert match is not None, f"Missing Nginx location block for {path}"
    return match.group("body")


def _env_as_dict(env) -> dict[str, str]:
    if isinstance(env, dict):
        return {str(k): str(v) for k, v in env.items()}
    if isinstance(env, list):
        result: dict[str, str] = {}
        for item in env:
            key, _, value = str(item).partition("=")
            result[key] = value
        return result
    return {}


# ---------------------------------------------------------------------------
# docker-compose.prod.yml tests
# ---------------------------------------------------------------------------


def test_compose_prod_has_required_services():
    compose = _load_compose()
    services = compose.get("services")
    assert isinstance(services, dict)
    assert "smart-traffic" in services
    assert "nginx" in services


def test_compose_prod_smart_traffic_service_configuration():
    compose = _load_compose()
    svc = compose["services"]["smart-traffic"]

    assert svc.get("restart") == "unless-stopped"
    assert "ports" not in svc, "smart-traffic should not expose host ports directly in production"
    assert "5000" in [str(p) for p in svc.get("expose", [])]

    env = _env_as_dict(svc.get("environment"))
    assert env.get("TRAFFIC_TRUST_PROXY") == "1"
    assert env.get("TRAFFIC_COOKIE_SECURE") == "1"

    limits = svc.get("deploy", {}).get("resources", {}).get("limits", {})
    assert limits.get("cpus"), "smart-traffic must define CPU limits"
    assert limits.get("memory"), "smart-traffic must define memory limits"

    healthcheck = svc.get("healthcheck", {})
    assert healthcheck.get("test"), "smart-traffic must define a healthcheck"
    assert "readyz" in " ".join(healthcheck["test"])

    logging = svc.get("logging", {})
    assert logging.get("driver") == "json-file"
    log_opts = logging.get("options", {})
    assert log_opts.get("max-size")
    assert log_opts.get("max-file")

    assert svc.get("read_only") is True
    assert "no-new-privileges:true" in svc.get("security_opt", [])
    assert "ALL" in svc.get("cap_drop", [])


def test_compose_prod_nginx_service_configuration():
    compose = _load_compose()
    nginx = compose["services"]["nginx"]

    assert nginx.get("image") == "nginx:1.27-alpine"
    assert nginx.get("restart") == "unless-stopped"

    ports = [str(p) for p in nginx.get("ports", [])]
    assert any(p.endswith(":80") or p == "80:80" for p in ports)
    assert any(p.endswith(":443") or p == "443:443" for p in ports)

    depends_on = nginx.get("depends_on", {})
    assert "smart-traffic" in depends_on
    if isinstance(depends_on, dict):
        assert depends_on["smart-traffic"].get("condition") == "service_healthy"

    volumes = [str(v) for v in nginx.get("volumes", [])]
    assert any(
        "deploy/nginx/smart-traffic.conf:/etc/nginx/conf.d/default.conf:ro" in v
        for v in volumes
    ), "nginx must mount deploy/nginx/smart-traffic.conf read-only"
    assert any(
        ":/etc/nginx/certs:ro" in v for v in volumes
    ), "nginx must mount TLS certificates volume read-only"

    limits = nginx.get("deploy", {}).get("resources", {}).get("limits", {})
    assert limits.get("cpus")
    assert limits.get("memory")

    logging = nginx.get("logging", {})
    assert logging.get("driver") == "json-file"
    assert logging.get("options", {}).get("max-size")
    assert logging.get("options", {}).get("max-file")


# ---------------------------------------------------------------------------
# deploy/nginx/smart-traffic.conf tests
# ---------------------------------------------------------------------------


def test_nginx_conf_has_balanced_braces_and_upstream():
    conf = _load_nginx_conf()
    assert conf.count("{") == conf.count("}")
    assert conf.count("{") > 0
    assert re.search(r"upstream\s+smart_traffic\s*\{[^}]*server\s+smart-traffic:5000;", conf, re.DOTALL)


def test_nginx_conf_redirects_http_to_https():
    conf = _load_nginx_conf()
    assert re.search(r"listen\s+80;", conf)
    assert re.search(r"return\s+301\s+https://\$host\$request_uri;", conf)


def test_nginx_conf_tls_hardening_and_hsts():
    conf = _load_nginx_conf()
    assert re.search(r"listen\s+443\s+ssl;", conf)
    assert re.search(r"ssl_certificate\s+/etc/nginx/certs/fullchain\.pem;", conf)
    assert re.search(r"ssl_certificate_key\s+/etc/nginx/certs/privkey\.pem;", conf)
    assert re.search(r"ssl_protocols\s+TLSv1\.2\s+TLSv1\.3;", conf)
    assert re.search(r"ssl_ciphers\s+[^;]+;", conf)
    assert re.search(r"ssl_session_tickets\s+off;", conf)
    assert re.search(
        r'add_header\s+Strict-Transport-Security\s+"max-age=\d+[^"]*"\s+always;',
        conf,
    )


def test_nginx_conf_forwarded_headers_and_upload_limit():
    conf = _load_nginx_conf()

    size_match = re.search(r"client_max_body_size\s+(\d+)([mMgG]);", conf)
    assert size_match is not None, "Missing client_max_body_size directive"
    size_val = int(size_match.group(1))
    unit = size_match.group(2).lower()
    size_mb = size_val * 1024 if unit == "g" else size_val
    assert size_mb >= 200, "client_max_body_size must support >= 200 MB video uploads"

    root_block = _extract_location_block(conf, "/")
    assert re.search(r"proxy_set_header\s+Host\s+\$host;", root_block)
    assert re.search(r"proxy_set_header\s+X-Real-IP\s+\$remote_addr;", root_block)
    assert re.search(r"proxy_set_header\s+X-Forwarded-For\s+\$remote_addr;", root_block)
    assert re.search(r"proxy_set_header\s+X-Forwarded-Proto\s+\$scheme;", root_block)


def test_nginx_conf_mjpeg_streaming_locations():
    conf = _load_nginx_conf()

    for path in ("/video_feed", "/stream"):
        block = _extract_location_block(conf, path)
        assert re.search(r"proxy_pass\s+http://smart_traffic;", block)
        assert re.search(r"proxy_buffering\s+off;", block)
        assert re.search(r"proxy_set_header\s+X-Forwarded-For\s+\$remote_addr;", block)
        assert re.search(r"proxy_set_header\s+X-Forwarded-Proto\s+\$scheme;", block)
        assert re.search(r"proxy_set_header\s+X-Real-IP\s+\$remote_addr;", block)

        timeout_match = re.search(r"proxy_read_timeout\s+(\d+)([smh]?);", block)
        assert timeout_match is not None, f"{path} must set proxy_read_timeout"
        timeout_val = int(timeout_match.group(1))
        unit = timeout_match.group(2)
        timeout_seconds = (
            timeout_val * 3600
            if unit == "h"
            else timeout_val * 60
            if unit == "m"
            else timeout_val
        )
        assert timeout_seconds >= 300, f"{path} proxy_read_timeout should be tuned for long MJPEG streams"
