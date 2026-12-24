"""Self-contained tests for scripts/bump_version.py and docs/RELEASE_CHECKLIST.md."""

from __future__ import annotations

from dataclasses import FrozenInstanceError
import json
from pathlib import Path
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.bump_version import SemVer, main, plan_version_bump  # noqa: E402

SCRIPT_PATH = ROOT / "scripts" / "bump_version.py"
CHECKLIST_PATH = ROOT / "docs" / "RELEASE_CHECKLIST.md"


class TestSemVer:
    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("0.0.0", SemVer(0, 0, 0)),
            ("1.2.3", SemVer(1, 2, 3)),
            ("10.20.30", SemVer(10, 20, 30)),
            ("1.2.3-alpha.1", SemVer(1, 2, 3, "alpha.1")),
            ("2.0.0-rc.1", SemVer(2, 0, 0, "rc.1")),
            ("  3.4.5-beta-2  ", SemVer(3, 4, 5, "beta-2")),
        ],
    )
    def test_parse_and_str_roundtrip(self, text: str, expected: SemVer) -> None:
        parsed = SemVer.parse(text)
        assert parsed == expected
        assert str(parsed) == text.strip()

    def test_frozen_dataclass(self) -> None:
        version = SemVer(1, 2, 3)
        with pytest.raises(FrozenInstanceError):
            version.major = 2  # type: ignore[misc]

    def test_major_minor_patch_bumps(self) -> None:
        base = SemVer.parse("1.2.3")
        assert base.bump("major") == SemVer(2, 0, 0)
        assert base.bump("minor") == SemVer(1, 3, 0)
        assert base.bump("patch") == SemVer(1, 2, 4)

    @pytest.mark.parametrize(
        ("part", "expected"),
        [
            ("major", "2.0.0"),
            ("minor", "1.3.0"),
            ("patch", "1.2.4"),
        ],
    )
    def test_prerelease_stripped_on_bump(self, part: str, expected: str) -> None:
        version = SemVer.parse("1.2.3-rc.1")
        bumped = version.bump(part)
        assert bumped.prerelease is None
        assert str(bumped) == expected

    @pytest.mark.parametrize(
        "bad_version",
        [
            "",
            "1",
            "1.2",
            "1.2.3.4",
            "v1.2.3",
            "01.2.3",
            "1.02.3",
            "1.2.03",
            "1.2.3-",
            "1.2.3-alpha..1",
            "1.2.3-01",
            "1.2.3+build.1",
            "-1.2.3",
            "not-a-version",
        ],
    )
    def test_invalid_version_rejected(self, bad_version: str) -> None:
        with pytest.raises(ValueError):
            SemVer.parse(bad_version)

    def test_invalid_bump_part_rejected(self) -> None:
        with pytest.raises(ValueError):
            SemVer(1, 2, 3).bump("build")

    def test_plan_version_bump(self) -> None:
        plan = plan_version_bump("1.4.2-rc.1", "minor")
        assert plan == {
            "previous": "1.4.2-rc.1",
            "next": "1.5.0",
            "part": "minor",
            "tag": "v1.5.0",
        }


class TestCLI:
    def test_dry_run_json_output(self, capsys: pytest.CaptureFixture[str]) -> None:
        code = main(["--current", "1.2.3", "--part", "minor", "--dry-run", "--json"])
        assert code == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload == {
            "previous": "1.2.3",
            "next": "1.3.0",
            "part": "minor",
            "tag": "v1.3.0",
        }

    def test_dry_run_prevents_write(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        version_file = tmp_path / "VERSION"
        version_file.write_text("0.9.1\n", encoding="utf-8")

        code = main(
            [
                "--version-file",
                str(version_file),
                "--part",
                "major",
                "--dry-run",
                "--write",
                "--json",
            ]
        )
        assert code == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["next"] == "1.0.0"
        assert version_file.read_text(encoding="utf-8") == "0.9.1\n"

    def test_write_updates_version_file(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        version_file = tmp_path / "VERSION"
        version_file.write_text("2.3.4-beta.1\n", encoding="utf-8")

        code = main(
            [
                "--version-file",
                str(version_file),
                "--part",
                "patch",
                "--write",
                "--json",
            ]
        )
        assert code == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload == {
            "previous": "2.3.4-beta.1",
            "next": "2.3.5",
            "part": "patch",
            "tag": "v2.3.5",
        }
        assert version_file.read_text(encoding="utf-8") == "2.3.5\n"

    def test_invalid_version_cli_returns_nonzero(self, capsys: pytest.CaptureFixture[str]) -> None:
        code = main(["--current", "bad.version", "--part", "patch"])
        assert code == 1
        assert "Invalid semantic version" in capsys.readouterr().err

    def test_help_exits_zero(self) -> None:
        result = subprocess.run(
            [sys.executable, str(SCRIPT_PATH), "--help"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0
        for flag in ("--current", "--version-file", "--part", "--dry-run", "--write", "--json"):
            assert flag in result.stdout


class TestReleaseChecklistDoc:
    def test_checklist_exists_and_has_required_sections(self) -> None:
        assert CHECKLIST_PATH.is_file(), "docs/RELEASE_CHECKLIST.md must exist"
        content = CHECKLIST_PATH.read_text(encoding="utf-8")
        lower = content.lower()

        required_phrases = (
            "pre-release verification",
            "semver tagging",
            "changelog",
            "security",
            "sbom",
            "docker image smoke test",
            "post-release monitoring",
        )
        for phrase in required_phrases:
            assert phrase in lower, f"Missing expected section/topic: {phrase}"

        assert "scripts/bump_version.py" in content
        assert "/healthz" in content
        assert "/readyz" in content
