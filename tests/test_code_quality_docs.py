"""Pure-Python stdlib verification suite for docs/CODE_QUALITY_STANDARDS.md.

Runs cleanly under ``pytest --noconftest`` with no OpenCV (``cv2``), PyYAML,
or YOLO model weight dependencies.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
DOC_PATH = REPO_ROOT / "docs" / "CODE_QUALITY_STANDARDS.md"


@pytest.fixture(scope="module")
def doc_text() -> str:
    assert DOC_PATH.is_file(), f"Missing required handbook: {DOC_PATH}"
    return DOC_PATH.read_text(encoding="utf-8")


def test_handbook_exists_and_is_non_empty(doc_text: str) -> None:
    assert DOC_PATH.exists()
    assert len(doc_text.strip()) >= 1500, "Handbook appears unexpectedly short"


@pytest.mark.parametrize(
    ("section_name", "heading_pattern"),
    [
        ("Architecture", r"^##\s+.*Architecture.*Layer Boundaries"),
        ("Typing", r"^##\s+.*Typing.*Static Analysis"),
        ("Blueprint", r"^##\s+.*Blueprint.*Modularization"),
        ("Security/CSP", r"^##\s+.*Security.*CSP.*Secrets"),
        ("Testing", r"^##\s+.*Testing.*Determinism"),
        ("PR Review Checklist", r"^##\s+.*PR Review Checklist"),
    ],
)
def test_required_sections_present(
    doc_text: str, section_name: str, heading_pattern: str
) -> None:
    assert re.search(heading_pattern, doc_text, flags=re.MULTILINE | re.IGNORECASE), (
        f"Missing required section heading for {section_name!r} "
        f"(expected pattern: {heading_pattern})"
    )


@pytest.mark.parametrize(
    "required_token",
    [
        "core/",
        "signal_control/",
        "detection/",
        "dashboard/",
        "scripts/",
        "sdk/",
        "from __future__ import annotations",
        "mypy.ini",
        "dataclass",
        "RFC 7807",
        "Content-Security-Policy",
        ".env.example",
        "innerHTML",
        "pytest --noconftest",
        "compileall",
    ],
)
def test_required_engineering_topics_covered(
    doc_text: str, required_token: str
) -> None:
    assert required_token in doc_text, (
        f"Expected handbook to document {required_token!r}"
    )


def test_fenced_code_blocks_are_balanced(doc_text: str) -> None:
    open_fence: str | None = None
    open_line = 0

    for line_no, raw_line in enumerate(doc_text.splitlines(), start=1):
        stripped = raw_line.strip()
        match = re.match(r"^(`{3,}|~{3,})", stripped)
        if not match:
            continue
        marker = match.group(1)
        fence_char = marker[0]
        if open_fence is None:
            open_fence = marker
            open_line = line_no
        else:
            # Closing fence must use the same character, be at least as long,
            # and have no trailing info string.
            if (
                fence_char == open_fence[0]
                and len(marker) >= len(open_fence)
                and stripped == marker
            ):
                open_fence = None
                open_line = 0

    assert open_fence is None, (
        f"Unclosed fenced code block starting at line {open_line} ({open_fence!r})"
    )


@pytest.mark.parametrize(
    ("label", "pattern"),
    [
        ("AWS access key", r"\bAKIA[0-9A-Z]{16}\b"),
        ("GitHub personal access token", r"\bgh[pousr]_[A-Za-z0-9_]{20,}\b"),
        ("OpenAI-style secret key", r"\bsk-[A-Za-z0-9]{20,}\b"),
        ("PEM private key header", r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
        ("JWT token", r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"),
        ("macOS user home path", r"(?<![A-Za-z0-9_])/Users/[A-Za-z0-9._-]+"),
        ("Linux user home path", r"(?<![A-Za-z0-9_])/home/[A-Za-z0-9._-]+"),
        ("Windows user profile path", r"[A-Za-z]:\\Users\\[A-Za-z0-9._-]+"),
    ],
)
def test_no_hardcoded_secrets_or_developer_paths(
    doc_text: str, label: str, pattern: str
) -> None:
    match = re.search(pattern, doc_text)
    assert match is None, f"Found forbidden {label} in handbook: {match.group(0)!r}"


def test_suite_uses_pure_stdlib_imports_only() -> None:
    tree = ast.parse(Path(__file__).read_text(encoding="utf-8"))
    forbidden = {"cv2", "yaml", "torch", "ultralytics", "numpy"}
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    overlap = imported & forbidden
    assert not overlap, f"Forbidden non-stdlib imports detected: {sorted(overlap)}"
