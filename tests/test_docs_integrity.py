"""Pure-Python documentation integrity tests.

Audits ``docs/DOCUMENTATION_INDEX.md`` and all root/``docs/`` Markdown files
using only the Python standard library and ``pytest`` (zero ``cv2``, ``PyYAML``,
or YOLO model dependencies).
"""

from __future__ import annotations

from pathlib import Path
import re

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
DOCS_DIR = REPO_ROOT / "docs"
DOCS_INDEX = DOCS_DIR / "DOCUMENTATION_INDEX.md"

REQUIRED_AUDIENCE_SECTIONS = (
    "Executives & Stakeholders",
    "Operators & Traffic Engineers",
    "DevOps & SRE",
    "Security & Compliance",
    "Developers & Contributors",
)

# Matches either an inline code span (ignored) or a Markdown link [label](target).
# Placing the inline code span first ensures `[foo](bar.md)` inside backticks is
# skipped while `[`foo`](bar.md)` (a link with a code-formatted label) is checked.
_INLINE_CODE_OR_LINK_RE = re.compile(
    r"`[^`\n]+`|\[([^\]]+)\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)"
)
_FENCE_LINE_RE = re.compile(r"^\s*```")
_PRIVATE_KEY_RE = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")
_LOCAL_PATH_PATTERNS = (
    ("macOS local path (/Users/)", re.compile(r"/Users/")),
    ("Windows local path (C:\\Users\\)", re.compile(r"C:\\Users\\", re.IGNORECASE)),
)


def list_audited_markdown_files(repo_root: Path = REPO_ROOT) -> list[Path]:
    """Return all Markdown files in the repository root and ``docs/``."""
    files = sorted(repo_root.glob("*.md"))
    docs_dir = repo_root / "docs"
    if docs_dir.is_dir():
        files.extend(sorted(docs_dir.rglob("*.md")))
    return files


def strip_fenced_code_blocks(markdown_text: str) -> str:
    """Remove triple-backtick fenced code blocks from Markdown text."""
    lines: list[str] = []
    in_fence = False
    for line in markdown_text.splitlines():
        if _FENCE_LINE_RE.match(line):
            in_fence = not in_fence
            continue
        if not in_fence:
            lines.append(line)
    return "\n".join(lines)


def extract_relative_markdown_links(markdown_text: str) -> list[tuple[str, str]]:
    """Extract ``(label, target)`` pairs for relative Markdown links.

    Skips fenced code blocks, inline code spans, external URLs (``http://``,
    ``https://``, ``mailto:``, ``tel:``), and same-page ``#anchor`` links.
    """
    cleaned = strip_fenced_code_blocks(markdown_text)

    relative_links: list[tuple[str, str]] = []
    for match in _INLINE_CODE_OR_LINK_RE.finditer(cleaned):
        label, raw_target = match.group(1), match.group(2)
        if not label or not raw_target:
            continue
        target = raw_target.strip()
        if not target or target.startswith("#"):
            continue
        if re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", target):
            continue
        relative_links.append((label, target))
    return relative_links


def find_broken_relative_links(md_path: Path) -> list[tuple[str, str, Path]]:
    """Return ``(label, target, resolved_path)`` for broken relative links."""
    content = md_path.read_text(encoding="utf-8")
    broken: list[tuple[str, str, Path]] = []
    for label, target in extract_relative_markdown_links(content):
        file_part = target.split("#", 1)[0].split("?", 1)[0]
        if not file_part:
            continue
        resolved = (md_path.parent / file_part).resolve()
        if not resolved.exists():
            broken.append((label, target, resolved))
    return broken


def has_balanced_code_fences(markdown_text: str) -> bool:
    """Return True when triple-backtick code fences open and close evenly."""
    fence_count = sum(
        1 for line in markdown_text.splitlines() if _FENCE_LINE_RE.match(line)
    )
    return fence_count % 2 == 0


def find_disallowed_patterns(markdown_text: str) -> list[tuple[str, str]]:
    """Return ``(rule_name, matched_text)`` for private keys or local paths."""
    findings: list[tuple[str, str]] = []
    for match in _PRIVATE_KEY_RE.finditer(markdown_text):
        findings.append(("hardcoded private key", match.group(0)))
    for rule_name, pattern in _LOCAL_PATH_PATTERNS:
        for match in pattern.finditer(markdown_text):
            findings.append((rule_name, match.group(0)))
    return findings


# ---------------------------------------------------------------------------
# Repository documentation integrity tests
# ---------------------------------------------------------------------------


def test_documentation_index_exists_and_has_required_audience_sections() -> None:
    assert DOCS_INDEX.is_file(), f"Missing master documentation index: {DOCS_INDEX}"
    content = DOCS_INDEX.read_text(encoding="utf-8").strip()
    assert content, "docs/DOCUMENTATION_INDEX.md must not be empty"

    headings = {
        line.lstrip("#").strip()
        for line in content.splitlines()
        if line.lstrip().startswith("#")
    }
    missing = [
        section for section in REQUIRED_AUDIENCE_SECTIONS if section not in headings
    ]
    assert not missing, (
        f"docs/DOCUMENTATION_INDEX.md is missing required audience sections: {missing}"
    )


def test_documentation_index_relative_links_resolve_to_existing_files() -> None:
    content = DOCS_INDEX.read_text(encoding="utf-8")
    links = extract_relative_markdown_links(content)
    assert links, "docs/DOCUMENTATION_INDEX.md should contain relative file links"

    broken = find_broken_relative_links(DOCS_INDEX)
    assert not broken, (
        "Broken relative links found in docs/DOCUMENTATION_INDEX.md: "
        + ", ".join(f"[{label}]({target}) -> {resolved}" for label, target, resolved in broken)
    )


