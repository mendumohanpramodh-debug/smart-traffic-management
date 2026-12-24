"""Pure-Python stdlib tests verifying mypy.ini and the Typecheck workflow."""

from __future__ import annotations

import configparser
from pathlib import Path
import re

REPO_ROOT = Path(__file__).resolve().parent.parent
MYPY_INI = REPO_ROOT / "mypy.ini"
WORKFLOW_FILE = REPO_ROOT / ".github" / "workflows" / "typecheck.yml"


def _load_mypy_config() -> configparser.ConfigParser:
    parser = configparser.ConfigParser()
    read_files = parser.read(MYPY_INI, encoding="utf-8")
    assert read_files == [str(MYPY_INI)], f"Failed to read {MYPY_INI}"
    return parser


def test_mypy_ini_exists_and_parses() -> None:
    assert MYPY_INI.is_file(), "mypy.ini must exist at repository root"
    cfg = _load_mypy_config()
    assert cfg.has_section("mypy")


def test_mypy_global_options() -> None:
    cfg = _load_mypy_config()
    section = cfg["mypy"]

    assert section.get("python_version") == "3.11"
    assert cfg.getboolean("mypy", "warn_return_any") is True
    assert cfg.getboolean("mypy", "warn_unused_configs") is True
    assert cfg.getboolean("mypy", "warn_redundant_casts") is True
    assert cfg.getboolean("mypy", "warn_unused_ignores") is True
    assert cfg.getboolean("mypy", "no_implicit_optional") is True
    assert cfg.getboolean("mypy", "check_untyped_defs") is True
    assert cfg.getboolean("mypy", "show_error_codes") is True
    assert cfg.getboolean("mypy", "pretty") is True


def test_mypy_third_party_ignore_missing_imports() -> None:
    cfg = _load_mypy_config()
    expected_modules = (
        "cv2.*",
        "ultralytics.*",
        "numpy.*",
        "torch.*",
        "werkzeug.*",
        "flask.*",
    )
    for module in expected_modules:
        section_name = f"mypy-{module}"
        assert cfg.has_section(section_name), f"Missing [{section_name}] section"
        assert cfg.getboolean(section_name, "ignore_missing_imports") is True


def test_mypy_strict_module_overrides() -> None:
    cfg = _load_mypy_config()
    for module in ("core.*", "signal_control.*"):
        section_name = f"mypy-{module}"
        assert cfg.has_section(section_name), f"Missing [{section_name}] override"
        assert cfg.getboolean(section_name, "disallow_untyped_defs") is True
        assert cfg.getboolean(section_name, "disallow_incomplete_defs") is True


def test_typecheck_workflow_exists_and_is_configured() -> None:
    assert WORKFLOW_FILE.is_file(), ".github/workflows/typecheck.yml must exist"
    content = WORKFLOW_FILE.read_text(encoding="utf-8")

    assert re.search(r"^name:\s*Typecheck\s*$", content, re.MULTILINE)
    assert re.search(r"^\s*pull_request:\s*$", content, re.MULTILINE)
    assert re.search(r"^\s*workflow_dispatch:\s*$", content, re.MULTILINE)

    # Least-privilege permissions: contents: read
    assert re.search(
        r"^permissions:\s*\n\s+contents:\s*read\s*$",
        content,
        re.MULTILINE,
    )

    # Concurrency group with cancel-in-progress
    assert re.search(r"^concurrency:\s*$", content, re.MULTILINE)
    assert re.search(r"^\s+cancel-in-progress:\s*true\s*$", content, re.MULTILINE)

    # Python 3.11 and mypy invocation referencing mypy.ini
    assert re.search(r'python-version:\s*["\']?3\.11["\']?', content)
    assert "mypy" in content
    assert "mypy.ini" in content
    assert re.search(r"mypy\s+--config-file\s+mypy\.ini", content)
