"""Pure-Python stdlib pytest suite validating docs/CAPACITY_PLANNING.md.

Intentionally avoids importing OpenCV (cv2), PyYAML, PyTorch, or YOLO weights
so it can run via ``pytest --noconftest tests/test_capacity_planning_doc.py -v``
in minimal environments.
"""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DOC_PATH = REPO_ROOT / "docs" / "CAPACITY_PLANNING.md"

REQUIRED_SECTION_HEADINGS = (
    "Hardware Profiles",
    "Inference Throughput",
    "Network Bandwidth",
    "Storage Growth",
    "Multi-Intersection Scaling",
)

# Patterns that should never appear as real credentials in documentation.
SECRET_PATTERNS = (
    ("AWS Access Key ID", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("GitHub Personal Access Token", re.compile(r"\bgh[pousr]_[A-Za-z0-9_]{36,}\b")),
    ("Private Key Block", re.compile(r"-----BEGIN (?:RSA |EC |DSA |OPENSSH )?PRIVATE KEY-----")),
    ("Slack Token", re.compile(r"\bxox[baprs]-[0-9A-Za-z-]{10,}\b")),
    (
        "Hardcoded High-Entropy Secret Assignment",
        re.compile(
            r"(?i)\b(?:TRAFFIC_SECRET_KEY|TRAFFIC_API_KEY|TRAFFIC_ADMIN_PASSWORD|API_KEY|SECRET_KEY|PASSWORD)\s*[:=]\s*['\"]?[A-Za-z0-9+/=_-]{24,}['\"]?"
        ),
    ),
    (
        "RTSP URL with Embedded Credentials",
        re.compile(r"rtsp://[^/\s:@<]+:[^/\s@<]+@"),
    ),
)


def _read_doc() -> str:
    assert DOC_PATH.is_file(), f"Missing capacity planning guide: {DOC_PATH}"
    return DOC_PATH.read_text(encoding="utf-8")


def test_capacity_planning_doc_exists_and_is_non_empty() -> None:
    content = _read_doc()
    assert len(content.strip()) > 1000, "docs/CAPACITY_PLANNING.md appears unexpectedly short"
    assert content.lstrip().startswith("# "), "Document must start with a level-1 Markdown heading"


def test_required_sections_present() -> None:
    content = _read_doc()
    headings = [
        line.lstrip("#").strip().lower()
        for line in content.splitlines()
        if re.match(r"^#{1,6}\s+", line)
    ]
    for section in REQUIRED_SECTION_HEADINGS:
        section_lower = section.lower()
        assert any(section_lower in h for h in headings), (
            f"Required section heading '{section}' not found in Markdown headings: {headings}"
        )


def test_hardware_profiles_covered() -> None:
    content = _read_doc()
    required_terms = (
        "Raspberry Pi 5",
        "Intel N100",
        "4 vCPU",
        "4 GB",
        "Jetson Orin Nano",
        "T4",
    )
    for term in required_terms:
        assert term in content, f"Missing expected hardware profile term: {term}"


def test_inference_throughput_content() -> None:
    content = _read_doc()
    for resolution in ("640", "416", "320"):
        assert resolution in content, f"Missing inference resolution '{resolution}'"
    lower = content.lower()
    assert "frame-skip" in lower or "frame_skip" in lower or "frames skipped" in lower
    assert "fps" in lower
    assert "latency" in lower


def test_network_bandwidth_content() -> None:
    content = _read_doc()
    for term in ("720p", "1080p", "H.264", "RTSP", "MJPEG", "SSE"):
        assert term in content, f"Missing expected network bandwidth term: {term}"


def test_storage_growth_content() -> None:
    content = _read_doc()
    for table_or_term in (
        "lane_metrics",
        "violations",
        "signal_events",
        "audit_log",
        "WAL",
        "JPEG",
    ):
        assert table_or_term in content, f"Missing expected storage growth term: {table_or_term}"
    lower = content.lower()
    for horizon in ("daily", "monthly", "yearly", "retention"):
        assert horizon in lower, f"Missing expected storage horizon/policy term: {horizon}"


def test_multi_intersection_scaling_content() -> None:
    content = _read_doc()
    lower = content.lower()
    assert "1-worker-per-intersection" in lower or "single-worker" in lower
    assert "prometheus" in lower
    assert "federation" in lower or "federate" in lower


def test_markdown_sizing_tables_present() -> None:
    lines = _read_doc().splitlines()
    separator_re = re.compile(r"^\|\s*:?-{3,}:?\s*(?:\|\s*:?-{3,}:?\s*)+\|?$")

    table_count = 0
    for idx in range(1, len(lines)):
        if separator_re.match(lines[idx].strip()) and lines[idx - 1].strip().startswith("|"):
            header_cols = len([c for c in lines[idx - 1].strip().strip("|").split("|")])
            sep_cols = len([c for c in lines[idx].strip().strip("|").split("|")])
            assert header_cols == sep_cols and header_cols >= 2, (
                f"Malformed Markdown table near line {idx + 1}: header has {header_cols} cols, separator has {sep_cols}"
            )
            table_count += 1

    assert table_count >= 5, (
        f"Expected at least 5 Markdown sizing tables across sections, found {table_count}"
    )


def test_balanced_code_fences() -> None:
    lines = _read_doc().splitlines()
    open_fence: str | None = None
    open_line = 0

    for lineno, raw_line in enumerate(lines, start=1):
        stripped = raw_line.strip()
        match = re.match(r"^(`{3,}|~{3,})(.*)$", stripped)
        if not match:
            continue
        marker = match.group(1)
        fence_char = marker[0]
        if open_fence is None:
            open_fence = marker
            open_line = lineno
        elif fence_char == open_fence[0] and len(marker) >= len(open_fence) and not match.group(2).strip():
            open_fence = None
            open_line = 0

    assert open_fence is None, f"Unclosed code fence ({open_fence}) opened at line {open_line}"


def test_no_hardcoded_secrets() -> None:
    content = _read_doc()
    for label, pattern in SECRET_PATTERNS:
        match = pattern.search(content)
        assert match is None, f"Potential hardcoded secret detected ({label}): {match.group(0)!r}"
