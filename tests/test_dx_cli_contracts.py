"""Self-contained CLI & script contract tests for ``scripts/*.py``.

This test module is intentionally isolated from optional runtime dependencies
(no ``cv2``, ``PyYAML``, or YOLO weights) and does not depend on ``conftest.py``.
It dynamically discovers all Python files under ``scripts/*.py`` and verifies:

1. Clean AST parsing (``ast.parse``) and bytecode compilation (``compile``).
2. Working ``--help`` CLI output for scripts that define ``argparse.ArgumentParser``
   (skipping gracefully only when an optional uninstalled third-party package is
   missing at module import time).
3. Zero hardcoded credentials/secrets (AWS access keys, GitHub tokens, PEM
   private key headers).
4. Presence of a module docstring or leading ``#!`` / header comment explaining
   each script's purpose.
"""

from __future__ import annotations

import ast
import re
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
SCRIPT_PATHS: list[Path] = sorted(SCRIPTS_DIR.glob("*.py"))

# Local repository packages whose absence would indicate a broken import path
# rather than an optional uninstalled third-party dependency.
LOCAL_PACKAGES = frozenset({"core", "detection", "signal_control", "dashboard", "scripts"})

SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("AWS Access Key ID", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("GitHub Token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9_]{20,}|github_pat_[A-Za-z0-9_]{20,})\b")),
    ("Private Key Header", re.compile(r"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----")),
)

MODULE_NOT_FOUND_RE = re.compile(r"ModuleNotFoundError:\s+No module named ['\"]([^'\"]+)['\"]")


