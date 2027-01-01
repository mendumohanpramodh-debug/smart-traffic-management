"""Static security, CSP, syntax, and accessibility verification for frontend assets.

This module is strictly self-contained (pure stdlib + pytest) and has zero
dependency on cv2, PyYAML, Flask app initialization, or YOLO model weights.
It dynamically discovers all JS, CSS, and HTML files under dashboard/ so it
validates both current main and any newly added frontend components.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
JS_DIR = REPO_ROOT / "dashboard" / "static" / "js"
CSS_DIR = REPO_ROOT / "dashboard" / "static" / "css"
TEMPLATES_DIR = REPO_ROOT / "dashboard" / "templates"

FORBIDDEN_CDN_HOSTS: tuple[str, ...] = (
    "cdn.jsdelivr.net",
    "unpkg.com",
    "cdnjs.cloudflare.com",
    "fonts.googleapis.com",
    "stackpath.bootstrapcdn.com",
)

FORBIDDEN_JS_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("eval(", re.compile(r"\beval\s*\(")),
    ("new Function(", re.compile(r"\bnew\s+Function\s*\(")),
    ("document.write(", re.compile(r"\bdocument\.write\s*\(")),
)

CSS_COMMENT_RE = re.compile(r"/\*.*?\*/", re.DOTALL)
CSS_COMMENT_OR_STRING_RE = re.compile(
    r"/\*.*?\*/|\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*'",
    re.DOTALL,
)
CSS_REMOTE_IMPORT_RE = re.compile(
    r"@import\s+(?:url\(\s*)?['\"]?(?:https?:|//)",
    re.IGNORECASE,
)
CSS_REMOTE_URL_RE = re.compile(
    r"url\(\s*['\"]?(?:https?:|//)",
    re.IGNORECASE,
)

SCRIPT_BLOCK_RE = re.compile(
    r"<script\b([^>]*)>(.*?)</script>",
    re.IGNORECASE | re.DOTALL,
)
LINK_OR_SCRIPT_TAG_RE = re.compile(r"<(link|script)\b([^>]*)>", re.IGNORECASE)
ATTR_SRC_RE = re.compile(
    r"""\bsrc\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+))""",
    re.IGNORECASE,
)
ATTR_TYPE_RE = re.compile(
    r"""\btype\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+))""",
    re.IGNORECASE,
)
ATTR_HREF_OR_SRC_RE = re.compile(
    r"""\b(?:href|src)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+))""",
    re.IGNORECASE,
)
INLINE_HANDLER_RE = re.compile(
    r"(?<=\s)(onclick|onchange|onload|onerror|onsubmit)\s*=",
    re.IGNORECASE,
)

HTML_TAG_RE = re.compile(r"<html\b([^>]*)>", re.IGNORECASE)
LANG_ATTR_RE = re.compile(
    r"""\blang\s*=\s*(?:"[^"]+"|'[^']+'|[^\s>]+)""",
    re.IGNORECASE,
)
VIEWPORT_META_RE = re.compile(
    r"""<meta\b[^>]*\bname\s*=\s*["']viewport["'][^>]*>""",
    re.IGNORECASE,
)
MAIN_LANDMARK_RE = re.compile(r"<main\b", re.IGNORECASE)
EXTENDS_RE = re.compile(r"""\{%\s*extends\s+["']([^"']+)["']\s*%\}""")


def _discover_files(directory: Path, pattern: str) -> list[Path]:
    assert directory.is_dir(), f"Expected directory does not exist: {directory}"
    files = sorted(directory.rglob(pattern))
    assert files, f"No files matching {pattern!r} found under {directory}"
    return files


def _rel(path: Path) -> str:
    return path.relative_to(REPO_ROOT).as_posix()


def _extract_attr(pattern: re.Pattern[str], attrs: str) -> str | None:
    match = pattern.search(attrs)
    if not match:
        return None
    for group in match.groups():
        if group is not None:
            return group
    return None


def _is_external_url(value: str) -> bool:
    stripped = value.strip().lower()
    if stripped.startswith(("http://", "https://", "//")):
        return True
    return any(host in stripped for host in FORBIDDEN_CDN_HOSTS)


def _check_css_braces(css_text: str) -> str | None:
    cleaned = CSS_COMMENT_OR_STRING_RE.sub(" ", css_text)
    depth = 0
    for ch in cleaned:
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth < 0:
                return "unexpected closing brace '}'"
    if depth != 0:
        return f"unbalanced braces (net open count: {depth})"
    return None


def test_js_files_parse_cleanly_in_node() -> None:
    """Every dashboard JS file must parse cleanly under `node --check`."""
    node_bin = shutil.which("node")
    if node_bin is None:
        pytest.skip("node binary is not available on PATH")

    js_files = _discover_files(JS_DIR, "*.js")
    failures: list[str] = []
    for js_file in js_files:
        proc = subprocess.run(
            [node_bin, "--check", str(js_file)],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout).strip()
            failures.append(f"{_rel(js_file)}: {detail}")

    assert not failures, "JavaScript syntax errors detected:\n" + "\n".join(failures)


