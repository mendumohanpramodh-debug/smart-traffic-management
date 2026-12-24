"""Stdlib-only WCAG 2.2 AA static HTML/ARIA/CSS accessibility audit suite.

Scans all HTML templates in ``dashboard/templates/`` and all stylesheets in
``dashboard/static/css/`` using only Python's standard library and ``pytest``
(no ``cv2``, ``PyYAML``, Flask app boot, or YOLO model weights).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path
import re

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
TEMPLATES_DIR = REPO_ROOT / "dashboard" / "templates"
CSS_DIR = REPO_ROOT / "dashboard" / "static" / "css"

ALL_TEMPLATES = sorted(TEMPLATES_DIR.glob("*.html"))
ALL_CSS_FILES = sorted(CSS_DIR.glob("*.css"))

_EXTENDS_RE = re.compile(r"\{%-?\s*extends\s+['\"]([^'\"]+)['\"]\s*-?%\}")
_CSS_COMMENT_RE = re.compile(r"/\*.*?\*/", re.DOTALL)
_USER_SCALABLE_DISABLED_RE = re.compile(
    r"(?:^|[,;\s])user-scalable\s*=\s*(?:no|0)(?:$|[,;\s])",
    re.IGNORECASE,
)
_MAX_SCALE_RE = re.compile(
    r"(?:^|[,;\s])maximum-scale\s*=\s*([0-9]*\.?[0-9]+)",
    re.IGNORECASE,
)
_FONT_SIZE_PX_RE = re.compile(r"^([0-9]*\.?[0-9]+)px$", re.IGNORECASE)
_LINE_HEIGHT_RE = re.compile(r"^([0-9]*\.?[0-9]+)$")
_REDUCED_MOTION_RE = re.compile(
    r"@media[^{]*\(\s*prefers-reduced-motion\s*:\s*reduce\s*\)\s*\{((?:[^{}]|\{[^{}]*\})*)\}",
    re.IGNORECASE | re.DOTALL,
)


@dataclass
class ButtonRecord:
    """Captured ``<button>`` element metadata for accessible-name auditing."""

    attrs: dict[str, str | None]
    visible_text: str
    child_img_alts: list[str] = field(default_factory=list)

    def has_accessible_name(self) -> bool:
        if self.visible_text.strip():
            return True
        if (self.attrs.get("aria-label") or "").strip():
            return True
        if (self.attrs.get("aria-labelledby") or "").strip():
            return True
        return any(alt.strip() for alt in self.child_img_alts)


@dataclass
class HTMLAuditResult:
    """Structured WCAG 2.2 AA static audit output for an HTML document."""

    has_html_tag: bool = False
    html_lang: str | None = None
    has_title_tag: bool = False
    title_text: str = ""
    viewport_contents: list[str] = field(default_factory=list)
    viewport_zoom_violations: list[str] = field(default_factory=list)
    images: list[dict[str, str | None]] = field(default_factory=list)
    images_missing_alt: list[dict[str, str | None]] = field(default_factory=list)
    buttons: list[ButtonRecord] = field(default_factory=list)
    unlabeled_buttons: list[ButtonRecord] = field(default_factory=list)
    positive_tabindexes: list[tuple[str, int, dict[str, str | None]]] = field(
        default_factory=list
    )
    has_main_landmark: bool = False
    main_ids: set[str] = field(default_factory=set)


class WCAGHTMLAuditor(HTMLParser):
    """Stdlib ``HTMLParser`` auditor for WCAG 2.2 AA static markup checks."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.result = HTMLAuditResult()
        self._in_title = False
        self._title_parts: list[str] = []
        self._button_stack: list[dict[str, object]] = []
        self._aria_hidden_depth = 0
        self._aria_hidden_tag_stack: list[tuple[str, bool]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_lower = tag.lower()
        attr_map = {k.lower(): v for k, v in attrs}

        is_aria_hidden = (attr_map.get("aria-hidden") or "").strip().lower() == "true"
        void_tags = {
            "area", "base", "br", "col", "embed", "hr", "img", "input",
            "link", "meta", "param", "source", "track", "wbr",
        }
        if tag_lower not in void_tags:
            self._aria_hidden_tag_stack.append((tag_lower, is_aria_hidden))
            if is_aria_hidden:
                self._aria_hidden_depth += 1

        if tag_lower == "html":
            self.result.has_html_tag = True
            self.result.html_lang = attr_map.get("lang")

        if tag_lower == "title":
            self._in_title = True
            self._title_parts = []
            self.result.has_title_tag = True

        if tag_lower == "meta":
            name = (attr_map.get("name") or "").strip().lower()
            if name == "viewport":
                content = attr_map.get("content") or ""
                self.result.viewport_contents.append(content)
                if _viewport_disables_zoom(content):
                    self.result.viewport_zoom_violations.append(content)

        if tag_lower == "img":
            self.result.images.append(attr_map)
            if "alt" not in attr_map or attr_map["alt"] is None:
                self.result.images_missing_alt.append(attr_map)
            elif self._button_stack and not is_aria_hidden and self._aria_hidden_depth == 0:
                alts = self._button_stack[-1]["child_img_alts"]
                assert isinstance(alts, list)
                alts.append(attr_map["alt"])

        if tag_lower == "button":
            self._button_stack.append(
                {"attrs": attr_map, "text_parts": [], "child_img_alts": []}
            )

        if "tabindex" in attr_map and attr_map["tabindex"] is not None:
            raw_tabindex = attr_map["tabindex"].strip()
            try:
                tabindex_val = int(raw_tabindex)
            except ValueError:
                tabindex_val = 0
            if tabindex_val > 0:
                self.result.positive_tabindexes.append((tag_lower, tabindex_val, attr_map))

        role = (attr_map.get("role") or "").strip().lower()
        if tag_lower == "main" or role == "main":
            self.result.has_main_landmark = True
            elem_id = (attr_map.get("id") or "").strip()
            if elem_id:
                self.result.main_ids.add(elem_id)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        # Delegate to handle_starttag; void tags are already not pushed onto stacks.
        tag_lower = tag.lower()
        self.handle_starttag(tag, attrs)
        if tag_lower == "button" and self._button_stack:
            self._close_button()
        elif self._aria_hidden_tag_stack and self._aria_hidden_tag_stack[-1][0] == tag_lower:
            _, was_hidden = self._aria_hidden_tag_stack.pop()
            if was_hidden:
                self._aria_hidden_depth = max(0, self._aria_hidden_depth - 1)

    def handle_endtag(self, tag: str) -> None:
        tag_lower = tag.lower()
        if tag_lower == "title" and self._in_title:
            self._in_title = False
            self.result.title_text = "".join(self._title_parts).strip()

        if tag_lower == "button" and self._button_stack:
            self._close_button()

        for idx in range(len(self._aria_hidden_tag_stack) - 1, -1, -1):
            if self._aria_hidden_tag_stack[idx][0] == tag_lower:
                _, was_hidden = self._aria_hidden_tag_stack.pop(idx)
                if was_hidden:
                    self._aria_hidden_depth = max(0, self._aria_hidden_depth - 1)
                break

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self._title_parts.append(data)
        if self._button_stack and self._aria_hidden_depth == 0:
            parts = self._button_stack[-1]["text_parts"]
            assert isinstance(parts, list)
            parts.append(data)

    def _close_button(self) -> None:
        entry = self._button_stack.pop()
        attrs = entry["attrs"]
        parts = entry["text_parts"]
        alts = entry["child_img_alts"]
        assert isinstance(attrs, dict)
        assert isinstance(parts, list)
        assert isinstance(alts, list)
        record = ButtonRecord(
            attrs=attrs,
            visible_text="".join(parts),
            child_img_alts=alts,
        )
        self.result.buttons.append(record)
        if not record.has_accessible_name():
            self.result.unlabeled_buttons.append(record)


def _viewport_disables_zoom(content: str) -> bool:
    """Return True if a viewport ``content`` string disables or restricts zoom."""
    if _USER_SCALABLE_DISABLED_RE.search(content):
        return True
    match = _MAX_SCALE_RE.search(content)
    if match:
        try:
            if float(match.group(1)) < 2.0:
                return True
        except ValueError:
            return False
    return False


def audit_html(html_text: str) -> HTMLAuditResult:
    """Parse ``html_text`` with ``WCAGHTMLAuditor`` and return its findings."""
    auditor = WCAGHTMLAuditor()
    auditor.feed(html_text)
    auditor.close()
    return auditor.result


def _is_full_page_template(template_text: str) -> bool:
    """Return True for standalone full-page templates (not partials or child templates)."""
    lowered = template_text.lower()
    return "<!doctype html" in lowered or "<html" in lowered


def _extract_parent_template(template_text: str) -> str | None:
    match = _EXTENDS_RE.search(template_text)
    return match.group(1) if match else None


@dataclass
class CSSRule:
    selector: str
    declarations: str


@dataclass
class CSSAuditResult:
    focus_visible_rules: list[CSSRule] = field(default_factory=list)
    focus_rules: list[CSSRule] = field(default_factory=list)
    has_prefers_reduced_motion: bool = False
    reduced_motion_body: str = ""
    body_font_size_px: float | None = None
    body_line_height: float | None = None
    unmitigated_outline_none: list[CSSRule] = field(default_factory=list)


def _parse_css_rules(css_text: str) -> list[CSSRule]:
    """Extract top-level (non-@) CSS rule blocks as ``(selector, declarations)``."""
    cleaned = _CSS_COMMENT_RE.sub("", css_text)
    rules: list[CSSRule] = []
    i = 0
    n = len(cleaned)
    while i < n:
        brace_open = cleaned.find("{", i)
        if brace_open == -1:
            break
        selector = cleaned[i:brace_open].strip()
        depth = 1
        j = brace_open + 1
        while j < n and depth > 0:
            if cleaned[j] == "{":
                depth += 1
            elif cleaned[j] == "}":
                depth -= 1
            j += 1
        body = cleaned[brace_open + 1 : j - 1].strip()
        if selector and not selector.startswith("@"):
            rules.append(CSSRule(selector=selector, declarations=body))
        i = j
    return rules


def _parse_declarations(declarations: str) -> dict[str, str]:
    """Parse a CSS declaration block into a lowercase ``{property: value}`` mapping."""
    parsed: dict[str, str] = {}
    for item in declarations.split(";"):
        if ":" not in item:
            continue
        prop, val = item.split(":", 1)
        prop_clean = prop.strip().lower()
        val_clean = val.strip()
        if prop_clean:
            parsed[prop_clean] = val_clean
    return parsed


def _is_outline_suppressed(decls: dict[str, str]) -> bool:
    val = decls.get("outline")
    if val is None:
        return False
    normalized = re.sub(r"\s*!important\s*$", "", val, flags=re.IGNORECASE).strip().lower()
    return normalized in {"none", "0", "0px", "0rem", "0em"}


def _has_visible_focus_style(decls: dict[str, str]) -> bool:
    if "outline" in decls and not _is_outline_suppressed(decls):
        return True
    box_shadow = decls.get("box-shadow", "").strip().lower()
    if box_shadow and not box_shadow.startswith("none"):
        return True
    for prop in ("border", "border-color", "background", "background-color"):
        val = decls.get(prop, "").strip().lower()
        if val and val not in {"none", "transparent"}:
            return True
    return False


def audit_css(css_text: str, landmark_ids: set[str] | None = None) -> CSSAuditResult:
    """Audit CSS text for WCAG 2.2 AA focus, reduced-motion, and typography rules."""
    result = CSSAuditResult()
    cleaned = _CSS_COMMENT_RE.sub("", css_text)
    rules = _parse_css_rules(cleaned)
    known_landmarks = landmark_ids or set()

    # Collect selectors that provide a visible :focus-within container indicator,
    # and extract body base typography.
    focus_within_containers: set[str] = set()
    for rule in rules:
        decls = _parse_declarations(rule.declarations)
        selector_parts = [part.strip() for part in rule.selector.split(",")]

        if any(sel.lower() == "body" for sel in selector_parts):
            if "font-size" in decls:
                fs_match = _FONT_SIZE_PX_RE.match(decls["font-size"].strip())
                if fs_match:
                    result.body_font_size_px = float(fs_match.group(1))
            if "line-height" in decls:
                lh_match = _LINE_HEIGHT_RE.match(decls["line-height"].strip())
                if lh_match:
                    result.body_line_height = float(lh_match.group(1))

        if not _has_visible_focus_style(decls):
            continue
        for sel in selector_parts:
            if ":focus-visible" in sel:
                result.focus_visible_rules.append(rule)
            if ":focus" in sel:
                result.focus_rules.append(rule)
            if sel.endswith(":focus-within"):
                focus_within_containers.add(sel[: -len(":focus-within")].strip())

    # Check every rule that suppresses outline on :focus / :focus-visible.
    for rule in rules:
        decls = _parse_declarations(rule.declarations)
        if not _is_outline_suppressed(decls):
            continue
        if _has_visible_focus_style(decls):
            continue
        for part in rule.selector.split(","):
            sel = part.strip()
            if ":focus" not in sel:
                continue
            # Allow programmatic focus targets (e.g. <main id="main-content" tabindex="-1">).
            base_sel = re.sub(r":focus(?:-visible|-within)?\b", "", sel).strip()
            if base_sel.startswith("#") and base_sel[1:] in known_landmarks:
                continue
            # Allow descendant inputs whose parent container has a visible :focus-within rule.
            tokens = base_sel.split()
            if len(tokens) >= 2 and tokens[0] in focus_within_containers:
                continue
            result.unmitigated_outline_none.append(CSSRule(selector=sel, declarations=rule.declarations))

    rm_match = _REDUCED_MOTION_RE.search(cleaned)
    if rm_match:
        result.has_prefers_reduced_motion = True
        result.reduced_motion_body = rm_match.group(1).strip()

    return result


def _collect_repo_landmark_ids() -> set[str]:
    ids: set[str] = set()
    for path in ALL_TEMPLATES:
        ids.update(audit_html(path.read_text(encoding="utf-8")).main_ids)
    return ids


# ---------------------------------------------------------------------------
# Repository HTML template WCAG 2.2 AA audit tests
# ---------------------------------------------------------------------------


def test_templates_and_stylesheets_exist() -> None:
    assert ALL_TEMPLATES, f"No HTML templates found under {TEMPLATES_DIR}"
    assert ALL_CSS_FILES, f"No CSS files found under {CSS_DIR}"


@pytest.mark.parametrize("template_path", ALL_TEMPLATES, ids=lambda p: p.name)
def test_full_page_templates_declare_html_lang_title_viewport_and_main(
    template_path: Path,
) -> None:
    text = template_path.read_text(encoding="utf-8")
    parsed = audit_html(text)

    if _is_full_page_template(text):
        assert parsed.has_html_tag, f"{template_path.name} is missing <html>"
        assert parsed.html_lang and parsed.html_lang.strip(), (
            f"{template_path.name} must declare a non-empty <html lang='...'> (WCAG 3.1.1)"
        )
        assert parsed.has_title_tag and parsed.title_text.strip(), (
            f"{template_path.name} must declare a non-empty <title> (WCAG 2.4.2)"
        )
        assert parsed.viewport_contents, (
            f"{template_path.name} must declare <meta name='viewport'>"
        )
        assert not parsed.viewport_zoom_violations, (
            f"{template_path.name} disables zoom in viewport meta (WCAG 1.4.4): "
            f"{parsed.viewport_zoom_violations}"
        )
        assert parsed.has_main_landmark, (
            f"{template_path.name} must contain a <main> or role='main' landmark (WCAG 1.3.1)"
        )
    else:
        parent_name = _extract_parent_template(text)
        if parent_name is not None:
            parent_path = TEMPLATES_DIR / parent_name
            assert parent_path.is_file(), (
                f"{template_path.name} extends missing parent template {parent_name!r}"
            )
            parent_parsed = audit_html(parent_path.read_text(encoding="utf-8"))
            assert parent_parsed.has_main_landmark or parsed.has_main_landmark, (
                f"{template_path.name} (via {parent_name}) lacks a <main> or role='main' landmark"
            )


@pytest.mark.parametrize("template_path", ALL_TEMPLATES, ids=lambda p: p.name)
def test_all_images_have_alt_attribute(template_path: Path) -> None:
    parsed = audit_html(template_path.read_text(encoding="utf-8"))
    assert not parsed.images_missing_alt, (
        f"{template_path.name} has <img> without alt attribute (WCAG 1.1.1): "
        f"{parsed.images_missing_alt}"
    )


@pytest.mark.parametrize("template_path", ALL_TEMPLATES, ids=lambda p: p.name)
def test_all_buttons_have_accessible_name(template_path: Path) -> None:
    parsed = audit_html(template_path.read_text(encoding="utf-8"))
    assert not parsed.unlabeled_buttons, (
        f"{template_path.name} has <button> without text, aria-label, or aria-labelledby "
        f"(WCAG 4.1.2): {[b.attrs for b in parsed.unlabeled_buttons]}"
    )


@pytest.mark.parametrize("template_path", ALL_TEMPLATES, ids=lambda p: p.name)
def test_no_positive_tabindex_antipatterns(template_path: Path) -> None:
    parsed = audit_html(template_path.read_text(encoding="utf-8"))
    assert not parsed.positive_tabindexes, (
        f"{template_path.name} contains positive tabindex anti-patterns (WCAG 2.4.3): "
        f"{parsed.positive_tabindexes}"
    )


# ---------------------------------------------------------------------------
# Repository CSS WCAG 2.2 AA audit tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("css_path", ALL_CSS_FILES, ids=lambda p: p.name)
def test_css_focus_indicators_motion_and_typography(css_path: Path) -> None:
    landmark_ids = _collect_repo_landmark_ids()
    audited = audit_css(css_path.read_text(encoding="utf-8"), landmark_ids=landmark_ids)

    assert audited.focus_visible_rules, (
        f"{css_path.name} must define :focus-visible indicator rules (WCAG 2.4.7 / 2.4.11)"
    )
    assert audited.focus_rules, (
        f"{css_path.name} must define :focus indicator rules (WCAG 2.4.7)"
    )
    assert not audited.unmitigated_outline_none, (
        f"{css_path.name} suppresses focus outlines without a visible fallback (WCAG 2.4.7): "
        f"{[r.selector for r in audited.unmitigated_outline_none]}"
    )
    assert audited.has_prefers_reduced_motion, (
        f"{css_path.name} must include a @media (prefers-reduced-motion: reduce) block (WCAG 2.3.3)"
    )
    assert "none" in audited.reduced_motion_body.lower(), (
        f"{css_path.name} prefers-reduced-motion block should disable animations/transitions"
    )
    assert audited.body_font_size_px is not None and audited.body_font_size_px >= 14.0, (
        f"{css_path.name} body font-size should be >= 14px, got {audited.body_font_size_px}"
    )
    assert audited.body_line_height is not None and audited.body_line_height >= 1.4, (
        f"{css_path.name} body line-height should be >= 1.4, got {audited.body_line_height}"
    )


# ---------------------------------------------------------------------------
# Synthetic unit tests verifying parser detection of WCAG violations
# ---------------------------------------------------------------------------


def test_parser_catches_missing_img_alt() -> None:
    bad_html = '<html><body><main><img src="/feed.jpg"><img src="/ok.jpg" alt=""></main></body></html>'
    result = audit_html(bad_html)
    assert len(result.images) == 2
    assert len(result.images_missing_alt) == 1
    assert result.images_missing_alt[0]["src"] == "/feed.jpg"


def test_parser_catches_positive_tabindex_and_allows_zero_or_negative() -> None:
    html = (
        '<main tabindex="-1">'
        '<button tabindex="0">OK</button>'
        '<a href="#x" tabindex="1">Jump</a>'
        '<input type="text" tabindex="5">'
        "</main>"
    )
    result = audit_html(html)
    assert [(tag, val) for tag, val, _ in result.positive_tabindexes] == [
        ("a", 1),
        ("input", 5),
    ]


@pytest.mark.parametrize(
    "viewport_content",
    [
        "width=device-width, initial-scale=1, user-scalable=no",
        "width=device-width, user-scalable=0",
        "width=device-width, initial-scale=1, maximum-scale=1",
        "width=device-width, initial-scale=1, maximum-scale=1.0",
    ],
)
def test_parser_catches_zoom_disabling_viewport(viewport_content: str) -> None:
    html = (
        f'<!doctype html><html lang="en"><head>'
        f'<meta name="viewport" content="{viewport_content}">'
        f"<title>Demo</title></head><body><main>Hi</main></body></html>"
    )
    result = audit_html(html)
    assert result.viewport_zoom_violations == [viewport_content]


def test_parser_catches_unlabeled_buttons_and_accepts_labeled_buttons() -> None:
    html = (
        "<main>"
        '<button id="empty" type="button"></button>'
        '<button id="icon-only" type="button"><span aria-hidden="true">✕</span></button>'
        '<button id="text-btn" type="button">Submit</button>'
        '<button id="aria-label-btn" type="button" aria-label="Close modal"></button>'
        '<button id="aria-labelledby-btn" type="button" aria-labelledby="lbl-1"></button>'
        "</main>"
    )
    result = audit_html(html)
    assert len(result.buttons) == 5
    unlabeled_ids = [b.attrs.get("id") for b in result.unlabeled_buttons]
    assert unlabeled_ids == ["empty", "icon-only"]


def test_parser_catches_missing_lang_empty_title_and_missing_main() -> None:
    html = "<!doctype html><html><head><title>   </title></head><body><div>No main</div></body></html>"
    result = audit_html(html)
    assert result.has_html_tag is True
    assert result.html_lang is None
    assert result.title_text == ""
    assert result.has_main_landmark is False


def test_css_auditor_catches_unmitigated_outline_none() -> None:
    bad_css = """
    body { font-size: 15px; line-height: 1.5; }
    button:focus { outline: none; }
    a:focus-visible { outline: 2px solid #2dd4bf; }
    """
    audited = audit_css(bad_css)
    assert [r.selector for r in audited.unmitigated_outline_none] == ["button:focus"]
