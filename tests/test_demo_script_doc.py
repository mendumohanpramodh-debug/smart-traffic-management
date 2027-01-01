"""Pure-Python stdlib validation suite for docs/DEMO_SCRIPT.md."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
DEMO_SCRIPT_PATH = REPO_ROOT / "docs" / "DEMO_SCRIPT.md"


@pytest.fixture(scope="module")
def demo_text() -> str:
    assert DEMO_SCRIPT_PATH.is_file(), f"Missing required document: {DEMO_SCRIPT_PATH}"
    content = DEMO_SCRIPT_PATH.read_text(encoding="utf-8")
    assert content.strip(), "docs/DEMO_SCRIPT.md must not be empty"
    return content


def test_demo_script_exists() -> None:
    assert DEMO_SCRIPT_PATH.is_file(), "docs/DEMO_SCRIPT.md does not exist"
    assert DEMO_SCRIPT_PATH.stat().st_size > 1000, "docs/DEMO_SCRIPT.md is unexpectedly short"


def test_pre_demo_setup_checklist(demo_text: str) -> None:
    lower = demo_text.lower()
    assert "pre-demo setup" in lower, "Missing Pre-Demo Setup section"
    assert "requirements-cpu.txt" in demo_text, "Missing CPU-first local run reference"
    assert "docker compose" in lower, "Missing Docker Compose demo mode instructions"
    assert "/healthz" in demo_text, "Missing /healthz verification check"
    assert "/readyz" in demo_text, "Missing /readyz verification check"
    assert "data/demo.mp4" in demo_text, "Missing sample intersection video reference"


def test_timed_walkthrough_segments(demo_text: str) -> None:
    expected_segments = [
        ("0:00", "1:30"),
        ("1:30", "3:30"),
        ("3:30", "5:30"),
        ("5:30", "7:30"),
        ("7:30", "9:00"),
        ("9:00", "10:00"),
    ]
    for start, end in expected_segments:
        pattern = re.compile(rf"{re.escape(start)}\s*[–-]\s*{re.escape(end)}")
        assert pattern.search(demo_text), f"Missing timed walkthrough segment {start}-{end}"


def test_walkthrough_core_topics(demo_text: str) -> None:
    lower = demo_text.lower()
    required_phrases = [
        "zero-cdn",
        "adaptive signal",
        "emergency",
        "override",
        "audit trail",
        "/upload",
        "violation",
        "/metrics",
        "sqlite",
        "wal",
    ]
    for phrase in required_phrases:
        assert phrase in lower, f"Missing required demo topic: {phrase}"


def test_qa_and_talking_points_table(demo_text: str) -> None:
    lower = demo_text.lower()
    assert "q&a" in lower, "Missing Q&A section"
    assert "proof points" in lower or "talking points" in lower, "Missing key proof/talking points"
    assert "cto" in lower, "Missing CTO stakeholder talking points"
    assert "municipal" in lower, "Missing municipal buyer talking points"

    # Verify at least one Markdown table with header separator exists in Q&A section
    qa_match = re.search(r"###\s+9:00.*?(?=\n##\s|\Z)", demo_text, flags=re.DOTALL)
    assert qa_match is not None, "Could not locate 9:00-10:00 Q&A section"
    qa_section = qa_match.group(0)
    assert re.search(r"\|\s*---\s*\|", qa_section), "Q&A section must include a Markdown table"


def test_offline_fallback_plan(demo_text: str) -> None:
    lower = demo_text.lower()
    assert "fallback plan" in lower, "Missing Fallback Plan section"
    assert "offline" in lower, "Fallback plan must address offline execution"
    assert "camera" in lower, "Fallback plan must address camera unavailability"
    assert "yolo11n" in demo_text, "Fallback plan should mention lightweight yolo11n option"


def test_balanced_code_fences(demo_text: str) -> None:
    fences = re.findall(r"^```", demo_text, flags=re.MULTILINE)
    assert len(fences) > 0, "Expected at least one fenced code block"
    assert len(fences) % 2 == 0, f"Unbalanced code fences: found {len(fences)} fence markers"


def test_no_hardcoded_secrets(demo_text: str) -> None:
    forbidden_patterns = [
        r"-----BEGIN [A-Z ]*PRIVATE KEY-----",
        r"AKIA[0-9A-Z]{16}",
        r"ghp_[A-Za-z0-9]{36}",
        r"sk-[A-Za-z0-9]{20,}",
        r"AIza[0-9A-Za-z\-_]{35}",
        r"TRAFFIC_(?:SECRET_KEY|API_KEY|ADMIN_PASSWORD)\s*=\s*['\"]?[A-Za-z0-9!@#$%^&*_\-]{12,}['\"]?",
    ]
    for pattern in forbidden_patterns:
        match = re.search(pattern, demo_text)
        assert match is None, f"Potential hardcoded secret detected matching {pattern!r}: {match.group(0)!r}"
