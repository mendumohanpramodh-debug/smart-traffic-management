"""Self-contained unit and CLI tests for scripts/complexity_audit.py."""

from __future__ import annotations

import ast
import json
import subprocess
import sys
import textwrap
from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.complexity_audit import (  # noqa: E402
    FunctionMetric,
    analyze_file,
    analyze_paths,
    compute_cyclomatic_complexity,
    main,
)


def _parse_func(source: str) -> ast.FunctionDef | ast.AsyncFunctionDef:
    tree = ast.parse(textwrap.dedent(source))
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            return node
    raise AssertionError("No function definition found in snippet")


class TestFunctionMetric:
    def test_frozen_and_to_dict(self) -> None:
        metric = FunctionMetric(
            file="core/example.py",
            name="process",
            lineno=10,
            lines=25,
            complexity=4,
        )
        assert metric.to_dict() == {
            "file": "core/example.py",
            "name": "process",
            "lineno": 10,
            "lines": 25,
            "complexity": 4,
        }
        with pytest.raises(FrozenInstanceError):
            metric.complexity = 99  # type: ignore[misc]


class TestComputeCyclomaticComplexity:
    def test_straight_line_function_is_one(self) -> None:
        fn = _parse_func(
            """
            def straight(a, b):
                total = a + b
                scaled = total * 2
                return scaled
            """
        )
        assert compute_cyclomatic_complexity(fn) == 1

    def test_if_elif_else(self) -> None:
        # Base 1 + if (+1) + elif (+1); else adds 0 => 3
        fn = _parse_func(
            """
            def classify(x):
                if x < 0:
                    return "neg"
                elif x == 0:
                    return "zero"
                else:
                    return "pos"
            """
        )
        assert compute_cyclomatic_complexity(fn) == 3

    def test_loops_for_while_async_for(self) -> None:
        # Base 1 + for (+1) + while (+1) + async for (+1) => 4
        fn = _parse_func(
            """
            async def loop_all(items, stream):
                count = 0
                for item in items:
                    count += item
                while count > 10:
                    count -= 1
                async for chunk in stream:
                    count += len(chunk)
                return count
            """
        )
        assert compute_cyclomatic_complexity(fn) == 4

    def test_try_except_handlers(self) -> None:
        # Base 1 + two ExceptHandlers (+2) => 3
        fn = _parse_func(
            """
            def safe_div(a, b):
                try:
                    return a / b
                except ZeroDivisionError:
                    return 0.0
                except TypeError:
                    return -1.0
            """
        )
        assert compute_cyclomatic_complexity(fn) == 3

    def test_boolean_operations(self) -> None:
        # Base 1 + If (+1) + BoolOp(3 values -> +2) + BoolOp(2 values -> +1) => 5
        fn = _parse_func(
            """
            def check(a, b, c, d):
                if a and b and c:
                    return True
                return a or d
            """
        )
        assert compute_cyclomatic_complexity(fn) == 5

    def test_with_ifexp_comprehension_assert_and_match(self) -> None:
        # Base 1
        # + With (+1)
        # + AsyncWith (+1)
        # + IfExp (+1)
        # + comprehension with 2 ifs (+2)
        # + Assert (+1)
        # + 2 match cases (+2)
        # Total = 9
        fn = _parse_func(
            """
            async def rich_constructs(ctx, async_ctx, values, mode):
                with ctx:
                    pass
                async with async_ctx:
                    picked = 1 if values else 0
                filtered = [v for v in values if v > 0 if v < 10]
                assert picked >= 0
                match mode:
                    case "fast":
                        return filtered
                    case _:
                        return []
            """
        )
        assert compute_cyclomatic_complexity(fn) == 9

    def test_nested_function_does_not_inflate_outer_complexity(self) -> None:
        fn = _parse_func(
            """
            def outer(x):
                def inner(y):
                    if y > 0:
                        return y
                    elif y < 0:
                        return -y
                    return 0
                return inner(x)
            """
        )
        assert compute_cyclomatic_complexity(fn) == 1


