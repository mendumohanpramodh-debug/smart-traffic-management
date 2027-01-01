"""AST-based cyclomatic complexity and function-length code-health audit CLI.

Scans Python source files using only the Python standard library and reports
functions exceeding configurable cyclomatic complexity or line-length limits.

Usage:
    python scripts/complexity_audit.py
    python scripts/complexity_audit.py core detection --max-complexity 12 --max-lines 80
    python scripts/complexity_audit.py --json
    python scripts/complexity_audit.py --strict
"""

from __future__ import annotations

import argparse
import ast
import json
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Iterator, Sequence

DEFAULT_PATHS: tuple[str, ...] = (
    "core",
    "detection",
    "signal_control",
    "dashboard",
)

IGNORED_DIRS: frozenset[str] = frozenset(
    {
        "__pycache__",
        ".git",
        ".venv",
        "venv",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        "node_modules",
    }
)

_DECISION_NODES: tuple[type[ast.AST], ...] = tuple(
    node_type
    for node_type in (
        ast.If,
        ast.For,
        ast.AsyncFor,
        ast.While,
        ast.ExceptHandler,
        ast.With,
        ast.AsyncWith,
        ast.IfExp,
        ast.Assert,
        getattr(ast, "match_case", None),
        getattr(ast, "MatchCase", None),
    )
    if node_type is not None
)

_SCOPE_BOUNDARY_NODES: tuple[type[ast.AST], ...] = (
    ast.FunctionDef,
    ast.AsyncFunctionDef,
    ast.ClassDef,
)


