from __future__ import annotations

from pathlib import Path
import re

ROOT = Path(__file__).resolve().parent.parent
CADDYFILE_PATH = ROOT / "deploy" / "caddy" / "Caddyfile"
COMPOSE_PATH = ROOT / "docker-compose.caddy.yml"


def _extract_top_level_section(text: str, section: str) -> str:
    """Extract a top-level YAML mapping block using stdlib only."""
    lines = text.splitlines()
    start_idx = None
    for idx, line in enumerate(lines):
        if re.match(rf"^{re.escape(section)}:\s*(#.*)?$", line):
            start_idx = idx + 1
            break
    assert start_idx is not None, f"Missing top-level '{section}:' section"

    collected: list[str] = []
    for line in lines[start_idx:]:
        if line and not line.startswith((" ", "\t", "#")):
            break
        collected.append(line)
    return "\n".join(collected)


def _extract_service_block(services_text: str, service_name: str) -> str:
    """Extract a 2-space-indented service block from a Compose services section."""
    lines = services_text.splitlines()
    start_idx = None
    for idx, line in enumerate(lines):
        if re.match(rf"^  {re.escape(service_name)}:\s*(#.*)?$", line):
            start_idx = idx + 1
            break
    assert start_idx is not None, f"Missing service '{service_name}'"

    collected: list[str] = []
    for line in lines[start_idx:]:
        if re.match(r"^  [^\s#]", line):
            break
        collected.append(line)
    return "\n".join(collected)


def _extract_caddy_block(text: str, header_pattern: str) -> str:
    """Extract a balanced {...} block starting at header_pattern."""
    match = re.search(header_pattern, text)
    assert match is not None, f"Missing Caddyfile block matching {header_pattern!r}"
    open_idx = text.find("{", match.start())
    assert open_idx != -1, f"Missing opening brace for {header_pattern!r}"

    depth = 0
    for idx in range(open_idx, len(text)):
        ch = text[idx]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[open_idx : idx + 1]
    raise AssertionError(f"Unbalanced braces in Caddyfile block {header_pattern!r}")


# ---------------------------------------------------------------------------
# deploy/caddy/Caddyfile tests
# ---------------------------------------------------------------------------


def test_caddyfile_exists_and_has_balanced_braces():
    assert CADDYFILE_PATH.is_file(), "deploy/caddy/Caddyfile must exist"
    content = CADDYFILE_PATH.read_text(encoding="utf-8")
    assert content.strip(), "Caddyfile must not be empty"

    # Strip comments before verifying brace balance
    uncommented = "\n".join(
        line.split("#", 1)[0] for line in content.splitlines()
    )
    depth = 0
    for ch in uncommented:
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            assert depth >= 0, "Unexpected closing brace in Caddyfile"
    assert depth == 0, "Unbalanced braces in Caddyfile"


def test_caddyfile_automatic_tls_domain_and_reverse_proxy():
    content = CADDYFILE_PATH.read_text(encoding="utf-8")
    assert "{$TRAFFIC_DOMAIN:localhost}" in content
    assert re.search(r"\breverse_proxy\s+app:5000\b", content)


def test_caddyfile_unbuffered_mjpeg_stream():
    content = CADDYFILE_PATH.read_text(encoding="utf-8")
    stream_block = _extract_caddy_block(content, r"handle\s+/stream\s*\{")
    assert re.search(r"\breverse_proxy\s+app:5000\b", stream_block)
    assert re.search(r"\bflush_interval\s+-1\b", stream_block)
    assert "encode " not in stream_block, "MJPEG /stream must not be compressed"


def test_caddyfile_strict_security_headers():
    content = CADDYFILE_PATH.read_text(encoding="utf-8")
    header_block = _extract_caddy_block(content, r"\bheader\s*\{")
    assert "Strict-Transport-Security" in header_block
    assert "max-age=" in header_block
    assert "includeSubDomains" in header_block
    assert re.search(r'X-Content-Type-Options\s+"?nosniff"?', header_block)
    assert re.search(r'X-Frame-Options\s+"?(DENY|SAMEORIGIN)"?', header_block)
    assert "Referrer-Policy" in header_block
    assert "-Server" in header_block


def test_caddyfile_request_body_limit_and_json_logging():
    content = CADDYFILE_PATH.read_text(encoding="utf-8")
    body_block = _extract_caddy_block(content, r"\brequest_body\s*\{")
    assert re.search(r"\bmax_size\s+210MB\b", body_block)

    log_block = _extract_caddy_block(content, r"\blog\s*\{")
    assert re.search(r"\bformat\s+json\b", log_block)


