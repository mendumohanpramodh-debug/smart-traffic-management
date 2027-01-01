"""Validation tests for the Smart Traffic Management Kubernetes Helm chart.

Uses only the Python standard library by default, with an optional PyYAML
fallback so the suite passes reliably whether or not PyYAML is installed.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest

try:
    import yaml  # type: ignore[import-untyped]
except ImportError:  # pragma: no cover - CI environments without PyYAML
    yaml = None

ROOT = Path(__file__).resolve().parent.parent
CHART_DIR = ROOT / "deploy" / "helm" / "smart-traffic"
TEMPLATES_DIR = CHART_DIR / "templates"
CHART_YAML = CHART_DIR / "Chart.yaml"
VALUES_YAML = CHART_DIR / "values.yaml"

REQUIRED_TEMPLATES = (
    "_helpers.tpl",
    "deployment.yaml",
    "service.yaml",
    "pvc.yaml",
    "configmap.yaml",
    "secret.yaml",
    "ingress.yaml",
    "serviceaccount.yaml",
    "NOTES.txt",
)

SECRET_ENV_KEYS = (
    "TRAFFIC_SECRET_KEY",
    "TRAFFIC_API_KEY",
    "TRAFFIC_ADMIN_PASSWORD",
)


def _read_text(path: Path) -> str:
    assert path.is_file(), f"Expected file does not exist: {path}"
    return path.read_text(encoding="utf-8")


def _parse_yaml_or_none(text: str) -> Any:
    if yaml is None:
        return None
    return yaml.safe_load(text)


def _strip_comments(text: str) -> str:
    lines = []
    for line in text.splitlines():
        stripped = line.lstrip()
        if stripped.startswith("#"):
            continue
        lines.append(line)
    return "\n".join(lines)


def _extract_top_level_scalars(text: str) -> dict[str, str]:
    """Minimal stdlib parser for top-level YAML key: value scalars."""
    result: dict[str, str] = {}
    for line in text.splitlines():
        if not line or line[0].isspace() or line.startswith("#") or line.startswith("---"):
            continue
        if ":" not in line:
            continue
        key, _, raw_value = line.partition(":")
        value = raw_value.strip()
        if value and not value.startswith("#"):
            if (value.startswith('"') and value.endswith('"')) or (
                value.startswith("'") and value.endswith("'")
            ):
                value = value[1:-1]
            result[key.strip()] = value
    return result


def test_chart_yaml_metadata() -> None:
    content = _read_text(CHART_YAML)
    parsed = _parse_yaml_or_none(content)

    if isinstance(parsed, dict):
        assert parsed.get("apiVersion") == "v2"
        assert parsed.get("name") == "smart-traffic"
        assert parsed.get("type") == "application"
        assert parsed.get("version")
        assert parsed.get("appVersion")
        assert parsed.get("description")
    else:
        scalars = _extract_top_level_scalars(content)
        assert scalars.get("apiVersion") == "v2"
        assert scalars.get("name") == "smart-traffic"
        assert scalars.get("type") == "application"
        assert scalars.get("version")
        assert scalars.get("appVersion")
        assert scalars.get("description")


def test_values_yaml_core_settings() -> None:
    content = _read_text(VALUES_YAML)
    uncommented = _strip_comments(content)
    parsed = _parse_yaml_or_none(content)

    if isinstance(parsed, dict):
        assert parsed["replicaCount"] == 1
        assert parsed["strategy"] == "Recreate"
        assert parsed["image"]["repository"]
        assert parsed["podSecurityContext"]["runAsNonRoot"] is True
        assert parsed["securityContext"]["runAsNonRoot"] is True
        assert parsed["securityContext"]["allowPrivilegeEscalation"] is False
        assert parsed["securityContext"]["readOnlyRootFilesystem"] is True
        assert "ALL" in parsed["securityContext"]["capabilities"]["drop"]
        assert parsed["probes"]["liveness"]["path"] == "/healthz"
        assert parsed["probes"]["readiness"]["path"] == "/readyz"
        assert parsed["persistence"]["data"]["mountPath"] == "/app/data"
        assert parsed["persistence"]["uploads"]["mountPath"] == "/app/uploads"
        assert parsed["persistence"]["output"]["mountPath"] == "/app/output"
        assert parsed["service"]["port"] == 5000
        assert parsed["ingress"]["annotations"]["nginx.ingress.kubernetes.io/proxy-buffering"] == "off"
        assert any(
            p["path"] == "/stream"
            for host in parsed["ingress"]["hosts"]
            for p in host["paths"]
        )
        assert "tls" in parsed["ingress"]
        assert parsed["serviceMonitor"]["enabled"] is False
        assert parsed["serviceMonitor"]["path"] == "/metrics"
        assert parsed["config"]["TRAFFIC_DB_PATH"] == "/app/data/traffic.db"
    else:
        assert re.search(r"^replicaCount:\s*1\b", uncommented, re.MULTILINE)
        assert re.search(r"^strategy:\s*Recreate\b", uncommented, re.MULTILINE)
        assert re.search(r"^\s*runAsNonRoot:\s*true\b", uncommented, re.MULTILINE)
        assert re.search(r"^\s*allowPrivilegeEscalation:\s*false\b", uncommented, re.MULTILINE)
        assert re.search(r"^\s*readOnlyRootFilesystem:\s*true\b", uncommented, re.MULTILINE)
        assert "/healthz" in uncommented
        assert "/readyz" in uncommented
        for mount_path in ("/app/data", "/app/uploads", "/app/output"):
            assert mount_path in uncommented, f"Missing persistence mountPath {mount_path}"
        assert 'nginx.ingress.kubernetes.io/proxy-buffering: "off"' in uncommented
        assert "/stream" in uncommented
        assert re.search(r"^\s*tls:\s*\[\]", uncommented, re.MULTILINE)
        assert re.search(r"^serviceMonitor:", uncommented, re.MULTILINE)
        assert "/metrics" in uncommented
        assert "TRAFFIC_DB_PATH" in uncommented


@pytest.mark.parametrize("filename", REQUIRED_TEMPLATES)
def test_required_template_files_exist(filename: str) -> None:
    path = TEMPLATES_DIR / filename
    assert path.is_file(), f"Missing required Helm template: {path}"
    assert path.read_text(encoding="utf-8").strip(), f"Template file is empty: {path}"


def _all_template_files() -> list[Path]:
    assert TEMPLATES_DIR.is_dir(), f"Templates directory missing: {TEMPLATES_DIR}"
    return sorted(p for p in TEMPLATES_DIR.iterdir() if p.is_file())


@pytest.mark.parametrize("template_path", _all_template_files(), ids=lambda p: p.name)
def test_go_template_braces_and_blocks_are_balanced(template_path: Path) -> None:
    text = template_path.read_text(encoding="utf-8")

    # Verify balanced {{ and }} tokens without nesting.
    idx = 0
    depth = 0
    while idx < len(text):
        if text.startswith("{{", idx):
            depth += 1
            assert depth == 1, f"Nested '{{{{' found in {template_path.name} at offset {idx}"
            idx += 2
        elif text.startswith("}}", idx):
            depth -= 1
            assert depth == 0, f"Unmatched '}}}}' found in {template_path.name} at offset {idx}"
            idx += 2
        else:
            idx += 1
    assert depth == 0, f"Unclosed '{{{{' found in {template_path.name}"

    # Verify block directives (if / range / with / define) balance with end.
    actions = re.findall(r"\{\{-?\s*(.*?)\s*-?\}\}", text, flags=re.DOTALL)
    open_blocks = 0
    for action in actions:
        if action.startswith("/*"):
            continue
        keyword = action.split(None, 1)[0] if action.split() else ""
        if keyword in {"if", "range", "with", "define", "block"}:
            open_blocks += 1
        elif keyword == "end":
            open_blocks -= 1
            assert open_blocks >= 0, f"Unexpected 'end' in {template_path.name}"
    assert open_blocks == 0, f"Unclosed Go template block(s) ({open_blocks}) in {template_path.name}"


def test_deployment_template_security_probes_strategy_and_mounts() -> None:
    deployment = _read_text(TEMPLATES_DIR / "deployment.yaml")

    assert "kind: Deployment" in deployment
    assert "Recreate" in deployment
    assert "strategy:" in deployment
    assert "podSecurityContext" in deployment
    assert "securityContext" in deployment
    assert "/healthz" in deployment
    assert "/readyz" in deployment
    assert "livenessProbe:" in deployment
    assert "readinessProbe:" in deployment
    assert "configMapRef:" in deployment
    assert "secretRef:" in deployment
    for mount_path in ("/app/data", "/app/uploads", "/app/output", "/app/logs", "/tmp"):
        assert mount_path in deployment, f"Missing volumeMount for {mount_path} in deployment.yaml"


def test_pvc_and_ingress_templates() -> None:
    pvc = _read_text(TEMPLATES_DIR / "pvc.yaml")
    assert "kind: PersistentVolumeClaim" in pvc
    for component in ("data", "uploads", "output"):
        assert f'"{component}"' in pvc

    ingress = _read_text(TEMPLATES_DIR / "ingress.yaml")
    assert "kind: Ingress" in ingress
    assert "tls:" in ingress
    assert 'nginx.ingress.kubernetes.io/proxy-buffering: "off"' in ingress


def test_zero_hardcoded_secrets() -> None:
    values_text = _read_text(VALUES_YAML)
    values_uncommented = _strip_comments(values_text)
    parsed = _parse_yaml_or_none(values_text)

    if isinstance(parsed, dict):
        secret_values = parsed.get("secrets", {}).get("values", {})
        for key in SECRET_ENV_KEYS:
            assert key in secret_values, f"Missing secret key placeholder {key} in values.yaml"
            assert secret_values[key] == "", f"Hardcoded secret detected for {key} in values.yaml"
    else:
        for key in SECRET_ENV_KEYS:
            match = re.search(rf"^\s*{re.escape(key)}:\s*(.*)$", values_uncommented, re.MULTILINE)
            assert match is not None, f"Missing secret key placeholder {key} in values.yaml"
            raw_val = match.group(1).strip()
            assert raw_val in {'""', "''", ""}, f"Hardcoded secret detected for {key}: {raw_val!r}"

    forbidden_patterns = (
        re.compile(r"replace-with-", re.IGNORECASE),
        re.compile(r"changeme", re.IGNORECASE),
        re.compile(r"password123", re.IGNORECASE),
        re.compile(r"secret123", re.IGNORECASE),
        re.compile(r"\bsk_live_[A-Za-z0-9]+"),
        re.compile(r"\bghp_[A-Za-z0-9]+"),
        re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    )

    chart_files = [CHART_YAML, VALUES_YAML, *_all_template_files()]
    for path in chart_files:
        text = path.read_text(encoding="utf-8")
        for pattern in forbidden_patterns:
            assert not pattern.search(text), (
                f"Suspicious hardcoded secret pattern {pattern.pattern!r} found in {path.name}"
            )