def test_root_and_docs_markdown_files_have_balanced_code_fences() -> None:
    md_files = list_audited_markdown_files(REPO_ROOT)
    assert md_files, "Expected at least one Markdown file in repo root or docs/"

    unbalanced = [
        str(path.relative_to(REPO_ROOT))
        for path in md_files
        if not has_balanced_code_fences(path.read_text(encoding="utf-8"))
    ]
    assert not unbalanced, f"Unbalanced triple-backtick code fences in: {unbalanced}"


def test_root_and_docs_markdown_files_have_no_private_keys_or_local_paths() -> None:
    md_files = list_audited_markdown_files(REPO_ROOT)
    assert md_files, "Expected at least one Markdown file in repo root or docs/"

    violations: list[str] = []
    for path in md_files:
        text = path.read_text(encoding="utf-8")
        for rule_name, match in find_disallowed_patterns(text):
            violations.append(f"{path.relative_to(REPO_ROOT)}: {rule_name} ({match!r})")

    assert not violations, "Disallowed content found in Markdown files:\n" + "\n".join(
        violations
    )


# ---------------------------------------------------------------------------
# Synthetic tmp_path unit tests for the integrity detectors
# ---------------------------------------------------------------------------


def test_broken_link_detector_catches_missing_targets_and_allows_valid(
    tmp_path: Path,
) -> None:
    docs_dir = tmp_path / "docs"
    docs_dir.mkdir()
    existing_doc = tmp_path / "README.md"
    existing_doc.write_text("# Readme\n", encoding="utf-8")
    sibling_doc = docs_dir / "GUIDE.md"
    sibling_doc.write_text("# Guide\n", encoding="utf-8")

    index_doc = docs_dir / "INDEX.md"
    index_doc.write_text(
        "\n".join(
            [
                "# Index",
                "- [Readme](../README.md#quick-start)",
                "- [Guide](GUIDE.md)",
                "- [External](https://example.com/docs)",
                "- [Anchor](#index)",
                "- [Missing File](DOES_NOT_EXIST.md)",
                "- [Missing Parent](../ghost/file.md#section)",
                "- [`code_label`](MISSING_CODE_LABEL.md)",
                "- `[ignored inline](IGNORED_INLINE.md)`",
                "```markdown",
                "[Ignored In Fence](NOT_A_REAL_FILE.md)",
                "```",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    broken = find_broken_relative_links(index_doc)
    broken_targets = [target for _, target, _ in broken]
    assert broken_targets == [
        "DOES_NOT_EXIST.md",
        "../ghost/file.md#section",
        "MISSING_CODE_LABEL.md",
    ]

    clean_doc = docs_dir / "CLEAN.md"
    clean_doc.write_text(
        "- [Readme](../README.md)\n- [Guide](GUIDE.md#intro)\n",
        encoding="utf-8",
    )
    assert find_broken_relative_links(clean_doc) == []


def test_unbalanced_fence_detector_catches_unclosed_fences(tmp_path: Path) -> None:
    bad_doc = tmp_path / "unbalanced.md"
    bad_doc.write_text(
        "# Broken Fence\n\n```bash\necho hello\n",
        encoding="utf-8",
    )
    assert not has_balanced_code_fences(bad_doc.read_text(encoding="utf-8"))

    three_fence_doc = tmp_path / "three_fences.md"
    three_fence_doc.write_text(
        "```python\nx = 1\n```\n\n```bash\necho oops\n",
        encoding="utf-8",
    )
    assert not has_balanced_code_fences(three_fence_doc.read_text(encoding="utf-8"))

    good_doc = tmp_path / "balanced.md"
    good_doc.write_text(
        "# Valid\n\n```python\nprint('ok')\n```\n\n```bash\nls -la\n```\n",
        encoding="utf-8",
    )
    assert has_balanced_code_fences(good_doc.read_text(encoding="utf-8"))


@pytest.mark.parametrize(
    ("content", "expected_rule"),
    [
        (
            "-----BEGIN RSA " + "PRIVATE KEY-----\nMIIE...\n",
            "hardcoded private key",
        ),
        (
            "-----BEGIN " + "PRIVATE KEY-----\nabc\n",
            "hardcoded private key",
        ),
        (
            "Run from /Users/alice/projects/traffic\n",
            "macOS local path (/Users/)",
        ),
        (
            r"Open C:\Users\alice\Documents\config.json" + "\n",
            "Windows local path (C:\\Users\\)",
        ),
    ],
)
def test_disallowed_pattern_detector_catches_secrets_and_local_paths(
    tmp_path: Path, content: str, expected_rule: str
) -> None:
    doc = tmp_path / "bad.md"
    doc.write_text(content, encoding="utf-8")
    findings = find_disallowed_patterns(doc.read_text(encoding="utf-8"))
    assert any(rule == expected_rule for rule, _ in findings)


def test_disallowed_pattern_detector_allows_clean_markdown(tmp_path: Path) -> None:
    doc = tmp_path / "clean.md"
    doc.write_text(
        "# Clean Guide\n\nDeploy under `/opt/smart-traffic-management`.\n",
        encoding="utf-8",
    )
    assert find_disallowed_patterns(doc.read_text(encoding="utf-8")) == []
