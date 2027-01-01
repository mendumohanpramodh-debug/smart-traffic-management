"""Pure-Python stdlib validation suite for docs/TROUBLESHOOTING.md."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
DOC_PATH = REPO_ROOT / "docs" / "TROUBLESHOOTING.md"


@pytest.fixture(scope="module")
def doc_text() -> str:
    assert DOC_PATH.exists(), f"Missing troubleshooting guide: {DOC_PATH}"
    text = DOC_PATH.read_text(encoding="utf-8")
    assert text.strip(), "docs/TROUBLESHOOTING.md must not be empty"
    return text


def _non_fenced_lines(text: str) -> list[str]:
    out: list[str] = []
    in_fence = False
    fence_char = ""
    fence_len = 0
    for line in text.splitlines():
        match = re.match(r"^\s*(`{3,}|~{3,})(.*)$", line)
        if match:
            marker, rest = match.group(1), match.group(2).strip()
            if not in_fence:
                in_fence = True
                fence_char = marker[0]
                fence_len = len(marker)
            elif marker[0] == fence_char and len(marker) >= fence_len and not rest:
                in_fence = False
                fence_char = ""
                fence_len = 0
            continue
        if not in_fence:
            out.append(line)
    return out


def test_troubleshooting_doc_exists_and_has_structure(doc_text: str) -> None:
    lines = _non_fenced_lines(doc_text)
    h1_headings = [line for line in lines if re.match(r"^#\s+\S+", line)]
    h2_headings = [line for line in lines if re.match(r"^##\s+\S+", line)]

    assert len(h1_headings) == 1, "Expected exactly one H1 document title"
    assert len(h2_headings) >= 6, "Expected at least 6 H2 sections covering all categories"


@pytest.mark.parametrize(
    ("category", "required_patterns"),
    [
        (
            "Quick Triage Decision Tree",
            [
                r"/healthz",
                r"/readyz",
                r"logs",
                r"integrity_check",
            ],
        ),
        (
            "RTSP & Video Ingestion",
            [
                r"RTSP",
                r"TCP",
                r"UDP",
                r"codec",
                r"(black|frozen)",
                r"demo\.mp4",
            ],
        ),
        (
            "YOLO / Computer Vision & CPU Performance",
            [
                r"YOLO",
                r"allow_download",
                r"CPU",
                r"FPS",
                r"imgsz",
                r"(detection_interval|frame[- ]skip)",
            ],
        ),
        (
            "SQLite WAL & Storage",
            [
                r"SQLite",
                r"WAL",
                r"database is locked",
                r"checkpoint",
                r"(disk full|No space left|cleanup)",
                r"backup",
                r"restore",
            ],
        ),
        (
            "Authentication, CSRF & Reverse Proxy",
            [
                r"401",
                r"403",
                r"CSRF",
                r"Nginx",
                r"Caddy",
                r"Traefik",
                r"TRAFFIC_COOKIE_SECURE",
                r"X-Forwarded-Proto",
            ],
        ),
        (
            "Docker & Edge Deployment",
            [
                r"Docker",
                r"(non-root|10001)",
                r"read_only",
                r"tmpfs",
                r"/tmp",
                r"thermal throttling",
                r"Raspberry Pi",
                r"Jetson",
            ],
        ),
    ],
)
def test_required_categories_and_topics_covered(
    doc_text: str,
    category: str,
    required_patterns: list[str],
) -> None:
    missing = [
        pattern
        for pattern in required_patterns
        if re.search(pattern, doc_text, flags=re.IGNORECASE) is None
    ]
    assert not missing, f"Category {category!r} is missing expected coverage for: {missing}"


def test_code_fences_are_balanced(doc_text: str) -> None:
    in_fence = False
    fence_char = ""
    fence_len = 0
    fence_count = 0

    for lineno, line in enumerate(doc_text.splitlines(), start=1):
        match = re.match(r"^\s*(`{3,}|~{3,})(.*)$", line)
        if not match:
            continue
        marker, rest = match.group(1), match.group(2).strip()
        if not in_fence:
            in_fence = True
            fence_char = marker[0]
            fence_len = len(marker)
            fence_count += 1
        elif marker[0] == fence_char and len(marker) >= fence_len and not rest:
            in_fence = False
            fence_char = ""
            fence_len = 0

    assert fence_count > 0, "Expected at least one fenced code block in TROUBLESHOOTING.md"
    assert not in_fence, "Unclosed fenced code block detected in docs/TROUBLESHOOTING.md"


def test_no_hardcoded_secrets(doc_text: str) -> None:
    secret_patterns = [
        (r"AKIA[0-9A-Z]{16}", "AWS access key ID"),
        (r"-----BEGIN [A-Z ]*PRIVATE KEY-----", "PEM private key"),
        (r"\bgh[pousr]_[A-Za-z0-9_]{20,}\b", "GitHub token"),
        (r"\bgithub_pat_[A-Za-z0-9_]{20,}\b", "GitHub fine-grained PAT"),
        (r"\bsk-[A-Za-z0-9]{20,}\b", "API secret key"),
        (
            r"TRAFFIC_(?:SECRET_KEY|API_KEY|ADMIN_PASSWORD)\s*[:=]\s*['\"]?[A-Fa-f0-9]{32,}['\"]?",
            "Hardcoded TRAFFIC_* hex secret",
        ),
        (
            r"rtsp://[^/\s<>]+:[^@/\s<>]{4,}@",
            "Hardcoded RTSP credentials (use <placeholders> instead)",
        ),
    ]
    for pattern, label in secret_patterns:
        match = re.search(pattern, doc_text)
        assert match is None, f"Found potential {label} in docs/TROUBLESHOOTING.md: {match.group(0)!r}"


def test_no_hardcoded_local_paths(doc_text: str) -> None:
    local_path_patterns = [
        (r"/Users/[A-Za-z0-9._-]+/", "macOS user home path"),
        (r"/home/(?!traffic\b)[A-Za-z0-9._-]+/", "Personal Linux home path"),
        (r"[A-Za-z]:\\Users\\[A-Za-z0-9._-]+\\", "Windows user home path"),
        (r"/tmp/stitch/", "Sandbox scratch path"),
    ]
    for pattern, label in local_path_patterns:
        match = re.search(pattern, doc_text)
        assert match is None, f"Found {label} in docs/TROUBLESHOOTING.md: {match.group(0)!r}"
