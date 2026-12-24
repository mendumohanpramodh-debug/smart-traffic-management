"""Pure-Python stdlib verification suite for docs/API_COOKBOOK.md."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
COOKBOOK_PATH = REPO_ROOT / "docs" / "API_COOKBOOK.md"
DASHBOARD_APP_PATH = REPO_ROOT / "dashboard" / "app.py"


def _read_cookbook() -> str:
    assert COOKBOOK_PATH.is_file(), f"Missing cookbook file: {COOKBOOK_PATH}"
    return COOKBOOK_PATH.read_text(encoding="utf-8")


def test_cookbook_exists_and_is_nonempty() -> None:
    text = _read_cookbook()
    assert len(text.strip()) > 500, "docs/API_COOKBOOK.md should contain substantive recipes"


@pytest.mark.parametrize(
    "endpoint",
    [
        "/healthz",
        "/readyz",
        "/metrics",
        "/api/status",
        "/api/stats",
        "/api/violations",
        "/api/signals",
        "/api/override",
        "/api/override/clear",
        "/upload",
        "/api/jobs/<job_id>",
    ],
)
def test_core_verified_endpoints_documented_and_present_in_app(endpoint: str) -> None:
    cookbook = _read_cookbook()
    app_source = DASHBOARD_APP_PATH.read_text(encoding="utf-8")

    assert endpoint in cookbook, f"Endpoint {endpoint!r} missing from docs/API_COOKBOOK.md"
    assert f'"{endpoint}"' in app_source or f"'{endpoint}'" in app_source, (
        f"Endpoint {endpoint!r} not found in dashboard/app.py"
    )


def test_compact_mode_and_auth_recipes_documented() -> None:
    cookbook = _read_cookbook()
    for token in (
        "?compact=1",
        "X-API-Key",
        "X-CSRF-Token",
        "REPLACE_WITH_API_KEY",
        "curl",
        "urllib",
        "requests",
    ):
        assert token in cookbook, f"Expected cookbook token {token!r} not found"


def test_markdown_code_fences_are_balanced() -> None:
    cookbook = _read_cookbook()
    fence_lines = [
        line for line in cookbook.splitlines() if line.lstrip().startswith("```")
    ]
    assert len(fence_lines) > 0, "Cookbook must include fenced code snippets"
    assert len(fence_lines) % 2 == 0, (
        f"Unbalanced Markdown code fences: found {len(fence_lines)} fence lines"
    )


def test_no_real_secrets_or_hardcoded_local_paths() -> None:
    cookbook = _read_cookbook()

    secret_patterns = [
        r"\bghp_[A-Za-z0-9]{20,}\b",
        r"\bgho_[A-Za-z0-9]{20,}\b",
        r"\bsk-[A-Za-z0-9]{20,}\b",
        r"\bAKIA[0-9A-Z]{16}\b",
        r"\bAIza[0-9A-Za-z\-_]{35}\b",
        r"-----BEGIN [A-Z ]*PRIVATE KEY-----",
    ]
    for pattern in secret_patterns:
        assert not re.search(pattern, cookbook), (
            f"Potential real secret matched pattern {pattern!r}"
        )

    local_path_patterns = [
        r"/Users/[A-Za-z0-9._-]+",
        r"/home/[A-Za-z0-9._-]+",
        r"[A-Za-z]:\\Users\\",
        r"/app/smart-traffic-management",
    ]
    for pattern in local_path_patterns:
        assert not re.search(pattern, cookbook), (
            f"Hardcoded local path matched pattern {pattern!r}"
        )