@dataclass(frozen=True)
class FunctionMetric:
    """Measured complexity and length metrics for a single Python function."""

    file: str
    name: str
    lineno: int
    lines: int
    complexity: int

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation."""
        return {
            "file": self.file,
            "name": self.name,
            "lineno": self.lineno,
            "lines": self.lines,
            "complexity": self.complexity,
        }


def _iter_scope_nodes(root: ast.AST) -> Iterator[ast.AST]:
    """Yield ``root`` and descendants without entering nested defs or classes."""
    yield root
    stack = list(ast.iter_child_nodes(root))
    while stack:
        current = stack.pop()
        if isinstance(current, _SCOPE_BOUNDARY_NODES):
            continue
        yield current
        stack.extend(ast.iter_child_nodes(current))


def compute_cyclomatic_complexity(node: ast.AST) -> int:
    """Compute McCabe cyclomatic complexity for an AST node (starting at 1).

    Counts decision points within the node's own scope:
    ``If``, ``For``, ``AsyncFor``, ``While``, ``ExceptHandler``, ``With``,
    ``AsyncWith``, ``IfExp``, ``Assert``, ``match_case``/``MatchCase`` (when
    present), ``comprehension`` ``if`` filters, and extra ``BoolOp`` operands.
    """
    complexity = 1
    for child in _iter_scope_nodes(node):
        if isinstance(child, _DECISION_NODES):
            complexity += 1
        elif isinstance(child, ast.comprehension):
            complexity += len(child.ifs)
        elif isinstance(child, ast.BoolOp):
            complexity += max(len(child.values) - 1, 0)
    return complexity


def _function_line_count(node: ast.FunctionDef | ast.AsyncFunctionDef) -> int:
    """Return inclusive line count for a function definition node."""
    end_lineno = getattr(node, "end_lineno", None)
    if end_lineno is None or end_lineno < node.lineno:
        return 1
    return end_lineno - node.lineno + 1


def analyze_file(path: Path) -> list[FunctionMetric]:
    """Parse a Python source file and return metrics for all defined functions."""
    file_path = Path(path)
    source = file_path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(file_path))

    metrics: list[FunctionMetric] = []
    file_label = str(file_path)

    def _visit(node: ast.AST, prefix: tuple[str, ...]) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                qualified_name = ".".join((*prefix, child.name))
                metrics.append(
                    FunctionMetric(
                        file=file_label,
                        name=qualified_name,
                        lineno=child.lineno,
                        lines=_function_line_count(child),
                        complexity=compute_cyclomatic_complexity(child),
                    )
                )
                _visit(child, (*prefix, child.name))
            elif isinstance(child, ast.ClassDef):
                _visit(child, (*prefix, child.name))
            else:
                _visit(child, prefix)

    _visit(tree, ())
    metrics.sort(key=lambda m: (m.lineno, m.name))
    return metrics


def _collect_python_files(paths: Iterable[str | Path]) -> list[Path]:
    """Expand files and directories into a deduplicated, sorted list of ``.py`` files."""
    collected: list[Path] = []
    seen: set[Path] = set()

    for raw_path in paths:
        target = Path(raw_path)
        if not target.exists():
            continue
        if target.is_file():
            if target.suffix == ".py":
                resolved = target.resolve()
                if resolved not in seen:
                    seen.add(resolved)
                    collected.append(target)
        elif target.is_dir():
            for py_file in sorted(target.rglob("*.py")):
                if any(part in IGNORED_DIRS for part in py_file.parts):
                    continue
                resolved = py_file.resolve()
                if resolved not in seen:
                    seen.add(resolved)
                    collected.append(py_file)

    return collected


def analyze_paths(
    paths: Iterable[str | Path],
    *,
    max_complexity: int = 15,
    max_lines: int = 100,
) -> dict[str, Any]:
    """Analyze Python files under ``paths`` and return a JSON-serializable summary."""
    py_files = _collect_python_files(paths)
    all_metrics: list[FunctionMetric] = []
    violations: list[dict[str, Any]] = []

    for py_file in py_files:
        file_metrics = analyze_file(py_file)
        all_metrics.extend(file_metrics)
        for metric in file_metrics:
            reasons: list[str] = []
            if metric.complexity > max_complexity:
                reasons.append(f"complexity {metric.complexity} > {max_complexity}")
            if metric.lines > max_lines:
                reasons.append(f"lines {metric.lines} > {max_lines}")
            if reasons:
                entry = metric.to_dict()
                entry["reasons"] = reasons
                violations.append(entry)

    max_complexity_seen = max((m.complexity for m in all_metrics), default=0)
    max_lines_seen = max((m.lines for m in all_metrics), default=0)

    return {
        "files_scanned": len(py_files),
        "functions_scanned": len(all_metrics),
        "max_complexity_seen": max_complexity_seen,
        "max_lines_seen": max_lines_seen,
        "violations": violations,
        "passed": len(violations) == 0,
    }


def _positive_int(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid integer value: {value!r}") from exc
    if parsed < 1:
        raise argparse.ArgumentTypeError("value must be a positive integer (>= 1)")
    return parsed


def build_parser() -> argparse.ArgumentParser:
    """Create the CLI argument parser."""
    parser = argparse.ArgumentParser(
        prog="complexity_audit",
        description=(
            "Audit Python files for cyclomatic complexity and function length "
            "using the standard-library AST."
        ),
    )
    parser.add_argument(
        "paths",
        nargs="*",
        help=(
            "Files or directories to scan "
            f"(default: {', '.join(DEFAULT_PATHS)})."
        ),
    )
    parser.add_argument(
        "--max-complexity",
        type=_positive_int,
        default=15,
        help="Maximum allowed cyclomatic complexity per function (default: 15).",
    )
    parser.add_argument(
        "--max-lines",
        type=_positive_int,
        default=100,
        help="Maximum allowed lines per function (default: 100).",
    )
    parser.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="Emit the audit summary as formatted JSON.",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Exit with code 1 if any violations are found (default: exit 0).",
    )
    return parser


def _format_text_report(summary: dict[str, Any], *, max_complexity: int, max_lines: int) -> str:
    """Format an audit summary as human-readable text."""
    status = "PASS" if summary["passed"] else "FAIL"
    lines = [
        f"Complexity Audit Summary ({status})",
        f"  Files scanned:       {summary['files_scanned']}",
        f"  Functions scanned:   {summary['functions_scanned']}",
        f"  Max complexity seen: {summary['max_complexity_seen']} (limit: {max_complexity})",
        f"  Max lines seen:      {summary['max_lines_seen']} (limit: {max_lines})",
        f"  Violations:          {len(summary['violations'])}",
    ]
    if summary["violations"]:
        lines.append("")
        lines.append("Violations:")
        for v in summary["violations"]:
            reasons = "; ".join(v.get("reasons", []))
            lines.append(
                f"  - {v['file']}:{v['lineno']} {v['name']} "
                f"(complexity={v['complexity']}, lines={v['lines']}) [{reasons}]"
            )
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint returning process exit status."""
    parser = build_parser()
    args = parser.parse_args(argv)
    target_paths: Sequence[str] = args.paths if args.paths else DEFAULT_PATHS

    summary = analyze_paths(
        target_paths,
        max_complexity=args.max_complexity,
        max_lines=args.max_lines,
    )

    if args.as_json:
        print(json.dumps(summary, indent=2))
    else:
        print(
            _format_text_report(
                summary,
                max_complexity=args.max_complexity,
                max_lines=args.max_lines,
            )
        )

    if args.strict and not summary["passed"]:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
