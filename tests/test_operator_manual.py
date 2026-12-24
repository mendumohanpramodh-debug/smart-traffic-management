"""Pure-Python stdlib validation suite for docs/OPERATOR_MANUAL.md.

Runs without cv2, PyYAML, YOLO weights, or Flask/conftest dependencies:
    pytest --noconftest tests/test_operator_manual.py -v
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MANUAL_PATH = ROOT / "docs" / "OPERATOR_MANUAL.md"


def _read_manual() -> str:
    return MANUAL_PATH.read_text(encoding="utf-8")


def _extract_headings(text: str) -> list[str]:
    """Return all Markdown ATX headings outside fenced code blocks."""
    headings: list[str] = []
    in_fence = False
    fence_char = ""
    fence_len = 0
    for line in text.splitlines():
        stripped = line.lstrip()
        fence_match = re.match(r"^(`{3,}|~{3,})", stripped)
        if fence_match:
            marker = fence_match.group(1)
            if not in_fence:
                in_fence = True
                fence_char = marker[0]
                fence_len = len(marker)
            elif marker[0] == fence_char and len(marker) >= fence_len and stripped[len(marker) :].strip() == "":
                in_fence = False
            continue
        if not in_fence and re.match(r"^#{1,6}\s+\S", stripped):
            headings.append(stripped)
    return headings


def test_operator_manual_exists_and_is_non_empty() -> None:
    assert MANUAL_PATH.is_file(), f"Missing operator manual at {MANUAL_PATH}"
    content = _read_manual()
    assert len(content.strip()) > 1000, "Operator manual appears unexpectedly short"
    assert content.lstrip().startswith("# "), "Operator manual should start with a level-1 Markdown heading"


def test_required_sop_sections_present() -> None:
    content = _read_manual()
    headings_joined = "\n".join(_extract_headings(content)).lower()
    lower = content.lower()

    required_sections = {
        "Login & Password Hygiene": (
            r"(login|role overview).*password",
            ["viewer", "operator", "admin", "/login", "/logout", "/account/password", "8 hours"],
        ),
        "Command-Center Dashboard": (
            r"dashboard",
            ["/stream", "/snapshot.jpg", "adaptive signals", "lane density", "recent violations"],
        ),
        "Manual Signal Override & Emergency Preemption": (
            r"manual\s+signal\s+override.*emergency",
            ["priority 30s", "/api/override", "/api/override/clear", "all_red", "audit"],
        ),
        "Uploading & Analyzing Recorded Footage": (
            r"uploading.*analyzing.*footage",
            [".mp4", ".avi", ".mov", "/upload", "/api/jobs/", "violations"],
        ),
        "Shift Handover Checklist & Escalation Matrix": (
            r"shift\s+handover.*escalation",
            ["/healthz", "/readyz", "escalation", "p1", "sign out"],
        ),
        "Keyboard Navigation & Accessibility": (
            r"keyboard\s+navigation.*accessibility",
            ["skip to main content", "tab", "aria-live", "pause live updates", "prefers-reduced-motion"],
        ),
    }

    for section_name, (heading_pattern, expected_terms) in required_sections.items():
        assert re.search(heading_pattern, headings_joined), (
            f"Missing required section heading for '{section_name}' in docs/OPERATOR_MANUAL.md"
        )
        for term in expected_terms:
            assert term in lower, (
                f"Expected term {term!r} not found in docs/OPERATOR_MANUAL.md for section '{section_name}'"
            )


def test_fenced_code_blocks_are_balanced() -> None:
    content = _read_manual()
    in_fence = False
    fence_char = ""
    fence_len = 0
    opened_line = 0

    for lineno, line in enumerate(content.splitlines(), start=1):
        stripped = line.lstrip()
        fence_match = re.match(r"^(`{3,}|~{3,})(.*)$", stripped)
        if not fence_match:
            continue
        marker, trailing = fence_match.group(1), fence_match.group(2)
        if not in_fence:
            in_fence = True
            fence_char = marker[0]
            fence_len = len(marker)
            opened_line = lineno
        else:
            if marker[0] == fence_char and len(marker) >= fence_len and trailing.strip() == "":
                in_fence = False
                fence_char = ""
                fence_len = 0

    assert not in_fence, f"Unclosed fenced code block opened on line {opened_line} of docs/OPERATOR_MANUAL.md"


def test_no_hardcoded_secrets() -> None:
    content = _read_manual()
    secret_patterns = [
        ("Private key header", r"-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----"),
        ("AWS access key", r"\bAKIA[0-9A-Z]{16}\b"),
        ("GitHub personal access token", r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b"),
        ("Generic API key literal", r"\bsk-[A-Za-z0-9]{20,}\b"),
        ("Bearer token literal", r"(?i)Authorization:\s*Bearer\s+[A-Za-z0-9._\-]{20,}"),
        (
            "Hardcoded password assignment",
            r"(?i)(?:TRAFFIC_ADMIN_PASSWORD|TRAFFIC_SECRET_KEY|TRAFFIC_API_KEY)\s*=\s*['\"]?[A-Za-z0-9!@#$%^&*_\-]{8,}",
        ),
    ]

    for label, pattern in secret_patterns:
        match = re.search(pattern, content)
        assert match is None, f"Potential hardcoded secret ({label}) found in docs/OPERATOR_MANUAL.md: {match.group(0)!r}"


def test_no_local_paths() -> None:
    content = _read_manual()
    local_path_patterns = [
        ("macOS home path", r"/Users/[A-Za-z0-9._-]+"),
        ("Linux home path", r"/home/[A-Za-z0-9._-]+"),
        ("Windows drive path", r"[A-Za-z]:\\(?:Users|Windows|Program Files|tmp|var)\\"),
        ("Container /app path", r"(?<![A-Za-z0-9_])/app/[A-Za-z0-9._-]+"),
        ("Local /tmp path", r"(?<![A-Za-z0-9_])/tmp/[A-Za-z0-9._-]+"),
    ]

    for label, pattern in local_path_patterns:
        match = re.search(pattern, content)
        assert match is None, f"Local filesystem path ({label}) found in docs/OPERATOR_MANUAL.md: {match.group(0)!r}"