def test_js_files_enforce_strict_csp_no_eval_or_cdn() -> None:
    """Every dashboard JS file must avoid eval/new Function/document.write and external CDNs."""
    js_files = _discover_files(JS_DIR, "*.js")
    violations: list[str] = []

    for js_file in js_files:
        text = js_file.read_text(encoding="utf-8")
        lower_text = text.lower()
        rel_path = _rel(js_file)

        for label, pattern in FORBIDDEN_JS_PATTERNS:
            if pattern.search(text):
                violations.append(f"{rel_path}: forbidden dynamic execution pattern {label!r}")

        for host in FORBIDDEN_CDN_HOSTS:
            if host in lower_text:
                violations.append(f"{rel_path}: forbidden external CDN reference {host!r}")

    assert not violations, "JS strict CSP violations found:\n" + "\n".join(violations)


def test_css_files_have_balanced_braces_and_no_cdn() -> None:
    """Every dashboard CSS file must have balanced braces and zero external CDN references."""
    css_files = _discover_files(CSS_DIR, "*.css")
    violations: list[str] = []

    for css_file in css_files:
        text = css_file.read_text(encoding="utf-8")
        rel_path = _rel(css_file)

        brace_error = _check_css_braces(text)
        if brace_error:
            violations.append(f"{rel_path}: {brace_error}")

        uncommented = CSS_COMMENT_RE.sub(" ", text)
        if CSS_REMOTE_IMPORT_RE.search(uncommented):
            violations.append(f"{rel_path}: external @import URL is forbidden")
        if CSS_REMOTE_URL_RE.search(uncommented):
            violations.append(f"{rel_path}: external url(http...) reference is forbidden")

        lower_text = text.lower()
        for host in FORBIDDEN_CDN_HOSTS:
            if host in lower_text:
                violations.append(f"{rel_path}: forbidden external CDN host {host!r}")

    assert not violations, "CSS integrity/CSP violations found:\n" + "\n".join(violations)


def test_templates_enforce_strict_csp_and_no_inline_handlers() -> None:
    """HTML templates must have zero inline JS bodies, inline event handlers, or external CDN links."""
    html_files = _discover_files(TEMPLATES_DIR, "*.html")
    violations: list[str] = []

    for html_file in html_files:
        text = html_file.read_text(encoding="utf-8")
        rel_path = _rel(html_file)

        for match in SCRIPT_BLOCK_RE.finditer(text):
            attrs, body = match.group(1), match.group(2)
            src = _extract_attr(ATTR_SRC_RE, attrs)
            script_type = (_extract_attr(ATTR_TYPE_RE, attrs) or "").strip().lower()
            is_json_block = script_type in {"application/json", "application/ld+json"}

            if src is not None:
                if body.strip():
                    violations.append(
                        f"{rel_path}: <script src=...> must not contain an inline body"
                    )
            elif not is_json_block:
                violations.append(
                    f"{rel_path}: inline <script> block is forbidden under strict CSP"
                )

        for handler_match in INLINE_HANDLER_RE.finditer(text):
            violations.append(
                f"{rel_path}: forbidden inline event handler {handler_match.group(1).lower()}="
            )

        for tag_match in LINK_OR_SCRIPT_TAG_RE.finditer(text):
            tag_name, attrs = tag_match.group(1).lower(), tag_match.group(2)
            url = _extract_attr(ATTR_HREF_OR_SRC_RE, attrs)
            if url and _is_external_url(url):
                violations.append(
                    f"{rel_path}: external URL forbidden on <{tag_name}> ({url!r})"
                )

    assert not violations, "Template strict CSP violations found:\n" + "\n".join(violations)


def test_templates_include_core_accessibility_landmarks() -> None:
    """Full-page HTML templates must define <html lang=...>, <meta name="viewport">, and <main>."""
    html_files = _discover_files(TEMPLATES_DIR, "*.html")
    template_texts = {
        path.relative_to(TEMPLATES_DIR).as_posix(): path.read_text(encoding="utf-8")
        for path in html_files
    }

    full_pages_checked = 0
    violations: list[str] = []

    for rel_name, text in template_texts.items():
        html_match = HTML_TAG_RE.search(text)
        if html_match:
            full_pages_checked += 1
            html_attrs = html_match.group(1)
            if not LANG_ATTR_RE.search(html_attrs):
                violations.append(f"dashboard/templates/{rel_name}: <html> is missing a lang= attribute")
            if not VIEWPORT_META_RE.search(text):
                violations.append(
                    f"dashboard/templates/{rel_name}: missing <meta name=\"viewport\">"
                )
            if not MAIN_LANDMARK_RE.search(text):
                violations.append(f"dashboard/templates/{rel_name}: missing <main> landmark")
            continue

        extends_match = EXTENDS_RE.search(text)
        if extends_match:
            # Verify child page templates extend a full-page layout in dashboard/templates/.
            seen: set[str] = {rel_name}
            parent = extends_match.group(1)
            while parent:
                if parent in seen:
                    violations.append(
                        f"dashboard/templates/{rel_name}: cyclic template inheritance via {parent!r}"
                    )
                    break
                seen.add(parent)
                parent_text = template_texts.get(parent)
                if parent_text is None:
                    violations.append(
                        f"dashboard/templates/{rel_name}: extends missing template {parent!r}"
                    )
                    break
                if HTML_TAG_RE.search(parent_text):
                    break
                next_extends = EXTENDS_RE.search(parent_text)
                if not next_extends:
                    violations.append(
                        f"dashboard/templates/{rel_name}: base template {parent!r} is not a full HTML page"
                    )
                    break
                parent = next_extends.group(1)

    assert full_pages_checked > 0, "Expected at least one full-page HTML template in dashboard/templates/"
    assert not violations, "Template accessibility landmark violations found:\n" + "\n".join(violations)