class TestAnalyzeFileAndPaths:
    def test_analyze_file_metrics_and_qualified_names(self, tmp_path: Path) -> None:
        sample = tmp_path / "sample.py"
        sample.write_text(
            textwrap.dedent(
                """\
                def simple():
                    return 1


                class Controller:
                    def decide(self, flag):
                        if flag:
                            return "green"
                        return "red"
                """
            ),
            encoding="utf-8",
        )

        metrics = analyze_file(sample)
        assert [m.name for m in metrics] == ["simple", "Controller.decide"]
        assert metrics[0].lineno == 1
        assert metrics[0].lines == 2
        assert metrics[0].complexity == 1
        assert metrics[1].lineno == 6
        assert metrics[1].lines == 4
        assert metrics[1].complexity == 2

    def test_analyze_paths_detects_complexity_and_line_violations(self, tmp_path: Path) -> None:
        pkg = tmp_path / "pkg"
        pkg.mkdir()
        (pkg / "mod.py").write_text(
            textwrap.dedent(
                """\
                def clean():
                    return 42

                def branchy(a, b, c):
                    if a:
                        return 1
                    elif b:
                        return 2
                    elif c:
                        return 3
                    return 0

                def long_func():
                    x = 1
                    x += 1
                    x += 1
                    x += 1
                    x += 1
                    x += 1
                    return x
                """
            ),
            encoding="utf-8",
        )

        summary = analyze_paths([pkg], max_complexity=3, max_lines=5)
        assert summary["files_scanned"] == 1
        assert summary["functions_scanned"] == 3
        assert summary["max_complexity_seen"] == 4
        assert summary["max_lines_seen"] == 8
        assert summary["passed"] is False

        violated_names = {v["name"] for v in summary["violations"]}
        assert violated_names == {"branchy", "long_func"}

        # Relaxing thresholds should pass with zero violations
        clean_summary = analyze_paths([pkg], max_complexity=10, max_lines=20)
        assert clean_summary["passed"] is True
        assert clean_summary["violations"] == []


class TestCLI:
    def test_strict_exit_codes_and_non_strict_report_mode(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        target = tmp_path / "target.py"
        target.write_text(
            textwrap.dedent(
                """\
                def complex_fn(a, b, c):
                    if a:
                        return 1
                    if b:
                        return 2
                    if c:
                        return 3
                    return 0
                """
            ),
            encoding="utf-8",
        )

        # Non-strict mode exits 0 even when violations exist
        rc_report = main([str(target), "--max-complexity", "2"])
        assert rc_report == 0
        out = capsys.readouterr().out
        assert "FAIL" in out
        assert "complex_fn" in out

        # Strict mode exits 1 when violations exist
        rc_strict_fail = main([str(target), "--max-complexity", "2", "--strict"])
        assert rc_strict_fail == 1
        capsys.readouterr()

        # Strict mode exits 0 when within thresholds
        rc_strict_pass = main([str(target), "--max-complexity", "10", "--max-lines", "50", "--strict"])
        assert rc_strict_pass == 0
        out_pass = capsys.readouterr().out
        assert "PASS" in out_pass

    def test_json_output_validity(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        target = tmp_path / "mod.py"
        target.write_text(
            textwrap.dedent(
                """\
                def ok(x):
                    return x + 1
                """
            ),
            encoding="utf-8",
        )

        rc = main([str(target), "--json", "--strict"])
        assert rc == 0
        raw = capsys.readouterr().out
        payload = json.loads(raw)
        assert set(payload.keys()) == {
            "files_scanned",
            "functions_scanned",
            "max_complexity_seen",
            "max_lines_seen",
            "violations",
            "passed",
        }
        assert payload["files_scanned"] == 1
        assert payload["functions_scanned"] == 1
        assert payload["max_complexity_seen"] == 1
        assert payload["max_lines_seen"] == 2
        assert payload["violations"] == []
        assert payload["passed"] is True

    def test_help_exits_zero(self) -> None:
        result = subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "complexity_audit.py"), "--help"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0
        assert "--max-complexity" in result.stdout
        assert "--max-lines" in result.stdout
        assert "--json" in result.stdout
        assert "--strict" in result.stdout
