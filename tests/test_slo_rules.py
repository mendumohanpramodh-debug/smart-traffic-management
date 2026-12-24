"""Pure-Python validation suite for deploy/monitoring/slo_rules.yml.

Uses Python standard library only (no PyYAML, no cv2, no YOLO weights).
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SLO_RULES_PATH = REPO_ROOT / "deploy" / "monitoring" / "slo_rules.yml"

REQUIRED_GROUPS = {
    "smart_traffic_sli_rules",
    "smart_traffic_slo_alerts",
}

REQUIRED_RECORDING_RULES = {
    "smart_traffic:api_availability:ratio_rate5m",
    "smart_traffic:api_availability:ratio_rate30m",
    "smart_traffic:api_availability:ratio_rate1h",
    "smart_traffic:api_availability:ratio_rate6h",
    "smart_traffic:api_latency_p95:seconds_rate5m",
    "smart_traffic:cv_pipeline_fps:avg5m",
    "smart_traffic:sqlite_query_error_rate:ratio_rate5m",
}

REQUIRED_ALERTS = {
    "SmartTrafficHighErrorRateFastBurn",
    "SmartTrafficHighLatencyP95",
    "SmartTrafficLowPipelineFPS",
    "SmartTrafficDatabaseUnhealthy",
    "SmartTrafficWorkerDown",
}

VALID_SEVERITIES = {"warning", "critical"}

SECRET_PATTERNS = [
    re.compile(r"-----BEGIN [A-Z ]+PRIVATE KEY-----"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bghp_[A-Za-z0-9]{36}\b"),
    re.compile(r"\bsk-[A-Za-z0-9]{20,}\b"),
    re.compile(r"(?i)\b(?:password|passwd|api_key|apikey|secret_key|bearer)\s*[:=]\s*['\"]?[^\s'\"]{6,}"),
]


def _unquote(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
        return value[1:-1]
    return value


def _parse_prometheus_rules(text: str) -> dict[str, list[dict]]:
    """Minimal pure-stdlib parser for Prometheus rule files."""
    groups: dict[str, list[dict]] = {}
    lines = text.splitlines()
    i = 0
    current_group: str | None = None
    current_rule: dict | None = None
    current_section: str | None = None  # "labels" or "annotations"

    while i < len(lines):
        raw = lines[i]
        stripped = raw.strip()
        i += 1

        if not stripped or stripped.startswith("#"):
            continue

        indent = len(raw) - len(raw.lstrip(" "))

        # Group header: "  - name: <group_name>"
        if indent == 2 and stripped.startswith("- name:"):
            current_group = _unquote(stripped.split(":", 1)[1])
            groups[current_group] = []
            current_rule = None
            current_section = None
            continue

        if current_group is None:
            continue

        # Rule entry: "      - record: ..." or "      - alert: ..."
        if indent == 6 and (stripped.startswith("- record:") or stripped.startswith("- alert:")):
            kind, val = stripped[2:].split(":", 1)
            current_rule = {
                "kind": kind.strip(),
                "name": _unquote(val),
                "expr": "",
                "for": "",
                "labels": {},
                "annotations": {},
            }
            groups[current_group].append(current_rule)
            current_section = None
            continue

        if current_rule is None:
            continue

        # Rule fields at indent 8
        if indent == 8 and ":" in stripped:
            key, val = stripped.split(":", 1)
            key = key.strip()
            val = val.strip()

            if key in {"labels", "annotations"}:
                current_section = key
                continue

            current_section = None
            if val in {"|", ">", "|-", ">-"}:
                block_lines: list[str] = []
                while i < len(lines):
                    nxt = lines[i]
                    if nxt.strip() == "":
                        block_lines.append("")
                        i += 1
                        continue
                    nxt_indent = len(nxt) - len(nxt.lstrip(" "))
                    if nxt_indent > indent:
                        block_lines.append(nxt.strip())
                        i += 1
                    else:
                        break
                current_rule[key] = "\n".join(block_lines).strip()
            else:
                current_rule[key] = _unquote(val)
            continue

        # Nested labels / annotations at indent 10
        if indent == 10 and current_section in {"labels", "annotations"} and ":" in stripped:
            key, val = stripped.split(":", 1)
            current_rule[current_section][key.strip()] = _unquote(val)

    return groups


@pytest.fixture(scope="module")
def raw_text() -> str:
    assert SLO_RULES_PATH.is_file(), f"Missing SLO rules file: {SLO_RULES_PATH}"
    return SLO_RULES_PATH.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def parsed_groups(raw_text: str) -> dict[str, list[dict]]:
    return _parse_prometheus_rules(raw_text)


def test_slo_rules_file_exists_and_non_empty(raw_text: str) -> None:
    assert SLO_RULES_PATH.is_file()
    assert len(raw_text.strip()) > 0
    assert raw_text.lstrip().startswith("#") or raw_text.lstrip().startswith("groups:")
    assert "\ngroups:\n" in f"\n{raw_text}"


def test_zero_tabs_and_balanced_indentation(raw_text: str) -> None:
    assert "\t" not in raw_text, "YAML file must not contain tab characters"

    lines = raw_text.splitlines()
    in_block_scalar = False
    block_parent_indent = 0

    for lineno, line in enumerate(lines, start=1):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue

        indent = len(line) - len(line.lstrip(" "))

        if in_block_scalar:
            if indent > block_parent_indent:
                assert indent % 2 == 0, f"Line {lineno} inside block scalar has odd indentation ({indent})"
                continue
            in_block_scalar = False

        assert indent % 2 == 0, f"Line {lineno} has unbalanced odd indentation ({indent}): {line!r}"

        if stripped.endswith((": |", ": >", ": |-", ": >-")):
            in_block_scalar = True
            block_parent_indent = indent


def test_required_rule_groups_present(parsed_groups: dict[str, list[dict]]) -> None:
    assert REQUIRED_GROUPS.issubset(parsed_groups.keys()), (
        f"Missing required rule groups: {REQUIRED_GROUPS - set(parsed_groups.keys())}"
    )


def test_recording_rules_complete(parsed_groups: dict[str, list[dict]]) -> None:
    sli_rules = parsed_groups["smart_traffic_sli_rules"]
    record_map = {r["name"]: r for r in sli_rules if r["kind"] == "record"}

    missing = REQUIRED_RECORDING_RULES - set(record_map.keys())
    assert not missing, f"Missing required recording rules: {missing}"

    for name, rule in record_map.items():
        assert rule["expr"], f"Recording rule {name} must have a non-empty expr"


def test_required_alerts_present(parsed_groups: dict[str, list[dict]]) -> None:
    alert_rules = parsed_groups["smart_traffic_slo_alerts"]
    alert_names = {r["name"] for r in alert_rules if r["kind"] == "alert"}

    missing = REQUIRED_ALERTS - alert_names
    assert not missing, f"Missing required alert rules: {missing}"


def test_every_alert_has_valid_labels_and_annotations(parsed_groups: dict[str, list[dict]]) -> None:
    alert_rules = [r for r in parsed_groups["smart_traffic_slo_alerts"] if r["kind"] == "alert"]
    assert alert_rules, "smart_traffic_slo_alerts must define at least one alert"

    for rule in alert_rules:
        name = rule["name"]
        assert rule["expr"], f"Alert {name} must have a non-empty expr"

        labels = rule["labels"]
        assert "severity" in labels, f"Alert {name} missing severity label"
        assert labels["severity"] in VALID_SEVERITIES, (
            f"Alert {name} has invalid severity {labels['severity']!r}; expected one of {VALID_SEVERITIES}"
        )
        assert labels.get("service") == "smart-traffic-management", (
            f"Alert {name} must set label service: smart-traffic-management"
        )

        annotations = rule["annotations"]
        for key in ("summary", "description", "runbook_url"):
            assert annotations.get(key), f"Alert {name} missing non-empty annotation '{key}'"
        assert annotations["runbook_url"].startswith(("https://", "http://")), (
            f"Alert {name} runbook_url must be a valid HTTP(S) URL"
        )


def test_key_alert_slo_semantics(parsed_groups: dict[str, list[dict]]) -> None:
    alerts = {
        r["name"]: r
        for r in parsed_groups["smart_traffic_slo_alerts"]
        if r["kind"] == "alert"
    }

    fast_burn = alerts["SmartTrafficHighErrorRateFastBurn"]
    assert fast_burn["labels"]["severity"] == "critical"
    assert "5m" in fast_burn["expr"] and "1h" in fast_burn["expr"], (
        "SmartTrafficHighErrorRateFastBurn must check both 5m and 1h windows"
    )
    assert "0.001" in fast_burn["expr"], "Fast burn alert must reference 99.9% SLO error budget (0.001)"

    latency = alerts["SmartTrafficHighLatencyP95"]
    assert latency["labels"]["severity"] == "warning"
    assert "0.25" in latency["expr"], "SmartTrafficHighLatencyP95 must alert above 250ms (0.25s)"
    assert latency["for"] == "5m", "SmartTrafficHighLatencyP95 must have 'for: 5m'"

    db_alert = alerts["SmartTrafficDatabaseUnhealthy"]
    assert db_alert["labels"]["severity"] == "critical"

    worker_alert = alerts["SmartTrafficWorkerDown"]
    assert worker_alert["labels"]["severity"] == "critical"
    assert "traffic_worker_up" in worker_alert["expr"]


def test_zero_hardcoded_secrets(raw_text: str) -> None:
    for pattern in SECRET_PATTERNS:
        match = pattern.search(raw_text)
        assert match is None, f"Potential hardcoded secret detected in slo_rules.yml: {match.group(0)!r}"
