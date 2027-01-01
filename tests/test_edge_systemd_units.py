"""Pure-Python tests validating edge systemd watchdog service and health timer units."""

from __future__ import annotations

import configparser
import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
EDGE_DEPLOY_DIR = REPO_ROOT / "deploy" / "edge"
WATCHDOG_SERVICE_PATH = EDGE_DEPLOY_DIR / "smart-traffic-watchdog.service"
HEALTH_TIMER_PATH = EDGE_DEPLOY_DIR / "smart-traffic-edge-health.timer"

SECRET_PATTERNS = (
    re.compile(
        r"(?i)\b(password|passwd|secret|api[_-]?key|access[_-]?token|auth[_-]?token|private[_-]?key)\s*=\s*\S+"
    ),
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
    re.compile(r"(?i)\b(ghp_[A-Za-z0-9]{20,}|sk-[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16})\b"),
)


def _parse_unit(unit_path: Path) -> configparser.ConfigParser:
    """Parse a systemd unit file using stdlib configparser with strict mode."""
    assert unit_path.is_file(), f"Missing systemd unit file: {unit_path}"
    parser = configparser.ConfigParser(interpolation=None, strict=True)
    parser.optionxform = str  # preserve systemd PascalCase directive names
    with unit_path.open("r", encoding="utf-8") as fh:
        parser.read_file(fh)
    return parser


def test_watchdog_service_required_sections() -> None:
    cfg = _parse_unit(WATCHDOG_SERVICE_PATH)
    for section in ("Unit", "Service", "Install"):
        assert cfg.has_section(section), f"Missing [{section}] in {WATCHDOG_SERVICE_PATH.name}"


def test_watchdog_service_unit_directives() -> None:
    cfg = _parse_unit(WATCHDOG_SERVICE_PATH)
    unit = cfg["Unit"]
    assert unit.get("Description", "").strip(), "Unit Description must be non-empty"
    assert unit["After"] == "network-online.target"
    assert unit["Wants"] == "network-online.target"
    assert unit["StartLimitIntervalSec"] == "300"
    assert unit["StartLimitBurst"] == "5"


def test_watchdog_service_execution_and_watchdog_directives() -> None:
    cfg = _parse_unit(WATCHDOG_SERVICE_PATH)
    service = cfg["Service"]
    assert service["Type"] == "simple"
    assert service["Restart"] == "on-failure"
    assert service["RestartSec"] == "5"
    assert service["WatchdogSec"] == "30"
    assert int(service["WatchdogSec"]) > 0
    assert service["EnvironmentFile"] == "-/etc/smart-traffic/edge.env"
    assert service["ExecStart"] == "/opt/smart-traffic/venv/bin/python /opt/smart-traffic/main.py"


def test_watchdog_service_security_hardening() -> None:
    cfg = _parse_unit(WATCHDOG_SERVICE_PATH)
    service = cfg["Service"]
    assert service["NoNewPrivileges"] == "yes"
    assert service["PrivateTmp"] == "yes"
    assert service["ProtectSystem"] == "strict"
    assert service["ProtectHome"] == "yes"


def test_watchdog_service_resource_caps() -> None:
    cfg = _parse_unit(WATCHDOG_SERVICE_PATH)
    service = cfg["Service"]
    assert service["MemoryMax"] == "768M"
    assert service["CPUQuota"] == "150%"
    assert re.fullmatch(r"\d+[KMG]", service["MemoryMax"]) is not None
    assert re.fullmatch(r"\d+%", service["CPUQuota"]) is not None


def test_watchdog_service_install_section() -> None:
    cfg = _parse_unit(WATCHDOG_SERVICE_PATH)
    assert cfg["Install"]["WantedBy"] == "multi-user.target"


def test_health_timer_required_sections_and_directives() -> None:
    cfg = _parse_unit(HEALTH_TIMER_PATH)
    for section in ("Unit", "Timer", "Install"):
        assert cfg.has_section(section), f"Missing [{section}] in {HEALTH_TIMER_PATH.name}"

    assert cfg["Unit"].get("Description", "").strip(), "Timer Description must be non-empty"

    timer = cfg["Timer"]
    assert timer["OnBootSec"] == "2min"
    assert timer["OnUnitActiveSec"] == "5min"
    assert timer["Persistent"] == "true"

    assert cfg["Install"]["WantedBy"] == "timers.target"


@pytest.mark.parametrize(
    "unit_path",
    [WATCHDOG_SERVICE_PATH, HEALTH_TIMER_PATH],
    ids=["watchdog-service", "health-timer"],
)
def test_no_hardcoded_secrets_in_systemd_units(unit_path: Path) -> None:
    content = unit_path.read_text(encoding="utf-8")
    for pattern in SECRET_PATTERNS:
        match = pattern.search(content)
        assert match is None, f"Potential hardcoded secret found in {unit_path.name}: {match.group(0)!r}"

    cfg = _parse_unit(unit_path)
    if cfg.has_section("Service"):
        assert "Environment" not in cfg["Service"], (
            "Inline Environment= directives should be avoided; load runtime config via EnvironmentFile"
        )
