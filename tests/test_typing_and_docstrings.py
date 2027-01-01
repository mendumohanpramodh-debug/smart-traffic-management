"""Stdlib-only AST static code-quality contract tests.

Scans repository Python modules without importing runtime ML or OpenCV
dependencies (zero cv2, PyYAML, or YOLO weights required).
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent

PARSE_DIRS: tuple[str, ...] = (
    "core",
    "signal_control",
    "detection",
    "dashboard",
    "scripts",
)
CORE_APP_DIRS: tuple[str, ...] = (
    "core",
    "signal_control",
    "detection",
    "dashboard",
)
MUTABLE_DEFAULT_DIRS: tuple[str, ...] = (
    "core",
    "signal_control",
)

MUTABLE_LITERAL_NODES = (ast.List, ast.Dict, ast.Set)


def _iter_python_files(root: Path, directories: tuple[str, ...]) -> list[Path]:
    """Return sorted ``.py`` files under the given directories relative to *root*."""
    files: list[Path] = []
    for rel_dir in directories:
        target = root / rel_dir
        if not target.is_dir():
            continue
        for path in sorted(target.rglob("*.py")):
            if "__pycache__" not in path.parts:
                files.append(path)
    return files


def _parse_file(path: Path) -> ast.Module:
    """Read and parse a Python source file with ``ast.parse``."""
    source = path.read_text(encoding="utf-8")
    return ast.parse(source, filename=str(path))


def find_bare_excepts(path: Path) -> list[int]:
    """Return sorted line numbers of bare ``except:`` handlers in *path*."""
    tree = _parse_file(path)
    lines = [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.ExceptHandler) and node.type is None
    ]
    return sorted(lines)


def find_mutable_defaults(path: Path) -> list[tuple[str, int, str]]:
    """Return ``(func_name, lineno, literal_type)`` for mutable default arguments."""
    tree = _parse_file(path)
    findings: list[tuple[str, int, str]] = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        defaults = list(node.args.defaults) + [
            default for default in node.args.kw_defaults if default is not None
        ]
        for default in defaults:
            if isinstance(default, MUTABLE_LITERAL_NODES):
                findings.append((node.name, default.lineno, type(default).__name__))
    return sorted(findings, key=lambda item: (item[1], item[0]))


def find_wildcard_imports(path: Path) -> list[tuple[int, str]]:
    """Return ``(lineno, module)`` for ``from ... import *`` statements in *path*."""
    tree = _parse_file(path)
    findings: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and any(
            alias.name == "*" for alias in node.names
        ):
            module_name = ("." * node.level) + (node.module or "")
            findings.append((node.lineno, module_name))
    return sorted(findings, key=lambda item: item[0])


def test_all_python_modules_parse_cleanly() -> None:
    """Every Python module under core, signal_control, detection, dashboard, and scripts parses cleanly."""
    files = _iter_python_files(REPO_ROOT, PARSE_DIRS)
    assert files, f"Expected Python modules under {PARSE_DIRS}"

    errors: list[str] = []
    for path in files:
        try:
            _parse_file(path)
        except SyntaxError as exc:
            rel = path.relative_to(REPO_ROOT)
            errors.append(f"{rel}:{exc.lineno}: {exc.msg}")

    assert not errors, "Syntax errors found:\n" + "\n".join(errors)


def test_no_bare_except_clauses() -> None:
    """No module under core, signal_control, detection, or dashboard uses bare except:."""
    files = _iter_python_files(REPO_ROOT, CORE_APP_DIRS)
    assert files, f"Expected Python modules under {CORE_APP_DIRS}"

    violations: list[str] = []
    for path in files:
        rel = path.relative_to(REPO_ROOT)
        for lineno in find_bare_excepts(path):
            violations.append(f"{rel}:{lineno}: bare except clause")

    assert not violations, "Bare except clauses found:\n" + "\n".join(violations)


def test_no_mutable_default_arguments() -> None:
    """No function or method in core or signal_control uses list/dict/set literal defaults."""
    files = _iter_python_files(REPO_ROOT, MUTABLE_DEFAULT_DIRS)
    assert files, f"Expected Python modules under {MUTABLE_DEFAULT_DIRS}"

    violations: list[str] = []
    for path in files:
        rel = path.relative_to(REPO_ROOT)
        for func_name, lineno, literal_type in find_mutable_defaults(path):
            violations.append(
                f"{rel}:{lineno}: {func_name}() uses mutable {literal_type} default"
            )

    assert not violations, "Mutable default arguments found:\n" + "\n".join(violations)


def test_no_wildcard_imports() -> None:
    """No module under core, signal_control, detection, or dashboard uses wildcard imports."""
    files = _iter_python_files(REPO_ROOT, CORE_APP_DIRS)
    assert files, f"Expected Python modules under {CORE_APP_DIRS}"

    violations: list[str] = []
    for path in files:
        rel = path.relative_to(REPO_ROOT)
        for lineno, module in find_wildcard_imports(path):
            violations.append(f"{rel}:{lineno}: from {module} import *")

    assert not violations, "Wildcard imports found:\n" + "\n".join(violations)


# --- Unit tests for synthetic AST detector verification ---


def test_detector_catches_bare_except_on_synthetic_file(tmp_path: Path) -> None:
    bad_file = tmp_path / "bare_except.py"
    bad_file.write_text(
        "def risky():\n"
        "    try:\n"
        "        return 1 / 0\n"
        "    except:\n"
        "        return 0\n",
        encoding="utf-8",
    )
    assert find_bare_excepts(bad_file) == [4]

    good_file = tmp_path / "typed_except.py"
    good_file.write_text(
        "def safe():\n"
        "    try:\n"
        "        return 1 / 0\n"
        "    except ZeroDivisionError:\n"
        "        return 0\n"
        "    except Exception:\n"
        "        return -1\n",
        encoding="utf-8",
    )
    assert find_bare_excepts(good_file) == []


def test_detector_catches_mutable_defaults_on_synthetic_file(tmp_path: Path) -> None:
    bad_file = tmp_path / "mutable_defaults.py"
    bad_file.write_text(
        "def f(x=[]):\n"
        "    return x\n\n"
        "def g(y={}):\n"
        "    return y\n\n"
        "def h(*, z={1, 2}):\n"
        "    return z\n\n"
        "async def m(items=[]):\n"
        "    return items\n",
        encoding="utf-8",
    )
    assert find_mutable_defaults(bad_file) == [
        ("f", 1, "List"),
        ("g", 4, "Dict"),
        ("h", 7, "Set"),
        ("m", 10, "List"),
    ]

    good_file = tmp_path / "immutable_defaults.py"
    good_file.write_text(
        "def f(x=None, y=(), z=0, label='ok'):\n"
        "    return x, y, z, label\n",
        encoding="utf-8",
    )
    assert find_mutable_defaults(good_file) == []


def test_detector_catches_wildcard_imports_on_synthetic_file(tmp_path: Path) -> None:
    bad_file = tmp_path / "wildcard_import.py"
    bad_file.write_text(
        "from os import *\n"
        "from .helpers import *\n",
        encoding="utf-8",
    )
    assert find_wildcard_imports(bad_file) == [(1, "os"), (2, ".helpers")]

    good_file = tmp_path / "explicit_import.py"
    good_file.write_text(
        "from pathlib import Path\n"
        "import ast\n",
        encoding="utf-8",
    )
    assert find_wildcard_imports(good_file) == []


def test_parse_helper_raises_on_invalid_syntax(tmp_path: Path) -> None:
    broken_file = tmp_path / "broken.py"
    broken_file.write_text("def broken(:\n    pass\n", encoding="utf-8")
    with pytest.raises(SyntaxError):
        _parse_file(broken_file)
