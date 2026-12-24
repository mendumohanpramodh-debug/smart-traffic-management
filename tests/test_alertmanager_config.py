"""Pure-Python validation suite for deploy/monitoring/alertmanager.yml.

Uses only the Python standard library (no PyYAML, cv2, or model weights) so it
can run in minimal CI and pre-deployment environments.
"""

from __future__ import annotations

import re
from pathlib import Path
from urllib.parse import urlparse

REPO_ROOT = Path(__file__).resolve().parent.parent
ALERTMANAGER_CONFIG = REPO_ROOT / "deploy" / "monitoring" / "alertmanager.yml"

REQUIRED_TOP_LEVEL_SECTIONS = ("global", "route", "inhibit_rules", "receivers")
EXPECTED_RECEIVERS = ("default-webhook", "slack-warnings", "pagerduty-critical")


def _read_config() -> str:
    assert ALERTMANAGER_CONFIG.is_file(), (
        f"Missing Alertmanager config at {ALERTMANAGER_CONFIG}"
    )
    return ALERTMANAGER_CONFIG.read_text(encoding="utf-8")


def _extract_top_level_sections(text: str) -> dict[str, list[str]]:
    """Split a YAML document into top-level key -> list of body lines."""
    sections: dict[str, list[str]] = {}
    current_key: str | None = None
    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if not raw_line.startswith(" "):
            match = re.match(r"^([A-Za-z0-9_]+):\s*(.*)$", raw_line)
            assert match, f"Malformed top-level YAML line: {raw_line!r}"
            current_key = match.group(1)
            assert current_key not in sections, (
                f"Duplicate top-level section: {current_key}"
            )
            sections[current_key] = []
        else:
            assert current_key is not None, (
                f"Indented line before any top-level section: {raw_line!r}"
            )
            sections[current_key].append(raw_line)
    return sections


def _extract_receiver_names(receivers_lines: list[str]) -> list[str]:
    names: list[str] = []
    for line in receivers_lines:
        match = re.match(r"^\s*-\s+name:\s*['\"]?([^'\"\s#]+)['\"]?\s*$", line)
        if match:
            names.append(match.group(1))
    return names


def _extract_referenced_receivers(route_lines: list[str]) -> list[str]:
    referenced: list[str] = []
    for line in route_lines:
        match = re.match(r"^\s*receiver:\s*['\"]?([^'\"\s#]+)['\"]?\s*$", line)
        if match:
            referenced.append(match.group(1))
    return referenced


def test_file_exists_non_empty_and_has_zero_tabs() -> None:
    text = _read_config()
    assert text.strip(), "alertmanager.yml must not be empty"
    assert "\t" not in text, "YAML configuration must not contain tab characters"
    assert "\r\n" not in text, "YAML configuration must use LF line endings"
    assert text.endswith("\n"), "YAML configuration must end with a trailing newline"


def test_required_top_level_sections_defined() -> None:
    sections = _extract_top_level_sections(_read_config())
    for section in REQUIRED_TOP_LEVEL_SECTIONS:
        assert section in sections, f"Missing required top-level section: {section}"
        assert sections[section], f"Top-level section '{section}' must not be empty"


def test_global_resolve_timeout() -> None:
    sections = _extract_top_level_sections(_read_config())
    global_block = "\n".join(sections["global"])
    assert re.search(r"^\s+resolve_timeout:\s*5m\s*$", global_block, re.MULTILINE), (
        "global.resolve_timeout must be set to 5m"
    )


