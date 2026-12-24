"""Pure-Python validation suite for the Grafana SRE Operations dashboard JSON."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
DASHBOARD_PATH = REPO_ROOT / "deploy" / "monitoring" / "grafana-sre-dashboard.json"

REQUIRED_TOP_LEVEL_FIELDS = ("title", "uid", "schemaVersion", "panels", "templating")

EXPECTED_PANELS: list[tuple[str, str]] = [
    ("API Availability (SLO 99.9%)", "stat"),
    ("HTTP Request Rate & 5xx Error Rate", "timeseries"),
    ("API Latency (p50 / p95 / p99)", "timeseries"),
    ("CV Pipeline Effective FPS & Frame Drops", "timeseries"),
    ("SQLite Query Latency & WAL Checkpoint", "timeseries"),
    ("Signal Overrides & Emergency Preemptions", "timeseries"),
    ("Process Memory (RSS) & Open File Descriptors", "timeseries"),
]

SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?i)\b(?:password|passwd|pwd)\s*[:=]\s*['\"]?[^\s'\",}]+"),
    re.compile(r"(?i)\b(?:api[_-]?key|secret[_-]?key|access[_-]?token|auth[_-]?token)\s*[:=]\s*['\"]?[^\s'\",}]+"),
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._\-]{8,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
    re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"),
    re.compile(r"(?i)://[^/\s:@]+:[^/\s@]+@"),
)

EXTERNAL_IMAGE_URL_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"https?://", re.IGNORECASE),
    re.compile(r"data:image/", re.IGNORECASE),
)


def _reject_nan(token: str) -> Any:
    raise ValueError(f"Non-standard JSON constant not allowed: {token}")


@pytest.fixture(scope="module")
def raw_dashboard_text() -> str:
    assert DASHBOARD_PATH.is_file(), f"Missing dashboard file: {DASHBOARD_PATH}"
    return DASHBOARD_PATH.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def dashboard(raw_dashboard_text: str) -> dict[str, Any]:
    parsed = json.loads(raw_dashboard_text, parse_constant=_reject_nan)
    assert isinstance(parsed, dict), "Dashboard root must be a JSON object"
    return parsed


def test_strict_json_and_required_top_level_fields(dashboard: dict[str, Any]) -> None:
    for field in REQUIRED_TOP_LEVEL_FIELDS:
        assert field in dashboard, f"Missing required Grafana field: {field}"

    assert dashboard["schemaVersion"] == 38
    assert dashboard["uid"] == "smart-traffic-sre-ops"
    assert dashboard["title"] == "Smart Traffic Management — SRE Operations"
    assert isinstance(dashboard["panels"], list) and len(dashboard["panels"]) > 0
    assert isinstance(dashboard["templating"], dict)


def test_templating_variables(dashboard: dict[str, Any]) -> None:
    templating_list = dashboard["templating"].get("list")
    assert isinstance(templating_list, list), "templating.list must be a list"

    by_name = {var.get("name"): var for var in templating_list if isinstance(var, dict)}
    assert "datasource" in by_name, "Missing required 'datasource' template variable"
    assert "intersection" in by_name, "Missing required 'intersection' template variable"

    ds_var = by_name["datasource"]
    assert ds_var.get("type") == "datasource"
    assert ds_var.get("query") == "prometheus"

    intersection_var = by_name["intersection"]
    assert intersection_var.get("type") in {"query", "custom", "textbox"}
    assert intersection_var.get("includeAll") is True, (
        "'intersection' filter should be optional (includeAll=true)"
    )


def test_required_sre_panels_present(dashboard: dict[str, Any]) -> None:
    panels = dashboard["panels"]
    assert len(panels) >= len(EXPECTED_PANELS)

    panels_by_title = {p.get("title"): p for p in panels if isinstance(p, dict)}
    for expected_title, expected_type in EXPECTED_PANELS:
        assert expected_title in panels_by_title, f"Missing SRE panel: {expected_title}"
        assert panels_by_title[expected_title].get("type") == expected_type, (
            f"Panel {expected_title!r} expected type {expected_type!r}, "
            f"got {panels_by_title[expected_title].get('type')!r}"
        )


def test_unique_numeric_panel_ids(dashboard: dict[str, Any]) -> None:
    seen_ids: set[int] = set()
    for panel in dashboard["panels"]:
        panel_id = panel.get("id")
        assert isinstance(panel_id, int) and not isinstance(panel_id, bool), (
            f"Panel {panel.get('title')!r} must have an integer id, got {panel_id!r}"
        )
        assert panel_id > 0, f"Panel id must be positive, got {panel_id}"
        assert panel_id not in seen_ids, f"Duplicate panel id found: {panel_id}"
        seen_ids.add(panel_id)


def _rectangles_overlap(a: dict[str, int], b: dict[str, int]) -> bool:
    return (
        a["x"] < b["x"] + b["w"]
        and a["x"] + a["w"] > b["x"]
        and a["y"] < b["y"] + b["h"]
        and a["y"] + a["h"] > b["y"]
    )


def test_gridpos_valid_and_non_overlapping(dashboard: dict[str, Any]) -> None:
    grid_positions: list[tuple[str, dict[str, int]]] = []
    for panel in dashboard["panels"]:
        title = str(panel.get("title", panel.get("id")))
        grid_pos = panel.get("gridPos")
        assert isinstance(grid_pos, dict), f"Panel {title!r} missing gridPos object"

        for key in ("x", "y", "w", "h"):
            val = grid_pos.get(key)
            assert isinstance(val, int) and not isinstance(val, bool), (
                f"Panel {title!r} gridPos.{key} must be int, got {val!r}"
            )

        assert grid_pos["x"] >= 0, f"Panel {title!r} has negative x: {grid_pos['x']}"
        assert grid_pos["y"] >= 0, f"Panel {title!r} has negative y: {grid_pos['y']}"
        assert 0 < grid_pos["w"] <= 24, f"Panel {title!r} has invalid width: {grid_pos['w']}"
        assert grid_pos["h"] > 0, f"Panel {title!r} has non-positive height: {grid_pos['h']}"
        assert grid_pos["x"] + grid_pos["w"] <= 24, (
            f"Panel {title!r} exceeds 24-column grid: x={grid_pos['x']}, w={grid_pos['w']}"
        )
        grid_positions.append((title, grid_pos))

    for i, (title_a, pos_a) in enumerate(grid_positions):
        for title_b, pos_b in grid_positions[i + 1 :]:
            assert not _rectangles_overlap(pos_a, pos_b), (
                f"Overlapping panels detected: {title_a!r} ({pos_a}) overlaps {title_b!r} ({pos_b})"
            )


def test_prometheus_targets_have_non_empty_expr(dashboard: dict[str, Any]) -> None:
    for panel in dashboard["panels"]:
        title = str(panel.get("title", panel.get("id")))
        panel_ds = panel.get("datasource")
        assert isinstance(panel_ds, dict), f"Panel {title!r} missing datasource object"
        assert panel_ds.get("type") == "prometheus", (
            f"Panel {title!r} must use prometheus datasource"
        )
        assert panel_ds.get("uid") == "${datasource}", (
            f"Panel {title!r} must bind datasource uid to '${{datasource}}'"
        )

        targets = panel.get("targets")
        assert isinstance(targets, list) and len(targets) > 0, (
            f"Panel {title!r} must define at least one Prometheus target"
        )

        ref_ids: set[str] = set()
        for target in targets:
            assert isinstance(target, dict), f"Panel {title!r} has non-dict target"
            expr = target.get("expr")
            assert isinstance(expr, str) and expr.strip(), (
                f"Panel {title!r} target {target.get('refId')!r} must have non-empty expr"
            )
            ref_id = target.get("refId")
            assert isinstance(ref_id, str) and ref_id.strip(), (
                f"Panel {title!r} target missing refId"
            )
            assert ref_id not in ref_ids, (
                f"Panel {title!r} has duplicate target refId {ref_id!r}"
            )
            ref_ids.add(ref_id)

            target_ds = target.get("datasource")
            if target_ds is not None:
                assert isinstance(target_ds, dict)
                assert target_ds.get("type") == "prometheus"
                assert target_ds.get("uid") == "${datasource}"


def test_no_hardcoded_secrets_or_external_image_urls(raw_dashboard_text: str) -> None:
    for pattern in SECRET_PATTERNS:
        match = pattern.search(raw_dashboard_text)
        assert match is None, f"Potential hardcoded secret detected: {match.group(0)!r}"

    for pattern in EXTERNAL_IMAGE_URL_PATTERNS:
        match = pattern.search(raw_dashboard_text)
        assert match is None, f"External or embedded URL not allowed: {match.group(0)!r}"
