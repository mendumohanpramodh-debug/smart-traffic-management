"""Pure-Python stdlib pytest suite validating docs/EXECUTIVE_OVERVIEW.md.

This suite intentionally avoids third-party vision/ML dependencies (no cv2,
PyYAML, torch, or YOLO weights) so it can run reliably in minimal CI or
documentation-only environments via ``pytest --noconftest``.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
DOC_PATH = REPO_ROOT / "docs" / "EXECUTIVE_OVERVIEW.md"
TEST_FILE = Path(__file__).resolve()

REQUIRED_SECTION_PATTERNS = {
    "Executive Summary": re.compile(r"^##\s+.*Executive Summary", re.MULTILINE | re.IGNORECASE),
    "Architecture": re.compile(r"^##\s+.*Architecture", re.MULTILINE | re.IGNORECASE),
    "Differentiators": re.compile(r"^##\s+.*Differentiators", re.MULTILINE | re.IGNORECASE),
    "ROI / TCO": re.compile(r"^##\s+.*(?:ROI|TCO|Total Cost of Ownership)", re.MULTILINE | re.IGNORECASE),
    "Enterprise Readiness": re.compile(r"^##\s+.*Enterprise Readiness", re.MULTILINE | re.IGNORECASE),
}

REQUIRED_ARCHITECTURE_TERMS = (
    "core/",
    "detection/",
    "signal_control/",
    "dashboard/",
    "SQLite",
    "WAL",
    "RTSP",
    "MP4",
    "WCAG 2.2 AA",
    "Content-Security-Policy",
    "OWASP",
)

SECRET_PATTERNS = (
    ("AWS Access Key ID", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("GitHub Personal Access Token", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b")),
    ("Private Key Header", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("OpenAI / Stripe Style Secret Key", re.compile(r"\b(?:sk-[A-Za-z0-9]{20,}|sk_live_[A-Za-z0-9]{16,})\b")),
    (
        "Hardcoded Credential Assignment",
        re.compile(
            r"(?i)\b(?:TRAFFIC_SECRET_KEY|TRAFFIC_API_KEY|TRAFFIC_ADMIN_PASSWORD)\s*=\s*['\"]?[A-Za-z0-9_\-!@#$%^&*]{12,}['\"]?"
        ),
    ),
)

LOCAL_PATH_PATTERNS = (
    ("macOS Home Path", re.compile(r"/Users/[A-Za-z0-9._-]+/")),
    ("Linux Home Path", re.compile(r"/home/[A-Za-z0-9._-]+/")),
    ("Windows User Path", re.compile(r"[A-Za-z]:\\Users\\")),
    ("macOS Temp Path", re.compile(r"/var/folders/")),
    ("File URI", re.compile(r"file:///")),
)

FORBIDDEN_IMPORTS = {"cv2", "yaml", "ultralytics", "torch", "numpy"}


@pytest.fixture(scope="module")
def doc_text() -> str:
    assert DOC_PATH.is_file(), f"Missing executive overview document: {DOC_PATH}"
    return DOC_PATH.read_text(encoding="utf-8")


def test_executive_overview_exists_and_is_substantial(doc_text: str) -> None:
    lines = [line for line in doc_text.splitlines() if line.strip()]
    assert len(doc_text) >= 4000, f"Document too short ({len(doc_text)} chars); expected substantial whitepaper."
    assert len(lines) >= 80, f"Document has too few non-empty lines ({len(lines)})."
    assert doc_text.startswith("# "), "Document must begin with a level-1 Markdown title."


@pytest.mark.parametrize("section_name,pattern", list(REQUIRED_SECTION_PATTERNS.items()))
def test_required_sections_present(doc_text: str, section_name: str, pattern: re.Pattern[str]) -> None:
    assert pattern.search(doc_text), f"Required section heading missing: {section_name}"


def test_architecture_and_differentiator_grounding(doc_text: str) -> None:
    missing = [term for term in REQUIRED_ARCHITECTURE_TERMS if term.lower() not in doc_text.lower()]
    assert not missing, f"Executive overview is missing expected architecture/differentiator terms: {missing}"


def test_three_year_tco_table_present(doc_text: str) -> None:
    assert re.search(r"3-Year", doc_text, re.IGNORECASE), "Expected 3-Year TCO breakdown reference."
    table_sep_lines = re.findall(r"^\|\s*:?---+:?\s*\|", doc_text, re.MULTILINE)
    assert len(table_sep_lines) >= 2, "Expected Markdown tables for architecture and 3-year TCO breakdown."


def test_balanced_fenced_code_blocks(doc_text: str) -> None:
    fence_lines = [
        line.strip()
        for line in doc_text.splitlines()
        if line.strip().startswith("```")
    ]
    assert len(fence_lines) >= 2, "Expected at least one fenced code block (e.g., architecture diagram)."
    assert len(fence_lines) % 2 == 0, f"Unbalanced fenced code blocks: found {len(fence_lines)} fence markers."

    in_fence = False
    for idx, line in enumerate(doc_text.splitlines(), start=1):
        stripped = line.strip()
        if stripped.startswith("```"):
            if not in_fence:
                in_fence = True
            else:
                assert stripped == "```", f"Closing code fence on line {idx} should not specify a language tag: {stripped!r}"
                in_fence = False
    assert not in_fence, "Fenced code block was not closed before end of file."


def test_no_hardcoded_secrets(doc_text: str) -> None:
    findings: list[str] = []
    for label, pattern in SECRET_PATTERNS:
        match = pattern.search(doc_text)
        if match:
            findings.append(f"{label}: {match.group(0)!r}")
    assert not findings, f"Potential hardcoded secrets detected in {DOC_PATH.name}: {findings}"


def test_no_local_machine_paths(doc_text: str) -> None:
    findings: list[str] = []
    for label, pattern in LOCAL_PATH_PATTERNS:
        match = pattern.search(doc_text)
        if match:
            findings.append(f"{label}: {match.group(0)!r}")
    assert not findings, f"Local machine path detected in {DOC_PATH.name}: {findings}"


def test_suite_uses_no_heavy_ml_or_vision_dependencies() -> None:
    tree = ast.parse(TEST_FILE.read_text(encoding="utf-8"), filename=str(TEST_FILE))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    overlap = sorted(imported & FORBIDDEN_IMPORTS)
    assert not overlap, f"Test suite must remain pure stdlib + pytest; found forbidden imports: {overlap}"