def test_route_timing_grouping_and_child_routes() -> None:
    sections = _extract_top_level_sections(_read_config())
    route_block = "\n".join(sections["route"])

    assert re.search(
        r"^\s+group_by:\s*\[\s*'alertname'\s*,\s*'service'\s*,\s*'intersection'\s*\]\s*$",
        route_block,
        re.MULTILINE,
    ), "route.group_by must group by alertname, service, and intersection"
    assert re.search(r"^\s+group_wait:\s*30s\s*$", route_block, re.MULTILINE)
    assert re.search(r"^\s+group_interval:\s*5m\s*$", route_block, re.MULTILINE)
    assert re.search(r"^\s+repeat_interval:\s*4h\s*$", route_block, re.MULTILINE)
    assert re.search(
        r"^\s+receiver:\s*['\"]?default-webhook['\"]?\s*$",
        route_block,
        re.MULTILINE,
    )

    # Child route for critical alerts -> pagerduty-critical with 1h repeat_interval
    critical_route_match = re.search(
        r"severity=\"?critical\"?.*?receiver:\s*['\"]?pagerduty-critical['\"]?.*?repeat_interval:\s*1h",
        route_block,
        re.DOTALL,
    )
    assert critical_route_match, (
        "Critical child route must route severity=critical to pagerduty-critical "
        "with repeat_interval: 1h"
    )

    # Child route for warning alerts -> slack-warnings
    warning_route_match = re.search(
        r"severity=\"?warning\"?.*?receiver:\s*['\"]?slack-warnings['\"]?",
        route_block,
        re.DOTALL,
    )
    assert warning_route_match, (
        "Warning child route must route severity=warning to slack-warnings"
    )


def test_inhibit_rules_suppress_warning_when_critical_active() -> None:
    sections = _extract_top_level_sections(_read_config())
    inhibit_block = "\n".join(sections["inhibit_rules"])

    assert re.search(r"source_matchers:", inhibit_block)
    assert re.search(r'severity="critical"', inhibit_block)
    assert re.search(r"target_matchers:", inhibit_block)
    assert re.search(r'severity="warning"', inhibit_block)
    assert re.search(
        r"equal:\s*\[\s*'alertname'\s*,\s*'service'\s*\]",
        inhibit_block,
    ), "inhibit_rules must match on equal alertname and service"


def test_all_referenced_receivers_exist_and_are_unique() -> None:
    sections = _extract_top_level_sections(_read_config())
    defined = _extract_receiver_names(sections["receivers"])
    referenced = _extract_referenced_receivers(sections["route"])

    assert defined, "No receivers found in alertmanager.yml"
    assert len(defined) == len(set(defined)), (
        f"Duplicate receiver definitions found: {defined}"
    )

    for expected in EXPECTED_RECEIVERS:
        assert expected in defined, f"Expected receiver '{expected}' not defined"

    assert referenced, "No receiver references found in route section"
    missing = set(referenced) - set(defined)
    assert not missing, f"Route references undefined receiver(s): {sorted(missing)}"


def test_no_real_secrets_or_live_webhook_urls() -> None:
    text = _read_config()

    # Ensure placeholder PagerDuty key is used rather than a real 32-hex key
    assert "REPLACE_WITH_PAGERDUTY_KEY" in text

    # Every URL must use a reserved .invalid domain (RFC 2606)
    urls = re.findall(r"https?://[^\s'\"]+", text)
    assert urls, "Expected placeholder webhook URLs in receivers"
    for url in urls:
        parsed = urlparse(url)
        assert parsed.hostname is not None, f"Invalid URL: {url}"
        assert parsed.hostname.endswith(".invalid"), (
            f"Live or non-placeholder webhook URL detected: {url}"
        )

    # Guard against common live webhook hosts and real secret token patterns
    forbidden_patterns = (
        r"hooks\.slack\.com",
        r"discord\.com/api/webhooks",
        r"events\.pagerduty\.com",
        r"xox[baprs]-[A-Za-z0-9-]+",
        r"ghp_[A-Za-z0-9]{20,}",
        r"AKIA[0-9A-Z]{16}",
        r"routing_key:\s*['\"]?[0-9a-fA-F]{32}['\"]?",
    )
    for pattern in forbidden_patterns:
        assert not re.search(pattern, text), (
            f"Potential secret or live webhook pattern matched: {pattern}"
        )
