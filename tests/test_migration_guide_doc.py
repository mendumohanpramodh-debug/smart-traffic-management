"""Pure-Python stdlib pytest suite validating docs/MIGRATION_GUIDE.md."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
GUIDE_PATH = REPO_ROOT / "docs" / "MIGRATION_GUIDE.md"


@pytest.fixture(scope="module")
def guide_text() -> str:
    assert GUIDE_PATH.is_file(), f"Missing migration guide at {GUIDE_PATH}"
    content = GUIDE_PATH.read_text(encoding="utf-8")
    assert content.strip(), "docs/MIGRATION_GUIDE.md must not be empty"
    return content


def test_migration_guide_exists_and_has_title(guide_text: str) -> None:
    lines = [line.strip() for line in guide_text.splitlines() if line.strip()]
    assert lines, "Guide must contain non-empty lines"
    assert lines[0].startswith("# "), "Guide must start with a level-1 Markdown heading"
    assert "upgrade" in lines[0].lower() or "migration" in lines[0].lower()


@pytest.mark.parametrize(
    ("section_name", "pattern"),
    [
        ("Pre-Upgrade Checklist", r"^##\s+.*Pre-Upgrade Checklist"),
        (
            "Configuration & Environment Variable Migration",
            r"^##\s+.*Configuration\s*&\s*Environment Variable Migration",
        ),
        ("SQLite Schema Migration", r"^##\s+.*SQLite Schema Migration"),
        (
            "Docker Compose, systemd & Kubernetes Upgrade Procedures",
            r"^##\s+.*Docker Compose.*systemd.*Kubernetes.*Upgrade Procedures",
        ),
        ("Rollback Procedure", r"^##\s+.*Rollback Procedure"),
    ],
)
def test_required_sections_present(guide_text: str, section_name: str, pattern: str) -> None:
    assert re.search(pattern, guide_text, flags=re.IGNORECASE | re.MULTILINE), (
        f"Missing required section heading for {section_name!r}"
    )


def test_pre_upgrade_checklist_details(guide_text: str) -> None:
    lower = guide_text.lower()
    assert ".backup" in guide_text, "Pre-upgrade checklist must document online SQLite .backup"
    assert "pragma integrity_check" in lower, "Pre-upgrade checklist must include PRAGMA integrity_check"
    assert "load_config" in guide_text or "config compatibility" in lower, (
        "Pre-upgrade checklist must cover configuration compatibility verification"
    )
    assert "staging" in lower, "Pre-upgrade checklist must require staging validation"


def test_config_and_env_migration_details(guide_text: str) -> None:
    assert "config/system_config.json" in guide_text
    for env_var in (
        "TRAFFIC_CONFIG",
        "TRAFFIC_SECRET_KEY",
        "TRAFFIC_API_KEY",
        "TRAFFIC_DB_PATH",
        "TRAFFIC_ADMIN_PASSWORD",
        "TRAFFIC_COOKIE_SECURE",
    ):
        assert env_var in guide_text, f"Missing documentation for {env_var}"
    assert "secret rotation" in guide_text.lower()


def test_sqlite_schema_migration_details(guide_text: str) -> None:
    lower = guide_text.lower()
    assert "forward-only" in lower, "Must document forward-only migration policy"
    assert "pragma wal_checkpoint" in lower, "Must document WAL checkpoint before snapshot"
    assert "idempoten" in lower, "Must document idempotency verification"
    for table in (
        "violations",
        "signal_events",
        "lane_metrics",
        "audit_log",
        "users",
        "uploads",
        "sessions",
    ):
        assert table in guide_text, f"SQLite schema section should reference table {table!r}"


def test_upgrade_procedures_details(guide_text: str) -> None:
    lower = guide_text.lower()
    assert "docker compose" in lower
    assert "systemd" in lower
    assert "kubernetes" in lower
    assert "sigterm" in lower, "Upgrade procedures must cover graceful SIGTERM drain"
    assert "/healthz" in guide_text, "Upgrade procedures must verify /healthz"
    assert "/readyz" in guide_text, "Upgrade procedures must verify /readyz"
    assert "pinned" in lower, "Upgrade procedures must require pinned image tags"


def test_rollback_procedure_details(guide_text: str) -> None:
    lower = guide_text.lower()
    assert "rollback" in lower
    assert "previous" in lower and "tag" in lower
    assert "-wal" in guide_text and "-shm" in guide_text, (
        "Rollback must instruct removing stale SQLite -wal/-shm sidecar files"
    )
    assert "row count" in lower or "row_counts" in lower, (
        "Rollback must include verifying table row counts"
    )
    assert "audit_log" in guide_text, "Rollback must include verifying audit_log continuity"


def test_balanced_markdown_code_fences(guide_text: str) -> None:
    fence_lines = [
        line.strip()
        for line in guide_text.splitlines()
        if line.strip().startswith("```")
    ]
    assert fence_lines, "Guide should contain fenced code examples"
    assert len(fence_lines) % 2 == 0, (
        f"Unbalanced Markdown code fences: found {len(fence_lines)} fence markers"
    )

    in_fence = False
    for idx, line in enumerate(guide_text.splitlines(), start=1):
        stripped = line.strip()
        if stripped.startswith("```"):
            if not in_fence:
                in_fence = True
            else:
                assert stripped == "```", (
                    f"Closing fence on line {idx} should not specify a language: {stripped!r}"
                )
                in_fence = False
    assert not in_fence, "Unclosed Markdown code fence at end of file"


def test_no_hardcoded_secrets(guide_text: str) -> None:
    secret_patterns = [
        ("AWS access key", r"\bAKIA[0-9A-Z]{16}\b"),
        ("GitHub token", r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
        ("Private key block", r"-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----"),
        (
            "Hardcoded TRAFFIC_SECRET_KEY hex value",
            r"TRAFFIC_SECRET_KEY\s*=\s*['\"]?[0-9a-fA-F]{32,}['\"]?",
        ),
        (
            "Hardcoded TRAFFIC_API_KEY token value",
            r"TRAFFIC_API_KEY\s*=\s*['\"]?[A-Za-z0-9_-]{24,}['\"]?",
        ),
        (
            "Hardcoded TRAFFIC_ADMIN_PASSWORD literal",
            r"TRAFFIC_ADMIN_PASSWORD\s*=\s*['\"]?(?!\s*$)(?!<)[A-Za-z0-9!@#$%^&*_-]{8,}['\"]?",
        ),
    ]
    for label, pattern in secret_patterns:
        match = re.search(pattern, guide_text)
        assert match is None, f"Potential hardcoded secret ({label}) found: {match.group(0)!r}"
