"""Stdlib-only AST architectural boundary enforcement suite.

Enforces clean unidirectional dependency boundaries across repository packages
without importing heavy runtime dependencies (cv2, PyYAML, torch, ultralytics,
or YOLO weights).
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent

# `core/security.py` intentionally hosts the Flask auth/CSRF/session decorators.
# All other `core/` modules (persistence, config, logging, utilities) must remain
# completely decoupled from Flask and HTTP presentation.
CORE_FLASK_ALLOWLIST: frozenset[str] = frozenset({"security.py"})

_TRY_NODES = (ast.Try, ast.TryStar) if hasattr(ast, "TryStar") else (ast.Try,)
_MATCH_NODES = (ast.Match,) if hasattr(ast, "Match") else ()


def _collect_top_level_imports(statements: list[ast.stmt], found: set[str]) -> None:
    """Recursively collect imports executed at module import time.

    Descends into module-level control flow and class bodies, while skipping
    function and method bodies so lazy imports (e.g. optional rendering helpers)
    are not treated as module top-level imports.
    """
    for node in statements:
        if isinstance(node, ast.Import):
            for alias in node.names:
                found.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            # Capture absolute imports (level == 0) and parent-relative
            # cross-package imports (level >= 2); ignore intra-package
            # relative imports (level == 1, e.g. `from .smart_signal import ...`).
            if node.module and (node.level == 0 or node.level >= 2):
                found.add(node.module.split(".")[0])
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        elif isinstance(node, (ast.If, ast.For, ast.AsyncFor, ast.While)):
            _collect_top_level_imports(node.body, found)
            _collect_top_level_imports(node.orelse, found)
        elif isinstance(node, (ast.With, ast.AsyncWith, ast.ClassDef)):
            _collect_top_level_imports(node.body, found)
        elif isinstance(node, _TRY_NODES):
            _collect_top_level_imports(node.body, found)
            for handler in node.handlers:
                _collect_top_level_imports(handler.body, found)
            _collect_top_level_imports(node.orelse, found)
            _collect_top_level_imports(node.finalbody, found)
        elif _MATCH_NODES and isinstance(node, _MATCH_NODES):
            for case in node.cases:
                _collect_top_level_imports(case.body, found)


def extract_top_level_imports(path: Path) -> set[str]:
    """Parse a Python source file with AST and return top-level imported root names.

    Handles both ``import X`` / ``import X.Y`` and ``from X.Y import Z`` forms.
    """
    source = path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(path))
    imports: set[str] = set()
    _collect_top_level_imports(tree.body, imports)
    return imports


def _iter_package_modules(package: str) -> list[Path]:
    pkg_dir = REPO_ROOT / package
    assert pkg_dir.is_dir(), f"Expected package directory does not exist: {pkg_dir}"
    modules = sorted(pkg_dir.rglob("*.py"))
    assert modules, f"No Python modules found under {pkg_dir}"
    return modules


def _find_violations(
    package: str,
    forbidden: set[str] | frozenset[str],
    *,
    allowlist: frozenset[str] = frozenset(),
) -> dict[str, list[str]]:
    pkg_dir = REPO_ROOT / package
    violations: dict[str, list[str]] = {}
    for module_path in _iter_package_modules(package):
        rel_in_pkg = module_path.relative_to(pkg_dir).as_posix()
        if rel_in_pkg in allowlist:
            continue
        imports = extract_top_level_imports(module_path)
        bad = sorted(imports & set(forbidden))
        if bad:
            violations[module_path.relative_to(REPO_ROOT).as_posix()] = bad
    return violations


# ---------------------------------------------------------------------------
# Repository architectural boundary checks
# ---------------------------------------------------------------------------


def test_core_modules_never_import_dashboard() -> None:
    """No module under `core/` may depend on the `dashboard` presentation layer."""
    violations = _find_violations("core", {"dashboard"})
    assert not violations, f"core/ modules must not import dashboard: {violations}"


def test_core_modules_never_import_flask() -> None:
    """Core persistence/config/utility modules must stay decoupled from `flask`."""
    core_dir = REPO_ROOT / "core"
    for allowed in CORE_FLASK_ALLOWLIST:
        assert (core_dir / allowed).is_file(), f"Stale allowlist entry: core/{allowed}"

    violations = _find_violations("core", {"flask"}, allowlist=CORE_FLASK_ALLOWLIST)
    assert not violations, f"Non-middleware core/ modules must not import flask: {violations}"


def test_signal_control_modules_remain_pure() -> None:
    """`signal_control/` must stay pure and headless-testable (no HTTP/CV/ML top-level imports)."""
    forbidden = {"dashboard", "flask", "cv2", "ultralytics"}
    violations = _find_violations("signal_control", forbidden)
    assert not violations, f"signal_control/ modules have forbidden top-level imports: {violations}"


def test_core_modules_never_import_ml_frameworks() -> None:
    """`core/` modules must never import `ultralytics` or `torch` at module top level."""
    violations = _find_violations("core", {"ultralytics", "torch"})
    assert not violations, f"core/ modules must not import ultralytics or torch: {violations}"


@pytest.mark.parametrize("package", ["core", "signal_control", "detection", "dashboard"])
def test_production_packages_never_import_pytest(package: str) -> None:
    """Production packages must not import `pytest` at module top level."""
    violations = _find_violations(package, {"pytest"})
    assert not violations, f"{package}/ modules must not import pytest: {violations}"


# ---------------------------------------------------------------------------
# Unit tests for extract_top_level_imports()
# ---------------------------------------------------------------------------


def test_extract_top_level_imports_parses_import_and_from_forms(tmp_path: Path) -> None:
    sample = tmp_path / "valid_module.py"
    sample.write_text(
        "\n".join(
            [
                "from __future__ import annotations",
                "import json",
                "import os.path as osp, collections.abc",
                "from pathlib import Path",
                "from urllib.parse import urlsplit",
                "from .local_helper import helper_fn",
                "from . import sibling",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    imports = extract_top_level_imports(sample)
    assert imports == {"__future__", "json", "os", "collections", "pathlib", "urllib"}
    assert imports.isdisjoint({"dashboard", "flask", "cv2", "ultralytics", "torch", "pytest"})


def test_extract_top_level_imports_detects_forbidden_violations(tmp_path: Path) -> None:
    violating = tmp_path / "violating_module.py"
    violating.write_text(
        "\n".join(
            [
                "import flask",
                "import cv2 as opencv",
                "from dashboard.app import create_app",
                "from ultralytics.models import YOLO",
                "from ..dashboard import worker",
                "import torch.nn as nn",
                "import pytest",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    imports = extract_top_level_imports(violating)
    expected_violations = {"flask", "cv2", "dashboard", "ultralytics", "torch", "pytest"}
    assert expected_violations.issubset(imports)


def test_extract_top_level_imports_handles_control_flow_and_ignores_function_locals(
    tmp_path: Path,
) -> None:
    sample = tmp_path / "guarded_module.py"
    sample.write_text(
        "\n".join(
            [
                "import sys",
                "if sys.platform != 'win32':",
                "    import posixpath",
                "else:",
                "    import ntpath",
                "try:",
                "    from flask import Flask",
                "except ImportError:",
                "    import logging",
                "",
                "def lazy_render():",
                "    import cv2",
                "    from ultralytics import YOLO",
                "    return cv2, YOLO",
                "",
                "class Controller:",
                "    def draw(self):",
                "        import torch",
                "        return torch",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    imports = extract_top_level_imports(sample)
    assert imports == {"sys", "posixpath", "ntpath", "flask", "logging"}
    assert "cv2" not in imports
    assert "ultralytics" not in imports
    assert "torch" not in imports
