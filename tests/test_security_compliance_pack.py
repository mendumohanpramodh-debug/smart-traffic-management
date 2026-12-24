"""Pure-Python stdlib verification suite for docs/SECURITY_COMPLIANCE_PACK.md.

Validates existence, compliance framework coverage, structured Markdown control
mapping matrix integrity, balanced fenced code blocks, codebase grounding, and
absence of hardcoded secrets or local developer paths.

Intentionally uses only the Python standard library and pytest (no cv2, PyYAML,
Flask, or YOLO weights required).
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
DOC_PATH = REPO_ROOT / "docs" / "SECURITY_COMPLIANCE_PACK.md"


@pytest.fixture(scope="module")
def doc_text() -> str:
    assert DOC_PATH.is_file(), f"Missing compliance pack: {DOC_PATH}"
    return DOC_PATH.read_text(encoding="utf-8")


def test_security_compliance_pack_exists_and_nonempty(doc_text: str) -> None:
    assert DOC_PATH.is_file()
    assert len(doc_text.strip()) >= 2000, "Compliance pack is unexpectedly short"


@pytest.mark.parametrize(
    "framework_pattern",
    [
        r"\bCAIQ\b",
        r"\bSOC\s*2\b",
        r"\bISO(?:/IEC)?\s*27001\b",
        r"\bOWASP\s+ASVS\b",
        r"\bGDPR\b",
    ],
)
def test_required_compliance_frameworks_covered(doc_text: str, framework_pattern: str) -> None:
    assert re.search(framework_pattern, doc_text, re.IGNORECASE), (
        f"Compliance pack must cover framework matching {framework_pattern!r}"
    )


@pytest.mark.parametrize(
    "section_pattern",
    [
        r"^##\s+.*Security Architecture Summary",
        r"^##\s+.*Control Mapping Matrix",
        r"^##\s+.*Data Classification\s*&\s*Privacy Controls",
        r"^##\s+.*Vulnerability Management\s*&\s*Incident Response SLA",
        r"^##\s+.*Enterprise Procurement FAQ",
    ],
)
def test_required_sections_present(doc_text: str, section_pattern: str) -> None:
    assert re.search(section_pattern, doc_text, re.MULTILINE | re.IGNORECASE), (
        f"Missing required section heading matching {section_pattern!r}"
    )


@pytest.mark.parametrize(
    "control_pattern",
    [
        r"pbkdf2:sha256:600000",
        r"SHA-256",
        r"CSRF",
        r"Content-Security-Policy",
        r"non-root|UID\s*`?10001`?",
        r"parameterized\s+SQL|placeholder",
        r"audit_log",
        r"SBOM|CycloneDX|SPDX",
        r"air-gapped",
    ],
)
def test_grounded_codebase_controls_referenced(doc_text: str, control_pattern: str) -> None:
    assert re.search(control_pattern, doc_text, re.IGNORECASE), (
        f"Expected concrete codebase control matching {control_pattern!r}"
    )


def test_referenced_repo_files_exist(doc_text: str) -> None:
    referenced = [
        "core/security.py",
        "core/db.py",
        "core/config.py",
        "dashboard/app.py",
        "Dockerfile",
        "docker-compose.yml",
        "scripts/download_models.py",
        ".github/workflows/sbom.yml",
        "docs/DEPLOYMENT.md",
    ]
    for rel_path in referenced:
        assert rel_path in doc_text, f"Expected repository file {rel_path!r} to be cited"
        assert (REPO_ROOT / rel_path).is_file(), f"Cited repository file {rel_path!r} does not exist"


def test_markdown_control_mapping_matrix_is_structured(doc_text: str) -> None:
    match = re.search(
        r"^##\s+.*Control Mapping Matrix.*?(?=^##\s+|\Z)",
        doc_text,
        re.MULTILINE | re.DOTALL | re.IGNORECASE,
    )
    assert match is not None, "Control Mapping Matrix section not found"
    section = match.group(0)

    table_lines = [line.strip() for line in section.splitlines() if line.strip().startswith("|")]
    assert len(table_lines) >= 12, (
        f"Expected at least 10 data rows plus header/separator in Control Mapping Matrix, found {len(table_lines)} lines"
    )

    header_cells = [c.strip() for c in table_lines[0].strip("|").split("|")]
    separator_cells = [c.strip() for c in table_lines[1].strip("|").split("|")]

    assert len(header_cells) >= 6, f"Expected at least 6 columns in Control Mapping Matrix, got {len(header_cells)}"
    assert len(separator_cells) == len(header_cells), "Separator column count does not match header column count"
    assert all(re.fullmatch(r":?-{3,}:?", cell) for cell in separator_cells), (
        f"Malformed Markdown table separator row: {table_lines[1]}"
    )

    header_joined = " ".join(header_cells).lower()
    for required_col in ("soc 2", "iso 27001", "owasp", "gdpr"):
        assert required_col in header_joined, f"Control Mapping Matrix header missing {required_col!r}"

    for idx, row in enumerate(table_lines[2:], start=1):
        cells = [c.strip() for c in row.strip("|").split("|")]
        assert len(cells) == len(header_cells), (
            f"Row {idx} has {len(cells)} columns, expected {len(header_cells)}: {row}"
        )
        assert all(cells), f"Row {idx} contains an empty cell: {row}"


def test_fenced_code_blocks_are_balanced(doc_text: str) -> None:
    open_fence: str | None = None
    for line_no, raw_line in enumerate(doc_text.splitlines(), start=1):
        stripped = raw_line.lstrip()
        if stripped.startswith("```"):
            if open_fence is None:
                open_fence = f"line {line_no}"
            else:
                open_fence = None
    assert open_fence is None, f"Unclosed fenced code block opened at {open_fence}"


@pytest.mark.parametrize(
    ("label", "pattern"),
    [
        ("AWS access key", r"\bAKIA[0-9A-Z]{16}\b"),
        ("GitHub personal access token", r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
        ("Private key PEM header", r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
        ("Generic API secret token", r"\bsk-[A-Za-z0-9]{20,}\b"),
        ("Slack token", r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"),
        ("Hardcoded secret assignment", r"TRAFFIC_(?:SECRET_KEY|API_KEY|ADMIN_PASSWORD)\s*=\s*['\"]?[A-Za-z0-9+/=_-]{16,}"),
    ],
)
def test_no_hardcoded_secrets(doc_text: str, label: str, pattern: str) -> None:
    match = re.search(pattern, doc_text)
    assert match is None, f"Detected potential hardcoded {label}: {match.group(0)!r}"


@pytest.mark.parametrize(
    ("label", "pattern"),
    [
        ("macOS user home path", r"/Users/[A-Za-z0-9._-]+"),
        ("Linux user home path", r"/home/[A-Za-z0-9._-]+"),
        ("Windows user home path", r"[A-Za-z]:\\Users\\[A-Za-z0-9._-]+"),
        ("Sandbox scratch path", r"/tmp/stitch\b"),
    ],
)
def test_no_local_developer_paths(doc_text: str, label: str, pattern: str) -> None:
    match = re.search(pattern, doc_text)
    assert match is None, f"Detected {label} in compliance documentation: {match.group(0)!r}"
