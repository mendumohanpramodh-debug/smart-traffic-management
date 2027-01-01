"""Self-contained pytest suite for scripts/pin_dependencies.py."""

from __future__ import annotations

import dataclasses
import json
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.pin_dependencies import (  # noqa: E402
    RequirementEntry,
    audit_requirements,
    discover_default_files,
    main,
    normalize_package_name,
    parse_requirements_file,
)


def test_requirement_entry_is_frozen_and_serializable() -> None:
    entry = RequirementEntry(
        file="requirements.txt",
        line_number=2,
        raw="flask==3.0.3",
        name="flask",
        specifier="==3.0.3",
        is_pinned=True,
        is_ranged=False,
    )
    assert entry.to_dict() == {
        "file": "requirements.txt",
        "line_number": 2,
        "raw": "flask==3.0.3",
        "name": "flask",
        "specifier": "==3.0.3",
        "is_pinned": True,
        "is_ranged": False,
    }
    with pytest.raises(dataclasses.FrozenInstanceError):
        entry.name = "other"  # type: ignore[misc]


def test_parse_ignores_comments_blank_lines_and_pip_options(tmp_path: Path) -> None:
    req_file = tmp_path / "requirements.txt"
    req_file.write_text(
        "\n".join(
            [
                "",
                "   ",
                "# Top-level comment",
                "-r base.txt",
                "--requirement other.txt",
                "-c constraints.txt",
                "--constraint constraints2.txt",
                "-f https://wheels.example.com",
                "--find-links https://wheels.example.com",
                "--extra-index-url https://download.pytorch.org/whl/cpu",
                "--index-url https://pypi.org/simple",
                "flask==3.0.3  # inline comment",
                'uvicorn[standard]>=0.29,<1 ; python_version >= "3.11"',
                'PyYAML[full]~=6.0.1; sys_platform != "win32"  # marker + comment',
                "requests",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    entries = parse_requirements_file(req_file)
    assert len(entries) == 4

    assert entries[0].line_number == 12
    assert entries[0].name == "flask"
    assert entries[0].specifier == "==3.0.3"
    assert entries[0].is_pinned is True
    assert entries[0].is_ranged is False

    assert entries[1].line_number == 13
    assert entries[1].name == "uvicorn"
    assert entries[1].specifier == ">=0.29,<1"
    assert entries[1].is_pinned is False
    assert entries[1].is_ranged is True

    assert entries[2].line_number == 14
    assert entries[2].name == "pyyaml"
    assert entries[2].specifier == "~=6.0.1"
    assert entries[2].is_pinned is False
    assert entries[2].is_ranged is True

    assert entries[3].line_number == 15
    assert entries[3].name == "requests"
    assert entries[3].specifier == ""
    assert entries[3].is_pinned is False
    assert entries[3].is_ranged is False


@pytest.mark.parametrize(
    ("raw_name", "expected"),
    [
        ("Flask", "flask"),
        ("opencv_python", "opencv-python"),
        ("opencv.python", "opencv-python"),
        ("My___Cool..Pkg--Name", "my-cool-pkg-name"),
    ],
)
def test_pep503_normalization(raw_name: str, expected: str) -> None:
    assert normalize_package_name(raw_name) == expected


def test_pep503_duplicate_detection_within_same_file(tmp_path: Path) -> None:
    req_file = tmp_path / "requirements.txt"
    req_file.write_text(
        "\n".join(
            [
                "Flask>=3.0,<4",
                "flask>=3.1,<4",
                "opencv_python==4.9.0.80",
                "opencv-python==4.9.0.80",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    report = audit_requirements([req_file])
    assert report["passed"] is False
    assert report["total_entries"] == 4
    dup_issues = [issue for issue in report["issues"] if issue["code"] == "duplicate"]
    assert len(dup_issues) == 2
    assert {issue["package"] for issue in dup_issues} == {"flask", "opencv-python"}
    assert dup_issues[0]["line_number"] == 2
    assert dup_issues[1]["line_number"] == 4


def test_same_package_across_different_files_is_not_duplicate(tmp_path: Path) -> None:
    file_a = tmp_path / "requirements-a.txt"
    file_b = tmp_path / "requirements-b.txt"
    file_a.write_text("flask==3.0.3\n", encoding="utf-8")
    file_b.write_text("Flask==3.0.3\n", encoding="utf-8")

    report = audit_requirements([file_a, file_b], require_exact_pins=True)
    assert report["passed"] is True
    assert report["total_entries"] == 2
    assert report["issues"] == []


def test_unpinned_vs_ranged_vs_exact_pinned_modes(tmp_path: Path) -> None:
    req_file = tmp_path / "requirements.txt"
    req_file.write_text(
        "\n".join(
            [
                "exact-pkg==1.2.3",
                "ranged-ge>=1.0",
                "ranged-compat~=2.1",
                "ranged-lt<3.0",
                "ranged-le<=4.0",
                "ranged-gt>0.5",
                "unpinned-pkg",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    default_report = audit_requirements([req_file], require_exact_pins=False)
    assert default_report["passed"] is False
    assert default_report["total_entries"] == 7
    assert len(default_report["issues"]) == 1
    assert default_report["issues"][0]["code"] == "unpinned"
    assert default_report["issues"][0]["package"] == "unpinned-pkg"

    strict_report = audit_requirements([req_file], require_exact_pins=True)
    assert strict_report["passed"] is False
    codes_by_pkg = {issue["package"]: issue["code"] for issue in strict_report["issues"]}
    assert "exact-pkg" not in codes_by_pkg
    assert codes_by_pkg["unpinned-pkg"] == "unpinned"
    for pkg in ("ranged-ge", "ranged-compat", "ranged-lt", "ranged-le", "ranged-gt"):
        assert codes_by_pkg[pkg] == "not_exact_pin"


def test_unsafe_http_url_flagging(tmp_path: Path) -> None:
    req_file = tmp_path / "requirements.txt"
    req_file.write_text(
        "\n".join(
            [
                "mypkg @ http://example.com/mypkg-1.0.whl",
                "http://example.com/other-2.0.whl",
                "git+http://github.com/org/repo.git#egg=vcs_pkg",
                "-e git+http://github.com/org/editable.git#egg=edit_pkg",
                "safe @ https://example.com/safe-1.0.whl",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    report = audit_requirements([req_file], require_exact_pins=False)
    assert report["passed"] is False
    unsafe_issues = [issue for issue in report["issues"] if issue["code"] == "unsafe_url"]
    assert len(unsafe_issues) == 4
    flagged_lines = [issue["line_number"] for issue in unsafe_issues]
    assert flagged_lines == [1, 2, 3, 4]


def test_cli_json_and_check_exit_codes(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    good_file = tmp_path / "good.txt"
    good_file.write_text("flask==3.0.3\nnumpy>=1.26,<3\n", encoding="utf-8")

    bad_file = tmp_path / "bad.txt"
    bad_file.write_text("flask\n", encoding="utf-8")

    # Passing file with --json --check -> exit 0
    rc = main(["--json", "--check", str(good_file)])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["passed"] is True
    assert payload["total_entries"] == 2
    assert payload["issues"] == []

    # Passing ranged file with --strict-exact --check -> exit 1
    rc = main(["--strict-exact", "--json", "--check", str(good_file)])
    assert rc == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["passed"] is False
    assert payload["issues"][0]["package"] == "numpy"
    assert payload["issues"][0]["code"] == "not_exact_pin"

    # Failing file without --check -> exit 0 (report only)
    rc = main(["--json", str(bad_file)])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["passed"] is False

    # Failing file with --check -> exit 1
    rc = main(["--check", str(bad_file)])
    assert rc == 1
    assert "FAIL:" in capsys.readouterr().out


def test_real_repo_requirements_files() -> None:
    repo_files = discover_default_files(REPO_ROOT)
    file_names = {p.name for p in repo_files}
    assert {"requirements.txt", "requirements-cpu.txt", "requirements-gpu.txt"}.issubset(
        file_names
    )

    # Default mode: repo requirements use bounded ranges and should pass cleanly.
    report = audit_requirements(repo_files, require_exact_pins=False)
    assert report["passed"] is True
    assert report["issues"] == []
    assert report["total_entries"] > 0

    # Strict exact mode: repo uses ranged specifiers (>=...,<...), so issues are reported.
    strict_report = audit_requirements(repo_files, require_exact_pins=True)
    assert strict_report["passed"] is False
    assert all(issue["code"] == "not_exact_pin" for issue in strict_report["issues"])

    # Verify CLI invocation as a subprocess with default repo file discovery.
    proc = subprocess.run(
        [sys.executable, str(REPO_ROOT / "scripts" / "pin_dependencies.py"), "--json", "--check"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0
    cli_report = json.loads(proc.stdout)
    assert cli_report["passed"] is True
    assert cli_report["total_entries"] == report["total_entries"]
