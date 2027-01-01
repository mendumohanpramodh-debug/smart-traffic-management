"""Pure-Python stdlib verification suite for edge deployment docs & Compose config.

Intentionally avoids third-party dependencies (no PyYAML, no cv2, no YOLO weights)
so it can run cleanly in minimal CI or edge environments via:
    pytest --noconftest tests/test_edge_deployment_config.py -v
"""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
EDGE_DOC = REPO_ROOT / "docs" / "EDGE_DEPLOYMENT.md"
EDGE_COMPOSE = REPO_ROOT / "deploy" / "edge" / "docker-compose.edge.yml"


def _read_text(path: Path) -> str:
    assert path.is_file(), f"Expected file does not exist: {path}"
    content = path.read_text(encoding="utf-8")
    assert content.strip(), f"Expected non-empty file: {path}"
    return content


# ---------------------------------------------------------------------------
# docs/EDGE_DEPLOYMENT.md checks
# ---------------------------------------------------------------------------


def test_edge_doc_covers_target_hardware_platforms() -> None:
    text = _read_text(EDGE_DOC)
    lower = text.lower()

    assert "raspberry pi 5" in lower, "Edge guide must cover Raspberry Pi 5"
    assert "jetson orin nano" in lower, "Edge guide must cover NVIDIA Jetson Orin Nano"
    assert "n100" in lower, "Edge guide must cover Intel N100 mini-PCs"


def test_edge_doc_includes_hardware_sizing_table() -> None:
    text = _read_text(EDGE_DOC)
    # Markdown table header separator must be present
    assert re.search(r"^\|\s*---", text, re.MULTILINE), "Expected Markdown sizing table"
    for term in ("CPU", "RAM", "Storage", "FPS"):
        assert term.lower() in text.lower(), f"Hardware sizing table should mention {term}"


def test_edge_doc_references_edge_compose_file() -> None:
    text = _read_text(EDGE_DOC)
    assert "deploy/edge/docker-compose.edge.yml" in text
    assert "docker compose" in text.lower()


def test_edge_doc_covers_storage_and_sd_card_wear_mitigation() -> None:
    text = _read_text(EDGE_DOC)
    lower = text.lower()

    assert "sd" in lower and "wear" in lower, "Must cover SD-card wear mitigation"
    assert "tmpfs" in lower, "Must cover tmpfs for transient frames"
    assert "sqlite" in lower and "wal" in lower, "Must cover SQLite WAL tuning"
    assert "retention" in lower, "Must cover snapshot/output retention"


def test_edge_doc_covers_rtsp_thermal_and_air_gapped_operation() -> None:
    text = _read_text(EDGE_DOC)
    lower = text.lower()

    assert "rtsp" in lower, "Must cover RTSP camera network tuning"
    assert "thermal" in lower, "Must cover thermal management"
    assert "air-gapped" in lower or "offline" in lower, (
        "Must cover offline / air-gapped operation"
    )


# ---------------------------------------------------------------------------
# deploy/edge/docker-compose.edge.yml checks
# ---------------------------------------------------------------------------


def test_edge_compose_has_zero_tabs_and_valid_indentation() -> None:
    text = _read_text(EDGE_COMPOSE)
    assert "\t" not in text, "YAML file must not contain tab characters"

    for lineno, line in enumerate(text.splitlines(), start=1):
        stripped = line.lstrip(" ")
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(line) - len(stripped)
        assert indent % 2 == 0, f"Line {lineno} has odd indentation ({indent} spaces)"


def test_edge_compose_defines_service_and_restart_policy() -> None:
    text = _read_text(EDGE_COMPOSE)
    assert re.search(r"^services:\s*$", text, re.MULTILINE)
    assert re.search(r"^  smart-traffic-edge:\s*$", text, re.MULTILINE)
    assert re.search(r"^\s+restart:\s+unless-stopped\s*$", text, re.MULTILINE)


def test_edge_compose_hardening_and_tmpfs_mounts() -> None:
    text = _read_text(EDGE_COMPOSE)

    assert re.search(r"^\s+read_only:\s+true\s*$", text, re.MULTILINE)
    assert re.search(r"^\s+-\s+no-new-privileges:true\s*$", text, re.MULTILINE)
    assert re.search(r"^\s+cap_drop:\s*$", text, re.MULTILINE)
    assert re.search(r"^\s+-\s+ALL\s*$", text, re.MULTILINE)

    user_match = re.search(r'^\s+user:\s+["\']?([^"\'\s]+)["\']?\s*$', text, re.MULTILINE)
    assert user_match is not None, "Non-root user must be configured"
    user_val = user_match.group(1)
    assert user_val not in {"0", "0:0", "root", "root:root"}, (
        f"Container must not run as root (got user={user_val!r})"
    )

    assert re.search(r"^\s+tmpfs:\s*$", text, re.MULTILINE)
    assert re.search(r"^\s+-\s+/tmp(?::|\s*$)", text, re.MULTILINE)
    assert re.search(r"^\s+-\s+/var/tmp(?::|\s*$)", text, re.MULTILINE)


def test_edge_compose_resource_limits() -> None:
    text = _read_text(EDGE_COMPOSE)

    assert re.search(r'^\s+memory:\s+["\']?768M["\']?\s*$', text, re.MULTILINE), (
        "Memory limit must be set to 768M"
    )
    assert re.search(r'^\s+cpus:\s+["\']?1\.5["\']?\s*$', text, re.MULTILINE), (
        "CPU limit must be set to 1.5"
    )


def test_edge_compose_healthcheck_and_log_rotation() -> None:
    text = _read_text(EDGE_COMPOSE)

    assert re.search(r"^\s+healthcheck:\s*$", text, re.MULTILINE)
    assert "/health" in text, "Healthcheck must target the /health* endpoint"

    assert re.search(r'^\s+driver:\s+["\']?json-file["\']?\s*$', text, re.MULTILINE)
    assert re.search(r'^\s+max-size:\s+["\']10m["\']\s*$', text, re.MULTILINE)
    assert re.search(r'^\s+max-file:\s+["\']3["\']\s*$', text, re.MULTILINE)


def test_edge_compose_has_zero_hardcoded_secrets() -> None:
    text = _read_text(EDGE_COMPOSE)

    secret_keys = (
        "TRAFFIC_SECRET_KEY",
        "TRAFFIC_API_KEY",
        "TRAFFIC_ADMIN_PASSWORD",
    )
    for key in secret_keys:
        match = re.search(rf'^\s+{key}:\s*(.+)$', text, re.MULTILINE)
        assert match is not None, f"Expected env var placeholder for {key}"
        raw_val = match.group(1).strip().strip('"').strip("'")
        assert raw_val.startswith("${") and raw_val.endswith("}"), (
            f"{key} must use an environment placeholder (${{...}}), got: {raw_val!r}"
        )
        # Ensure placeholder does not provide a non-empty hardcoded default secret
        if ":-" in raw_val:
            default_part = raw_val.split(":-", 1)[1][:-1]
            assert default_part == "", (
                f"{key} must not have a hardcoded default secret, got: {default_part!r}"
            )

    forbidden_literals = (
        "changeme",
        "password123",
        "replace-with-64-hex-characters",
        "supersecret",
    )
    lower = text.lower()
    for literal in forbidden_literals:
        assert literal not in lower, f"Found forbidden hardcoded secret literal: {literal}"
