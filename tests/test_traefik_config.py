"""Stdlib-only validation tests for Traefik v3 reverse proxy configuration."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

try:
    import yaml  # type: ignore[import-untyped]
except ImportError:  # pragma: no cover - stdlib-only environment
    yaml = None

REPO_ROOT = Path(__file__).resolve().parent.parent
DYNAMIC_CONFIG_PATH = REPO_ROOT / "deploy" / "traefik" / "dynamic.yml"
COMPOSE_OVERLAY_PATH = REPO_ROOT / "docker-compose.traefik.yml"
BASE_COMPOSE_PATH = REPO_ROOT / "docker-compose.yml"


def _strip_yaml_quotes(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
        return value[1:-1]
    return value


def _parse_scalar(raw: str) -> Any:
    raw = raw.strip()
    if raw == "!reset []" or raw == "[]":
        return []
    if raw == "{}":
        return {}
    if raw.startswith(("'", '"')) and raw.endswith(("'", '"')) and len(raw) >= 2:
        return raw[1:-1]
    lower = raw.lower()
    if lower == "true":
        return True
    if lower == "false":
        return False
    if lower in ("null", "~", ""):
        return None
    if re.fullmatch(r"-?\d+", raw):
        return int(raw)
    return raw


def _stdlib_parse_yaml(text: str) -> dict[str, Any]:
    """Minimal indentation-based YAML subset parser using only the Python stdlib."""
    cleaned: list[tuple[int, str]] = []
    for raw_line in text.splitlines():
        if "\t" in raw_line:
            raise ValueError(f"Tab indentation is not valid YAML: {raw_line!r}")
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(raw_line) - len(raw_line.lstrip(" "))
        cleaned.append((indent, stripped))

    def parse_block(index: int, min_indent: int) -> tuple[Any, int]:
        if index >= len(cleaned):
            return {}, index
        first_indent, first_line = cleaned[index]
        if first_line.startswith("- "):
            items: list[Any] = []
            while index < len(cleaned):
                indent, line = cleaned[index]
                if indent < min_indent or indent != first_indent or not line.startswith("- "):
                    break
                item_content = line[2:].strip()
                index += 1
                # Inline mapping inside list item, e.g. `- url: "http://traffic:5000"`
                # In YAML, mapping keys are separated by `: ` (colon + space) or trailing `:`.
                if (
                    (": " in item_content or item_content.endswith(":"))
                    and not item_content.startswith(("'", '"'))
                    and not item_content.startswith("--")
                ):
                    key, _, val = item_content.partition(":")
                    entry: dict[str, Any] = {key.strip(): _parse_scalar(val)}
                    if index < len(cleaned) and cleaned[index][0] > indent:
                        extra, index = parse_block(index, cleaned[index][0])
                        if isinstance(extra, dict):
                            entry.update(extra)
                    items.append(entry)
                else:
                    items.append(_parse_scalar(item_content))
            return items, index

        mapping: dict[str, Any] = {}
        while index < len(cleaned):
            indent, line = cleaned[index]
            if indent < min_indent:
                break
            if indent > first_indent:
                raise ValueError(f"Unexpected indentation at line: {line!r}")
            if line.startswith("- "):
                break
            key, sep, rest = line.partition(":")
            if not sep:
                raise ValueError(f"Expected key: value at line: {line!r}")
            key = _strip_yaml_quotes(key)
            rest = rest.strip()
            index += 1
            if rest:
                mapping[key] = _parse_scalar(rest)
            else:
                if index < len(cleaned) and cleaned[index][0] > indent:
                    value, index = parse_block(index, cleaned[index][0])
                    mapping[key] = value
                else:
                    mapping[key] = {}
        return mapping, index

    parsed, _ = parse_block(0, 0)
    assert isinstance(parsed, dict)
    return parsed


def _load_yaml(path: Path) -> dict[str, Any]:
    text = path.read_text(encoding="utf-8")
    if yaml is not None:
        class _ComposeSafeLoader(yaml.SafeLoader):
            pass

        _ComposeSafeLoader.add_constructor(
            "!reset", lambda loader, node: loader.construct_sequence(node)
        )
        data = yaml.load(text, Loader=_ComposeSafeLoader)
        assert isinstance(data, dict)
        return data
    return _stdlib_parse_yaml(text)


class TestTraefikDynamicConfig:
    """Validate deploy/traefik/dynamic.yml."""

    def test_file_exists_and_uses_spaces(self) -> None:
        assert DYNAMIC_CONFIG_PATH.is_file(), "deploy/traefik/dynamic.yml must exist"
        raw = DYNAMIC_CONFIG_PATH.read_text(encoding="utf-8")
        assert raw.strip(), "dynamic.yml must not be empty"
        assert "\t" not in raw, "YAML must use spaces, not tabs"

    def test_tls_min_version_and_strong_ciphers(self) -> None:
        cfg = _load_yaml(DYNAMIC_CONFIG_PATH)
        tls_default = cfg["tls"]["options"]["default"]
        assert tls_default["minVersion"] == "VersionTLS12"
        assert tls_default.get("sniStrict") is True

        ciphers = tls_default["cipherSuites"]
        assert isinstance(ciphers, list) and len(ciphers) >= 4
        weak_tokens = ("RC4", "3DES", "DES", "CBC", "MD5", "SHA1", "NULL", "EXPORT")
        for cipher in ciphers:
            assert cipher.startswith("TLS_ECDHE_"), f"Expected ECDHE forward-secret cipher: {cipher}"
            for weak in weak_tokens:
                assert weak not in cipher, f"Weak cipher token {weak!r} found in {cipher}"

    def test_security_headers_middleware(self) -> None:
        cfg = _load_yaml(DYNAMIC_CONFIG_PATH)
        headers = cfg["http"]["middlewares"]["security-headers"]["headers"]
        assert int(headers["stsSeconds"]) >= 31536000
        assert headers["stsIncludeSubdomains"] is True
        assert headers["stsPreload"] is True
        assert headers["forceSTSHeader"] is True
        assert headers["frameDeny"] is True
        assert headers["contentTypeNosniff"] is True
        assert headers["browserXssFilter"] is True

    def test_rate_limit_middleware(self) -> None:
        cfg = _load_yaml(DYNAMIC_CONFIG_PATH)
        rate_limit = cfg["http"]["middlewares"]["rate-limit"]["rateLimit"]
        assert int(rate_limit["average"]) > 0
        assert int(rate_limit["burst"]) >= int(rate_limit["average"])

    def test_unbuffered_mjpeg_stream_service(self) -> None:
        cfg = _load_yaml(DYNAMIC_CONFIG_PATH)
        stream_lb = cfg["http"]["services"]["smart-traffic-stream"]["loadBalancer"]
        assert str(stream_lb["responseForwarding"]["flushInterval"]) == "-1"
        servers = stream_lb["servers"]
        assert isinstance(servers, list) and len(servers) >= 1
        assert any(":5000" in str(srv.get("url", "")) for srv in servers)


class TestTraefikComposeOverlay:
    """Validate docker-compose.traefik.yml and its alignment with docker-compose.yml."""

    def test_file_exists_and_uses_spaces(self) -> None:
        assert COMPOSE_OVERLAY_PATH.is_file(), "docker-compose.traefik.yml must exist"
        raw = COMPOSE_OVERLAY_PATH.read_text(encoding="utf-8")
        assert raw.strip(), "docker-compose.traefik.yml must not be empty"
        assert "\t" not in raw, "YAML must use spaces, not tabs"

    def test_traefik_v3_service_acme_and_https_redirect(self) -> None:
        compose = _load_yaml(COMPOSE_OVERLAY_PATH)
        traefik = compose["services"]["traefik"]
        assert str(traefik["image"]).startswith("traefik:v3")

        command = traefik["command"]
        assert isinstance(command, list)
        cmd_set = set(command)

        # Docker & file providers
        assert "--providers.docker=true" in cmd_set
        assert "--providers.docker.exposedbydefault=false" in cmd_set
        assert "--providers.file.filename=/etc/traefik/dynamic.yml" in cmd_set

        # HTTP -> HTTPS permanent redirect
        assert "--entrypoints.web.address=:80" in cmd_set
        assert "--entrypoints.web.http.redirections.entrypoint.to=websecure" in cmd_set
        assert "--entrypoints.web.http.redirections.entrypoint.scheme=https" in cmd_set
        assert "--entrypoints.websecure.address=:443" in cmd_set

        # Let's Encrypt ACME HTTP-01 challenge resolver
        assert "--certificatesresolvers.letsencrypt.acme.httpchallenge=true" in cmd_set
        assert "--certificatesresolvers.letsencrypt.acme.httpchallenge.entrypoint=web" in cmd_set
        assert any(c.startswith("--certificatesresolvers.letsencrypt.acme.email=") for c in command)
        assert any(c.startswith("--certificatesresolvers.letsencrypt.acme.storage=") for c in command)

        # Dashboard disabled for enterprise hardening
        assert "--api.dashboard=false" in cmd_set
        assert "--api.insecure=true" not in cmd_set

        # Ports & dynamic.yml mount
        ports = [str(p) for p in traefik["ports"]]
        assert "80:80" in ports
        assert "443:443" in ports
        volumes = [str(v) for v in traefik["volumes"]]
        assert any(
            "deploy/traefik/dynamic.yml:/etc/traefik/dynamic.yml:ro" in v for v in volumes
        )

    def test_app_service_overlay_labels_proxy_trust_and_no_host_port(self) -> None:
        base = _load_yaml(BASE_COMPOSE_PATH)
        overlay = _load_yaml(COMPOSE_OVERLAY_PATH)

        # Overlay must target the same app service key defined in docker-compose.yml
        base_services = set(base["services"].keys())
        overlay_app_services = set(overlay["services"].keys()) - {"traefik"}
        assert overlay_app_services == base_services, (
            f"Overlay app service {overlay_app_services} must match base compose {base_services}"
        )

        app_name = next(iter(overlay_app_services))
        app = overlay["services"][app_name]

        # No host-exposed app port: ports must be reset/empty in the overlay
        raw_overlay = COMPOSE_OVERLAY_PATH.read_text(encoding="utf-8")
        assert "ports: !reset []" in raw_overlay
        assert app.get("ports") == []
        assert "5000:5000" not in raw_overlay

        # Proxy trust & secure cookies enabled
        env = app["environment"]
        assert str(env["TRAFFIC_TRUST_PROXY"]) == "1"
        assert str(env["TRAFFIC_COOKIE_SECURE"]) == "1"

        # Traefik labels for main router and dedicated /stream router
        labels = app["labels"]
        assert isinstance(labels, list)
        label_map = dict(item.split("=", 1) for item in labels)

        assert label_map["traefik.enable"] == "true"
        assert label_map["traefik.http.routers.smart-traffic.entrypoints"] == "websecure"
        assert label_map["traefik.http.routers.smart-traffic.tls"] == "true"
        assert label_map["traefik.http.routers.smart-traffic.tls.certresolver"] == "letsencrypt"
        assert label_map["traefik.http.routers.smart-traffic.tls.options"] == "default@file"
        assert "security-headers@file" in label_map["traefik.http.routers.smart-traffic.middlewares"]
        assert "rate-limit@file" in label_map["traefik.http.routers.smart-traffic.middlewares"]
        assert label_map["traefik.http.services.smart-traffic.loadbalancer.server.port"] == "5000"

        # Dedicated /stream router pointing to unbuffered dynamic.yml service
        assert "PathPrefix(`/stream`)" in label_map["traefik.http.routers.smart-traffic-stream.rule"]
        assert label_map["traefik.http.routers.smart-traffic-stream.entrypoints"] == "websecure"
        assert (
            label_map["traefik.http.routers.smart-traffic-stream.service"]
            == "smart-traffic-stream@file"
        )
        assert "security-headers@file" in label_map["traefik.http.routers.smart-traffic-stream.middlewares"]
