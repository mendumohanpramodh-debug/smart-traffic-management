"""Self-contained pytest suite for scripts/build_airgap_bundle.py."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import sys
import tarfile

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.build_airgap_bundle import (  # noqa: E402
    build_bundle,
    collect_bundle_entries,
    main,
    should_exclude,
)


def _write_file(root: Path, rel_path: str, content: bytes | str) -> Path:
    path = root / rel_path
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, bytes):
        path.write_bytes(content)
    else:
        path.write_text(content, encoding="utf-8")
    return path


def _create_synthetic_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "synthetic_repo"
    repo.mkdir()

    # Included repository source, config, deploy manifests, and requirements
    _write_file(repo, "main.py", "print('smart traffic')\n")
    _write_file(repo, "core/config.py", "DEFAULT_PORT = 5000\n")
    _write_file(repo, "core/sqlite_helper.py", "# helper named sqlite should stay\n")
    _write_file(repo, "config/config.yaml", "detector:\n  device: cpu\n")
    _write_file(repo, "Dockerfile", "FROM python:3.12-slim\n")
    _write_file(repo, "docker-compose.yml", "services:\n  app:\n    build: .\n")
    _write_file(repo, "requirements.txt", "flask==3.0.0\n")
    _write_file(repo, ".env.example", "TRAFFIC_SECRET_KEY=replace-me\n")
    _write_file(repo, "deploy/.env.prod.example", "TRAFFIC_ADMIN_PASSWORD=replace-me\n")

    # Strictly excluded sensitive and transient files/directories
    _write_file(repo, ".git/config", "[core]\n\trepositoryformatversion = 0\n")
    _write_file(repo, "core/__pycache__/config.cpython-312.pyc", b"\x00\x01\x02")
    _write_file(repo, "orphan.pyc", b"\x03\x04")
    _write_file(repo, ".env", "TRAFFIC_SECRET_KEY=super-secret\n")
    _write_file(repo, ".env.local", "TRAFFIC_ADMIN_PASSWORD=local-secret\n")
    _write_file(repo, "deploy/.env.production", "DB_PASS=prod-secret\n")
    _write_file(repo, "data/traffic.db", b"SQLite format 3\x00")
    _write_file(repo, "data/state.sqlite", b"SQLite format 3\x00")
    _write_file(repo, "data/state.sqlite3", b"SQLite format 3\x00")
    _write_file(repo, "data/state.sqlite-wal", b"wal-bytes")
    _write_file(repo, ".pytest_cache/v/cache/lastfailed", "{}")
    _write_file(repo, "venv/bin/python", "fake-venv")
    _write_file(repo, ".venv/bin/python", "fake-dot-venv")
    _write_file(repo, "node_modules/pkg/index.js", "module.exports = {};\n")
    _write_file(repo, "certs/server.pem", "-----BEGIN CERTIFICATE-----\n")
    _write_file(repo, "secret.key", "-----BEGIN PRIVATE KEY-----\n")

    return repo


@pytest.mark.parametrize(
    "rel_path",
    [
        ".git",
        ".git/HEAD",
        "__pycache__/mod.pyc",
        "core/__pycache__/config.cpython-312.pyc",
        "module.pyc",
        ".env",
        ".env.local",
        "deploy/.env.production",
        "traffic.db",
        "data/traffic.db",
        "data/app.sqlite",
        "data/app.sqlite3",
        "data/app.sqlite-wal",
        "data/app.sqlite-shm",
        ".pytest_cache/README.md",
        "venv/lib/site.py",
        ".venv/bin/activate",
        "node_modules/left-pad/index.js",
        "tls/cert.pem",
        "secret.key",
        "certs/PRIVATE.KEY",
    ],
)
def test_should_exclude_sensitive_and_transient_paths(rel_path: str) -> None:
    assert should_exclude(rel_path) is True


@pytest.mark.parametrize(
    "rel_path",
    [
        "main.py",
        "core/config.py",
        "core/sqlite_helper.py",
        "config/config.yaml",
        "Dockerfile",
        "requirements.txt",
        ".env.example",
        "deploy/.env.prod.example",
    ],
)
def test_should_exclude_allows_valid_bundle_files(rel_path: str) -> None:
    assert should_exclude(rel_path) is False


def test_collect_bundle_entries_sorted_and_filtered(tmp_path: Path) -> None:
    repo = _create_synthetic_repo(tmp_path)
    entries = collect_bundle_entries(repo)
    rel_paths = [rel for rel, _ in entries]

    expected = sorted(
        [
            ".env.example",
            "Dockerfile",
            "config/config.yaml",
            "core/config.py",
            "core/sqlite_helper.py",
            "deploy/.env.prod.example",
            "docker-compose.yml",
            "main.py",
            "requirements.txt",
        ]
    )
    assert rel_paths == expected


def test_build_bundle_archive_exclusions_and_integrity(tmp_path: Path) -> None:
    repo = _create_synthetic_repo(tmp_path)
    output_bundle = tmp_path / "out" / "airgap-bundle.tar.gz"

    summary = build_bundle(repo, output_bundle)

    assert output_bundle.is_file()
    assert summary["dry_run"] is False
    assert summary["file_count"] == 9
    assert summary["bundle_bytes"] == output_bundle.stat().st_size
    assert summary["bundle_sha256"] == hashlib.sha256(output_bundle.read_bytes()).hexdigest()

    with tarfile.open(output_bundle, "r:gz") as archive:
        members = archive.getmembers()
        names = [member.name for member in members]

        assert "BUNDLE_MANIFEST.json" in names
        assert "SHA256SUMS" in names

        # Verify sensitive/transient files are strictly excluded
        forbidden = {
            ".env",
            ".env.local",
            "deploy/.env.production",
            "secret.key",
            "certs/server.pem",
            "data/traffic.db",
            "data/state.sqlite",
            "data/state.sqlite3",
            "data/state.sqlite-wal",
            "orphan.pyc",
            "core/__pycache__/config.cpython-312.pyc",
            ".git/config",
            ".pytest_cache/v/cache/lastfailed",
            "venv/bin/python",
            ".venv/bin/python",
            "node_modules/pkg/index.js",
        }
        assert forbidden.isdisjoint(set(names))

        # Verify normalized reproducible tar metadata
        for member in members:
            assert member.uid == 0
            assert member.gid == 0
            assert member.uname == ""
            assert member.gname == ""
            assert member.mtime == 0

        # Verify BUNDLE_MANIFEST.json contents and sorted order
        manifest_file = archive.extractfile("BUNDLE_MANIFEST.json")
        assert manifest_file is not None
        manifest = json.loads(manifest_file.read().decode("utf-8"))

        assert manifest["schema_version"] == 1
        assert manifest["bundle_format"] == "tar.gz"
        assert manifest["sha256sums_file"] == "SHA256SUMS"
        assert manifest["file_count"] == 9

        manifest_paths = [entry["path"] for entry in manifest["files"]]
        assert manifest_paths == sorted(manifest_paths)
        assert ".env.example" in manifest_paths

        # Verify SHA256SUMS matches both BUNDLE_MANIFEST.json and actual archived bytes
        sums_file = archive.extractfile("SHA256SUMS")
        assert sums_file is not None
        sums_lines = sums_file.read().decode("utf-8").splitlines()
        assert len(sums_lines) == len(manifest["files"])

        parsed_sums: list[tuple[str, str]] = []
        for line in sums_lines:
            digest, rel_path = line.split("  ", 1)
            parsed_sums.append((rel_path, digest))

        assert [path for path, _ in parsed_sums] == sorted(path for path, _ in parsed_sums)

        for entry, (sum_path, sum_digest) in zip(manifest["files"], parsed_sums, strict=True):
            assert entry["path"] == sum_path
            assert entry["sha256"] == sum_digest

            extracted = archive.extractfile(sum_path)
            assert extracted is not None
            raw_bytes = extracted.read()
            assert len(raw_bytes) == entry["size"]
            assert hashlib.sha256(raw_bytes).hexdigest() == sum_digest


def test_cli_dry_run_json(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = _create_synthetic_repo(tmp_path)
    out_bundle = tmp_path / "should_not_exist.tar.gz"

    exit_code = main(
        [
            "--source-dir",
            str(repo),
            "--output",
            str(out_bundle),
            "--dry-run",
            "--json",
        ]
    )

    assert exit_code == 0
    assert not out_bundle.exists()

    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["dry_run"] is True
    assert payload["file_count"] == 9
    paths = [item["path"] for item in payload["files"]]
    assert paths == sorted(paths)
    assert ".env" not in paths
    assert "secret.key" not in paths
    assert "data/traffic.db" not in paths
    assert ".env.example" in paths


def test_cli_dry_run_without_output(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = _create_synthetic_repo(tmp_path)

    exit_code = main(["--source-dir", str(repo), "--dry-run", "--json"])

    assert exit_code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["dry_run"] is True
    assert payload["output"] is None
    assert payload["file_count"] == 9


def test_cli_requires_output_without_dry_run(tmp_path: Path) -> None:
    repo = _create_synthetic_repo(tmp_path)
    with pytest.raises(SystemExit) as exc_info:
        main(["--source-dir", str(repo)])
    assert exc_info.value.code == 2


def test_cli_help_exits_zero(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc_info:
        main(["--help"])
    assert exc_info.value.code == 0
    captured = capsys.readouterr()
    assert "--source-dir" in captured.out
    assert "--output" in captured.out
    assert "--dry-run" in captured.out
    assert "--json" in captured.out