# ---------------------------------------------------------------------------
# docker-compose.caddy.yml tests
# ---------------------------------------------------------------------------


def test_compose_file_structure_and_services():
    assert COMPOSE_PATH.is_file(), "docker-compose.caddy.yml must exist"
    content = COMPOSE_PATH.read_text(encoding="utf-8")
    services = _extract_top_level_section(content, "services")
    networks = _extract_top_level_section(content, "networks")
    volumes = _extract_top_level_section(content, "volumes")

    traffic_svc = _extract_service_block(services, "traffic")
    caddy_svc = _extract_service_block(services, "caddy")

    assert "smart-traffic" in traffic_svc
    assert re.search(r"image:\s*caddy:2-alpine\b", caddy_svc)

    # Persistent Caddy TLS state and config volumes
    assert re.search(r"^\s*caddy_data:\s*$", volumes, re.MULTILINE)
    assert re.search(r"^\s*caddy_config:\s*$", volumes, re.MULTILINE)
    assert "caddy_data:/data" in caddy_svc
    assert "caddy_config:/config" in caddy_svc
    assert "./deploy/caddy/Caddyfile:/etc/caddy/Caddyfile:ro" in caddy_svc

    # Caddy publishes HTTP/HTTPS ports and waits for healthy upstream
    assert '"80:80"' in caddy_svc or "80:80" in caddy_svc
    assert '"443:443"' in caddy_svc or "443:443" in caddy_svc
    assert "condition: service_healthy" in caddy_svc

    # Internal network declared with internal: true
    assert re.search(r"^\s*internal:\s*$", networks, re.MULTILINE)
    assert re.search(r"^\s*internal:\s*true\s*$", networks, re.MULTILINE)


def test_compose_trust_proxy_and_network_isolation():
    content = COMPOSE_PATH.read_text(encoding="utf-8")
    services = _extract_top_level_section(content, "services")
    traffic_svc = _extract_service_block(services, "traffic")

    # App trusts proxy headers and marks session cookies secure
    assert re.search(
        r'TRAFFIC_TRUST_PROXY\s*[:=]\s*["\']?1["\']?', traffic_svc
    ), "traffic service must set TRAFFIC_TRUST_PROXY=1"
    assert re.search(
        r'TRAFFIC_COOKIE_SECURE\s*[:=]\s*["\']?1["\']?', traffic_svc
    ), "traffic service must set TRAFFIC_COOKIE_SECURE=1"

    # App port must NOT be published directly to the host
    assert not re.search(
        r"^\s*ports:\s*$", traffic_svc, re.MULTILINE
    ), "traffic service must not publish host ports directly"
    assert re.search(r"^\s*expose:\s*$", traffic_svc, re.MULTILINE)
    assert '"5000"' in traffic_svc or "5000" in traffic_svc

    # Service alias 'app' matches Caddyfile reverse_proxy app:5000
    assert re.search(r"^\s*-\s*app\s*$", traffic_svc, re.MULTILINE)


def test_compose_healthchecks_and_security_hardening():
    content = COMPOSE_PATH.read_text(encoding="utf-8")
    services = _extract_top_level_section(content, "services")
    traffic_svc = _extract_service_block(services, "traffic")
    caddy_svc = _extract_service_block(services, "caddy")

    for name, svc in (("traffic", traffic_svc), ("caddy", caddy_svc)):
        assert re.search(
            r"^\s*healthcheck:\s*$", svc, re.MULTILINE
        ), f"{name} service must define a healthcheck"
        assert re.search(
            r"^\s*read_only:\s*true\s*$", svc, re.MULTILINE
        ), f"{name} service must set read_only: true"
        assert "no-new-privileges:true" in svc, (
            f"{name} service must enable no-new-privileges:true"
        )
        assert re.search(
            r"^\s*cap_drop:\s*$", svc, re.MULTILINE
        ), f"{name} service must drop capabilities"
        assert re.search(
            r"^\s*-\s*ALL\s*$", svc, re.MULTILINE
        ), f"{name} service must drop ALL capabilities"
        assert re.search(
            r"^\s*tmpfs:\s*$", svc, re.MULTILINE
        ), f"{name} service must mount /tmp as tmpfs"

    # Caddy only adds NET_BIND_SERVICE for ports 80/443
    assert "NET_BIND_SERVICE" in caddy_svc
    assert "cap_add:" not in traffic_svc
