"""Pure-Python validation tests for dashboard/static/css/responsive_layout.css."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
RESPONSIVE_CSS = ROOT / "dashboard" / "static" / "css" / "responsive_layout.css"


def _read_css() -> str:
    assert RESPONSIVE_CSS.is_file(), f"Missing stylesheet: {RESPONSIVE_CSS}"
    return RESPONSIVE_CSS.read_text(encoding="utf-8")


def _strip_comments_and_strings(css: str) -> str:
    """Remove CSS block comments and quoted string literals for structural checks."""
    without_comments = re.sub(r"/\*[\s\S]*?\*/", "", css)
    return re.sub(r'"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'', '""', without_comments)


def _extract_media_blocks(css: str, query_pattern: str) -> list[str]:
    """Return the bodies of all @media blocks whose prelude matches query_pattern."""
    cleaned = _strip_comments_and_strings(css)
    blocks: list[str] = []
    for match in re.finditer(r"@media\s*([^{]+)\{", cleaned, flags=re.IGNORECASE):
        prelude = match.group(1)
        if not re.search(query_pattern, prelude, flags=re.IGNORECASE):
            continue
        depth = 1
        idx = match.end()
        while idx < len(cleaned) and depth > 0:
            ch = cleaned[idx]
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
            idx += 1
        if depth == 0:
            blocks.append(cleaned[match.end() : idx - 1])
    return blocks


def test_css_file_exists_and_non_empty() -> None:
    css = _read_css()
    stripped = _strip_comments_and_strings(css).strip()
    assert len(stripped) > 200, "responsive_layout.css appears empty or unexpectedly short"


def test_balanced_braces_and_comments() -> None:
    css = _read_css()
    assert css.count("/*") == css.count("*/"), "Unclosed CSS block comment detected"

    cleaned = _strip_comments_and_strings(css)
    depth = 0
    for pos, ch in enumerate(cleaned):
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            assert depth >= 0, f"Unexpected closing brace at offset {pos}"
    assert depth == 0, f"Unbalanced braces: {depth} unclosed '{{'"


def test_zero_external_cdn_urls_or_imports() -> None:
    css = _read_css()
    assert not re.search(r"@import\b", css, flags=re.IGNORECASE), "External @import is forbidden"
    assert not re.search(r"https?://", css, flags=re.IGNORECASE), "External http(s):// URL is forbidden"
    assert not re.search(r"url\(\s*['\"]?//", css, flags=re.IGNORECASE), "Protocol-relative url(//...) is forbidden"


@pytest.mark.parametrize(
    "selector",
    [
        ".tm-grid",
        ".tm-panel",
        ".tm-kpi-row",
        ".tm-split",
        ".tm-toolbar",
        ".tm-touch-target",
        ".tm-sr-only",
        ".tm-skip-link",
    ],
)
def test_required_command_center_classes_present(selector: str) -> None:
    cleaned = _strip_comments_and_strings(_read_css())
    pattern = rf"{re.escape(selector)}(?=[\s,.:>\[{{])"
    assert re.search(pattern, cleaned), f"Required class {selector!r} not found"


def test_responsive_breakpoints_desktop_tablet_mobile() -> None:
    css = _read_css()

    desktop_blocks = _extract_media_blocks(css, r"min-width\s*:\s*1200px")
    assert desktop_blocks, "Desktop breakpoint (@media (min-width: 1200px)) missing"

    tablet_blocks = _extract_media_blocks(
        css, r"min-width\s*:\s*768px.*max-width\s*:\s*1199px"
    )
    assert tablet_blocks, "Tablet breakpoint (@media (min-width: 768px) and (max-width: 1199px)) missing"

    mobile_blocks = _extract_media_blocks(css, r"max-width\s*:\s*767px")
    assert mobile_blocks, "Mobile breakpoint (@media (max-width: 767px)) missing"

    mobile_body = "\n".join(mobile_blocks)
    assert re.search(r"grid-template-columns\s*:\s*1fr\b", mobile_body), (
        "Mobile breakpoint must stack grid containers into a single column (1fr)"
    )


def test_horizontal_scroll_safe_and_grid_shrinking() -> None:
    cleaned = _strip_comments_and_strings(_read_css())
    assert re.search(r"overflow-x\s*:\s*auto\b", cleaned), (
        "Expected horizontal-scroll-safe overflow-x: auto rules for tables/strips"
    )
    assert re.search(r"\.tm-panel\s*\{[^}]*min-width\s*:\s*0\b", cleaned), (
        ".tm-panel must declare min-width: 0 to prevent grid blowout on narrow viewports"
    )


def test_accessible_touch_target_minimum_44px() -> None:
    css = _read_css()
    cleaned = _strip_comments_and_strings(css)

    touch_match = re.search(r"\.tm-touch-target\s*\{([^}]*)\}", cleaned)
    assert touch_match is not None, ".tm-touch-target rule not found"
    touch_body = touch_match.group(1)
    assert re.search(r"min-height\s*:\s*44px\b", touch_body), ".tm-touch-target must enforce min-height: 44px"
    assert re.search(r"min-width\s*:\s*44px\b", touch_body), ".tm-touch-target must enforce min-width: 44px"

    coarse_blocks = _extract_media_blocks(css, r"pointer\s*:\s*coarse")
    mobile_blocks = _extract_media_blocks(css, r"max-width\s*:\s*767px")
    touch_media_body = "\n".join(coarse_blocks + mobile_blocks)
    assert re.search(r"min-height\s*:\s*44px\b", touch_media_body), (
        "Coarse pointer / mobile media query must enforce min-height: 44px"
    )
    assert re.search(r"min-width\s*:\s*44px\b", touch_media_body), (
        "Coarse pointer / mobile media query must enforce min-width: 44px"
    )


def test_focus_visible_rings() -> None:
    cleaned = _strip_comments_and_strings(_read_css())
    focus_blocks = re.findall(r"[^{}]*:focus-visible[^{]*\{([^}]*)\}", cleaned)
    assert focus_blocks, "Expected :focus-visible rules"
    combined = "\n".join(focus_blocks)
    assert re.search(r"outline\s*:\s*2px\s+solid\b", combined), (
        "Expected high-visibility :focus-visible outline: 2px solid ..."
    )
    assert re.search(r"outline-offset\s*:\s*2px\b", combined), (
        "Expected :focus-visible outline-offset: 2px"
    )


def test_prefers_reduced_motion_disables_motion() -> None:
    blocks = _extract_media_blocks(_read_css(), r"prefers-reduced-motion\s*:\s*reduce")
    assert blocks, "@media (prefers-reduced-motion: reduce) block missing"
    body = "\n".join(blocks)
    assert re.search(r"transition\s*:\s*none|transition-duration\s*:\s*0\.01ms", body), (
        "prefers-reduced-motion block must disable transitions"
    )
    assert re.search(r"animation\s*:\s*none|animation-duration\s*:\s*0\.01ms", body), (
        "prefers-reduced-motion block must disable animations"
    )


def test_prefers_contrast_and_forced_colors() -> None:
    css = _read_css()

    contrast_blocks = _extract_media_blocks(css, r"prefers-contrast\s*:\s*more")
    assert contrast_blocks, "@media (prefers-contrast: more) block missing"
    contrast_body = "\n".join(contrast_blocks)
    assert re.search(r"border-width\s*:\s*2px|border\s*:\s*2px", contrast_body), (
        "prefers-contrast: more should strengthen borders"
    )
    assert re.search(r"outline\s*:\s*[23]px\s+solid", contrast_body), (
        "prefers-contrast: more should strengthen focus indicators"
    )

    forced_blocks = _extract_media_blocks(css, r"forced-colors\s*:\s*active")
    assert forced_blocks, "@media (forced-colors: active) block missing"
    forced_body = "\n".join(forced_blocks)
    assert re.search(r"\b(CanvasText|Highlight|ButtonText)\b", forced_body), (
        "forced-colors: active should reference system color keywords"
    )


def test_print_media_hides_toolbars_and_skip_links() -> None:
    blocks = _extract_media_blocks(_read_css(), r"\bprint\b")
    assert blocks, "@media print block missing"
    body = "\n".join(blocks)
    assert ".tm-toolbar" in body, "@media print must style/hide .tm-toolbar"
    assert ".tm-skip-link" in body, "@media print must style/hide .tm-skip-link"
    assert re.search(r"display\s*:\s*none\b", body), (
        "@media print must hide interactive toolbars and skip links with display: none"
    )
