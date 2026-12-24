"""Pure-Python tests validating the PWA Web App Manifest and SVG app icon."""

from __future__ import annotations

import json
import re
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
STATIC_DIR = ROOT / "dashboard" / "static"
MANIFEST_PATH = STATIC_DIR / "manifest.webmanifest"
ICON_PATH = STATIC_DIR / "icons" / "traffic-icon.svg"

HEX_COLOR_RE = re.compile(r"^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})$")
EXTERNAL_URL_RE = re.compile(r"(?:https?://|//)", re.IGNORECASE)
SVG_XMLNS = "http://www.w3.org/2000/svg"


def _local_name(tag: str) -> str:
    """Strip XML namespace prefix from an ElementTree tag name."""
    return tag.rsplit("}", 1)[-1].lower()


def _load_manifest() -> dict:
    assert MANIFEST_PATH.is_file(), f"Missing manifest: {MANIFEST_PATH}"
    return json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))


def test_manifest_valid_json_and_required_fields() -> None:
    manifest = _load_manifest()

    required_fields = (
        "name",
        "short_name",
        "description",
        "start_url",
        "scope",
        "display",
        "orientation",
        "theme_color",
        "background_color",
        "icons",
        "categories",
    )
    for field in required_fields:
        assert field in manifest, f"Manifest missing required field: {field}"

    assert manifest["name"] == "Smart Traffic Management Command Center"
    assert manifest["short_name"] == "SmartTraffic"
    assert isinstance(manifest["description"], str) and manifest["description"].strip()
    assert manifest["start_url"] == "/"
    assert manifest["scope"] == "/"
    assert manifest["display"] == "standalone"
    assert manifest["orientation"] == "any"
    assert manifest["categories"] == ["utilities", "productivity"]


def test_manifest_valid_hex_colors() -> None:
    manifest = _load_manifest()

    for key in ("theme_color", "background_color"):
        value = manifest[key]
        assert isinstance(value, str), f"{key} must be a string"
        assert HEX_COLOR_RE.match(value), f"{key} is not a valid hex color: {value!r}"


def test_manifest_zero_external_urls() -> None:
    raw = MANIFEST_PATH.read_text(encoding="utf-8")
    assert not EXTERNAL_URL_RE.search(raw), "Manifest must not contain external URLs"


def test_manifest_icons_resolve_to_existing_static_files() -> None:
    manifest = _load_manifest()
    icons = manifest["icons"]
    assert isinstance(icons, list) and len(icons) >= 1

    expected_src = "/static/icons/traffic-icon.svg"
    matching = [icon for icon in icons if icon.get("src") == expected_src]
    assert matching, f"Manifest must include icon referencing {expected_src}"
    primary = matching[0]
    assert primary["type"] == "image/svg+xml"
    assert primary["sizes"] == "any"
    assert primary["purpose"] == "any maskable"

    for icon in icons:
        src = icon.get("src", "")
        assert isinstance(src, str) and src, "Each icon must declare a non-empty src"
        if src.startswith("/static/"):
            rel = src.removeprefix("/static/")
            target = (STATIC_DIR / rel).resolve()
            assert target.is_relative_to(STATIC_DIR.resolve()), (
                f"Icon path escapes dashboard/static: {src}"
            )
            assert target.is_file(), f"Icon target does not exist: {target}"


def test_svg_icon_valid_xml_accessible_and_self_contained() -> None:
    assert ICON_PATH.is_file(), f"Missing SVG icon: {ICON_PATH}"
    raw = ICON_PATH.read_text(encoding="utf-8")
    root = ET.fromstring(raw)

    assert _local_name(root.tag) == "svg"
    assert root.attrib.get("viewBox") == "0 0 512 512"

    titles = [el for el in root.iter() if _local_name(el.tag) == "title"]
    assert titles, "SVG icon must include an accessible <title> element"
    assert (titles[0].text or "").strip() == "Smart Traffic Management"

    scripts = [el for el in root.iter() if _local_name(el.tag) == "script"]
    assert not scripts, "SVG icon must not contain <script> elements"

    # Strip the standard W3C SVG namespace declaration before scanning for external URLs.
    sanitized = raw.replace(f'xmlns="{SVG_XMLNS}"', "").replace(f"xmlns='{SVG_XMLNS}'", "")
    assert not EXTERNAL_URL_RE.search(sanitized), (
        "SVG icon must not contain external URLs or CDN references"
    )

    for el in root.iter():
        for attr_name, attr_val in el.attrib.items():
            local_attr = attr_name.rsplit("}", 1)[-1].lower()
            assert not local_attr.startswith("on"), (
                f"SVG icon must not contain inline event handler: {attr_name}"
            )
            if local_attr in {"href", "src"}:
                assert not EXTERNAL_URL_RE.search(attr_val), (
                    f"SVG icon must not contain external {local_attr}: {attr_val}"
                )