def _read_script(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _uses_argument_parser(tree: ast.AST) -> bool:
    """Return True if *tree* instantiates ``argparse.ArgumentParser``."""
    argparse_modules: set[str] = set()
    parser_names: set[str] = set()

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "argparse":
                    argparse_modules.add(alias.asname or alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module == "argparse":
            for alias in node.names:
                if alias.name == "ArgumentParser":
                    parser_names.add(alias.asname or alias.name)
                elif alias.name == "*":
                    parser_names.add("ArgumentParser")

    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if (
            isinstance(func, ast.Attribute)
            and func.attr == "ArgumentParser"
            and isinstance(func.value, ast.Name)
            and func.value.id in argparse_modules
        ):
            return True
        if isinstance(func, ast.Name) and func.id in parser_names:
            return True
    return False


def _find_hardcoded_secrets(source: str) -> list[tuple[str, int]]:
    """Return ``(pattern_label, line_number)`` matches for hardcoded secrets."""
    findings: list[tuple[str, int]] = []
    for lineno, line in enumerate(source.splitlines(), start=1):
        for label, pattern in SECRET_PATTERNS:
            if pattern.search(line):
                findings.append((label, lineno))
    return findings


def _has_docstring_or_header_comment(source: str, tree: ast.Module) -> bool:
    """Return True if the module has a docstring or leading shebang/header comment."""
    if (ast.get_docstring(tree) or "").strip():
        return True

    for raw_line in source.splitlines():
        stripped = raw_line.strip()
        if not stripped:
            continue
        if stripped.startswith("#!"):
            return True
        if stripped.startswith("#"):
            comment_body = stripped.lstrip("#").strip()
            if comment_body:
                return True
            continue
        # Reached the first executable statement without finding a header comment.
        break
    return False


def _missing_optional_third_party_package(stderr: str) -> str | None:
    """Extract missing top-level third-party package from a ModuleNotFoundError."""
    match = MODULE_NOT_FOUND_RE.search(stderr)
    if not match:
        return None
    top_level = match.group(1).split(".")[0]
    if top_level in LOCAL_PACKAGES or top_level in sys.stdlib_module_names:
        return None
    return top_level


def _discover_argparse_scripts() -> list[Path]:
    discovered: list[Path] = []
    for path in SCRIPT_PATHS:
        try:
            tree = ast.parse(_read_script(path), filename=str(path))
        except SyntaxError:
            continue
        if _uses_argument_parser(tree):
            discovered.append(path)
    return discovered


ARGPARSE_SCRIPT_PATHS: list[Path] = _discover_argparse_scripts()


def test_scripts_directory_has_discoverable_python_scripts() -> None:
    assert SCRIPTS_DIR.is_dir(), f"Expected scripts directory at {SCRIPTS_DIR}"
    assert SCRIPT_PATHS, f"No Python scripts found under {SCRIPTS_DIR}"
    assert ARGPARSE_SCRIPT_PATHS, f"No argparse-based CLI scripts found under {SCRIPTS_DIR}"


@pytest.mark.parametrize("script_path", SCRIPT_PATHS, ids=lambda p: p.name)
def test_script_parses_and_compiles_cleanly(script_path: Path) -> None:
    source = _read_script(script_path)
    tree = ast.parse(source, filename=str(script_path))
    assert isinstance(tree, ast.Module)

    code_obj = compile(source, str(script_path), "exec")
    assert code_obj is not None


@pytest.mark.parametrize("script_path", ARGPARSE_SCRIPT_PATHS, ids=lambda p: p.name)
def test_argparse_script_exposes_working_help_flag(script_path: Path) -> None:
    try:
        result = subprocess.run(
            [sys.executable, str(script_path), "--help"],
            capture_output=True,
            text=True,
            timeout=10,
            cwd=str(REPO_ROOT),
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        pytest.fail(f"{script_path.name} --help timed out after {exc.timeout}s")

    if result.returncode != 0:
        missing_pkg = _missing_optional_third_party_package(result.stderr)
        if missing_pkg is not None:
            pytest.skip(
                f"{script_path.name} requires optional uninstalled third-party package "
                f"'{missing_pkg}' at import time"
            )
        pytest.fail(
            f"{script_path.name} --help exited with code {result.returncode}\n"
            f"stdout:\n{result.stdout}\n"
            f"stderr:\n{result.stderr}"
        )

    assert "usage:" in result.stdout.lower(), (
        f"{script_path.name} --help exited 0 but did not print usage text:\n{result.stdout}"
    )


@pytest.mark.parametrize("script_path", SCRIPT_PATHS, ids=lambda p: p.name)
def test_script_contains_no_hardcoded_secrets(script_path: Path) -> None:
    source = _read_script(script_path)
    findings = _find_hardcoded_secrets(source)
    assert not findings, (
        f"Potential hardcoded secret(s) detected in {script_path.name}: "
        + ", ".join(f"{label} (line {lineno})" for label, lineno in findings)
    )


@pytest.mark.parametrize("script_path", SCRIPT_PATHS, ids=lambda p: p.name)
def test_script_has_module_docstring_or_header_comment(script_path: Path) -> None:
    source = _read_script(script_path)
    tree = ast.parse(source, filename=str(script_path))
    assert _has_docstring_or_header_comment(source, tree), (
        f"{script_path.name} must include a module docstring or leading '#!' / header comment "
        "explaining its purpose"
    )


def test_contract_helpers_detect_violations() -> None:
    # Verify AST argparse detection covers direct and aliased usage.
    assert _uses_argument_parser(ast.parse("import argparse\np = argparse.ArgumentParser()\n"))
    assert _uses_argument_parser(ast.parse("from argparse import ArgumentParser as AP\np = AP()\n"))
    assert not _uses_argument_parser(ast.parse("import sys\nprint(sys.argv)\n"))

    # Verify secret scanner detects AWS, GitHub, and PEM private key patterns
    # (constructed dynamically to avoid embedding secret literals in source).
    fake_aws = "AKIA" + "0123456789ABCDEF"
    fake_ghp = "ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2"
    fake_pem = "-----BEGIN " + "RSA PRIVATE KEY-----"
    assert _find_hardcoded_secrets(f"KEY = '{fake_aws}'\n") == [("AWS Access Key ID", 1)]
    assert _find_hardcoded_secrets(f"TOKEN = '{fake_ghp}'\n") == [("GitHub Token", 1)]
    assert _find_hardcoded_secrets(f"{fake_pem}\n") == [("Private Key Header", 1)]
    assert _find_hardcoded_secrets("NORMAL_VALUE = 'safe'\n") == []

    # Verify docstring/header comment detection.
    undocumented = "import sys\nprint('hi')\n"
    assert not _has_docstring_or_header_comment(undocumented, ast.parse(undocumented))
    shebang_only = "#!/usr/bin/env python3\nimport sys\n"
    assert _has_docstring_or_header_comment(shebang_only, ast.parse(shebang_only))
    comment_header = "# Utility script for checking status.\nimport sys\n"
    assert _has_docstring_or_header_comment(comment_header, ast.parse(comment_header))
    docstring_header = '"""Utility script."""\nimport sys\n'
    assert _has_docstring_or_header_comment(docstring_header, ast.parse(docstring_header))
