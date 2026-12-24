from __future__ import annotations

import hashlib
import io
import json
import os
import sys
import urllib.error
from pathlib import Path
from typing import Self

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import download_models  # noqa: E402


class FakeResponse:
    """Minimal context-manager mock for urllib.request.urlopen responses."""

    def __init__(self, payload: bytes, *, fail_after_bytes: int | None = None, error: Exception | None = None):
        self._stream = io.BytesIO(payload)
        self.headers = {"Content-Length": str(len(payload))}
        self._fail_after_bytes = fail_after_bytes
        self._error = error
        self._read = 0

    def read(self, size: int = -1) -> bytes:
        if self._fail_after_bytes is not None and self._read >= self._fail_after_bytes:
            assert self._error is not None
            raise self._error
        chunk = self._stream.read(size if size > 0 else None)
        if self._fail_after_bytes is not None and self._read + len(chunk) > self._fail_after_bytes:
            allowed = self._fail_after_bytes - self._read
            chunk = chunk[:allowed]
        self._read += len(chunk)
        return chunk

    def __enter__(self) -> Self:
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        return False


def _make_model_spec(payload: bytes, name: str = "yolo11n") -> dict:
    return {
        "filename": f"{name}.pt",
        "url": f"https://example.invalid/{name}.pt",
        "sha256": hashlib.sha256(payload).hexdigest(),
        "size": len(payload),
    }


def _fail_if_network_called(*args, **kwargs):
    raise AssertionError("unexpected network call during offline operation")


def test_list_prints_models_filenames_and_sha256(capsys, monkeypatch):
    monkeypatch.setattr(download_models.urllib.request, "urlopen", _fail_if_network_called)

    exit_code = download_models.main(["--list"])
    assert exit_code == 0

    out = capsys.readouterr().out
    for name, meta in download_models.MODELS.items():
        assert name in out
        assert f"{name}.pt" in out
        assert meta["sha256"] in out


def test_list_json_outputs_structured_metadata(capsys, monkeypatch):
    monkeypatch.setattr(download_models.urllib.request, "urlopen", _fail_if_network_called)

    exit_code = download_models.main(["--list", "--json"])
    assert exit_code == 0

    data = json.loads(capsys.readouterr().out)
    assert isinstance(data, list)
    assert len(data) == len(download_models.MODELS)
    by_name = {entry["model"]: entry for entry in data}
    for name, meta in download_models.MODELS.items():
        assert by_name[name]["filename"] == f"{name}.pt"
        assert by_name[name]["sha256"] == meta["sha256"]
        assert by_name[name]["size"] == meta["size"]
        assert by_name[name]["url"] == meta["url"]


def test_verify_only_valid_model_succeeds_without_network(tmp_path, capsys, monkeypatch):
    payload = b"valid-yolo-weights"
    monkeypatch.setitem(download_models.MODELS, "yolo11n", _make_model_spec(payload, "yolo11n"))
    monkeypatch.setattr(download_models.urllib.request, "urlopen", _fail_if_network_called)

    (tmp_path / "yolo11n.pt").write_bytes(payload)

    exit_code = download_models.main(["--verify-only", "--model", "yolo11n", "--dir", str(tmp_path)])
    assert exit_code == 0
    assert "yolo11n: ok" in capsys.readouterr().out


def test_verify_only_corrupt_model_fails_without_network(tmp_path, capsys, monkeypatch):
    payload = b"expected-yolo-weights"
    monkeypatch.setitem(download_models.MODELS, "yolo11n", _make_model_spec(payload, "yolo11n"))
    monkeypatch.setattr(download_models.urllib.request, "urlopen", _fail_if_network_called)

    (tmp_path / "yolo11n.pt").write_bytes(b"corrupted-yolo-weight")

    exit_code = download_models.main(["--verify-only", "--model", "yolo11n", "--dir", str(tmp_path)])
    assert exit_code == 1
    assert "checksum/size mismatch" in capsys.readouterr().err


def test_verify_only_missing_model_fails_without_network(tmp_path, capsys, monkeypatch):
    payload = b"expected-yolo-weights"
    monkeypatch.setitem(download_models.MODELS, "yolo11n", _make_model_spec(payload, "yolo11n"))
    monkeypatch.setattr(download_models.urllib.request, "urlopen", _fail_if_network_called)

    exit_code = download_models.main(["--verify-only", "--model", "yolo11n", "--dir", str(tmp_path)])
    assert exit_code == 1
    assert "yolo11n: missing" in capsys.readouterr().err


def test_verify_only_json_reports_mixed_statuses(tmp_path, capsys, monkeypatch):
    valid_payload = b"valid-nano-weights"
    medium_payload = b"valid-medium-weights"
    monkeypatch.setitem(download_models.MODELS, "yolo11n", _make_model_spec(valid_payload, "yolo11n"))
    monkeypatch.setitem(download_models.MODELS, "yolo11m", _make_model_spec(medium_payload, "yolo11m"))
    monkeypatch.setattr(download_models.urllib.request, "urlopen", _fail_if_network_called)

    (tmp_path / "yolo11n.pt").write_bytes(valid_payload)
    (tmp_path / "yolo11m.pt").write_bytes(b"corrupt")

    exit_code = download_models.main(["--verify-only", "--json", "--dir", str(tmp_path)])
    assert exit_code == 1

    results = {entry["model"]: entry for entry in json.loads(capsys.readouterr().out)}
    assert results["yolo11n"]["status"] == "ok"
    assert results["yolo11n"]["actual_sha256"] == results["yolo11n"]["expected_sha256"]
    assert results["yolo11m"]["status"] == "corrupt"
    assert results["yolo11m"]["actual_sha256"] != results["yolo11m"]["expected_sha256"]


def test_atomic_download_writes_part_file_and_uses_os_replace(tmp_path, monkeypatch):
    payload = b"atomic-model-payload"
    spec = _make_model_spec(payload, "yolo11n")
    replace_calls: list[tuple[Path, Path]] = []
    real_replace = os.replace

    def spy_replace(src, dst):
        src_path = Path(src)
        dst_path = Path(dst)
        assert src_path.parent == tmp_path
        assert src_path.suffix == ".part"
        assert src_path.exists()
        assert not dst_path.exists()
        replace_calls.append((src_path, dst_path))
        return real_replace(src, dst)

    monkeypatch.setattr(download_models.os, "replace", spy_replace)
    monkeypatch.setattr(
        download_models.urllib.request,
        "urlopen",
        lambda url, timeout=None: FakeResponse(payload),
    )

    installed = download_models.download("yolo11n", spec, tmp_path)
    assert installed == tmp_path / "yolo11n.pt"
    assert installed.read_bytes() == payload
    assert len(replace_calls) == 1
    assert list(tmp_path.glob("*.part")) == []


def test_checksum_mismatch_cleans_up_part_file_and_preserves_existing_file(tmp_path, monkeypatch):
    expected_payload = b"good-weights-bytes"
    corrupt_download = b"bad!-weights-bytes"
    spec = _make_model_spec(expected_payload, "yolo11n")
    existing = tmp_path / "yolo11n.pt"
    existing.write_bytes(b"stale-local-file")

    monkeypatch.setattr(
        download_models.urllib.request,
        "urlopen",
        lambda url, timeout=None: FakeResponse(corrupt_download),
    )

    with pytest.raises(SystemExit, match="checksum/size mismatch"):
        download_models.download("yolo11n", spec, tmp_path)

    assert list(tmp_path.glob("*.part")) == []
    assert existing.read_bytes() == b"stale-local-file"


def test_retry_on_url_error_with_exponential_backoff(tmp_path, monkeypatch):
    payload = b"recovered-after-url-errors"
    spec = _make_model_spec(payload, "yolo11n")
    attempts = 0
    seen_timeouts: list[float] = []
    sleeps: list[float] = []

    def flaky_urlopen(url, timeout=None):
        nonlocal attempts
        attempts += 1
        seen_timeouts.append(timeout)
        if attempts < 3:
            raise urllib.error.URLError(f"transient failure #{attempts}")
        return FakeResponse(payload)

    monkeypatch.setattr(download_models.urllib.request, "urlopen", flaky_urlopen)
    monkeypatch.setattr(download_models.time, "sleep", sleeps.append)

    installed = download_models.download("yolo11n", spec, tmp_path, retries=3, timeout=15.0)
    assert installed.read_bytes() == payload
    assert attempts == 3
    assert seen_timeouts == [15.0, 15.0, 15.0]
    assert sleeps == [1.0, 2.0]
    assert list(tmp_path.glob("*.part")) == []


def test_retry_on_timeout_and_midstream_cleanup(tmp_path, monkeypatch):
    payload = b"recovered-after-timeout-payload"
    spec = _make_model_spec(payload, "yolo11n")
    attempts = 0
    sleeps: list[float] = []

    def flaky_urlopen(url, timeout=None):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise TimeoutError("connect timed out")
        if attempts == 2:
            # Fail midway through streaming so a partial .part file was written
            return FakeResponse(payload, fail_after_bytes=5, error=TimeoutError("read timed out"))
        return FakeResponse(payload)

    monkeypatch.setattr(download_models.urllib.request, "urlopen", flaky_urlopen)
    monkeypatch.setattr(download_models.time, "sleep", sleeps.append)

    installed = download_models.download("yolo11n", spec, tmp_path, retries=3, timeout=30.0)
    assert installed.read_bytes() == payload
    assert attempts == 3
    assert sleeps == [1.0, 2.0]
    assert list(tmp_path.glob("*.part")) == []


def test_exhausted_retries_fails_and_cleans_up_part_files(tmp_path, monkeypatch):
    payload = b"never-succeeds"
    spec = _make_model_spec(payload, "yolo11n")
    attempts = 0
    sleeps: list[float] = []

    def always_fail(url, timeout=None):
        nonlocal attempts
        attempts += 1
        raise urllib.error.URLError("network unreachable")

    monkeypatch.setattr(download_models.urllib.request, "urlopen", always_fail)
    monkeypatch.setattr(download_models.time, "sleep", sleeps.append)

    with pytest.raises(SystemExit, match="failed to download after 3 attempt"):
        download_models.download("yolo11n", spec, tmp_path, retries=2, timeout=10.0)

    assert attempts == 3
    assert sleeps == [1.0, 2.0]
    assert not (tmp_path / "yolo11n.pt").exists()
    assert list(tmp_path.glob("*.part")) == []


def test_non_retryable_http_404_fails_immediately(tmp_path, monkeypatch):
    payload = b"missing-remote-artifact"
    spec = _make_model_spec(payload, "yolo11n")
    attempts = 0
    sleeps: list[float] = []

    def http_404(url, timeout=None):
        nonlocal attempts
        attempts += 1
        raise urllib.error.HTTPError(url, 404, "Not Found", hdrs=None, fp=None)

    monkeypatch.setattr(download_models.urllib.request, "urlopen", http_404)
    monkeypatch.setattr(download_models.time, "sleep", sleeps.append)

    with pytest.raises(SystemExit, match="failed to download after 1 attempt"):
        download_models.download("yolo11n", spec, tmp_path, retries=3)

    assert attempts == 1
    assert sleeps == []
    assert list(tmp_path.glob("*.part")) == []


def test_cli_preserves_model_flag_and_wires_retries_and_timeout(tmp_path, monkeypatch):
    payload = b"cli-yolo11n-weights"
    monkeypatch.setitem(download_models.MODELS, "yolo11n", _make_model_spec(payload, "yolo11n"))
    seen_timeouts: list[float] = []

    def fake_urlopen(url, timeout=None):
        seen_timeouts.append(timeout)
        return FakeResponse(payload)

    monkeypatch.setattr(download_models.urllib.request, "urlopen", fake_urlopen)

    exit_code = download_models.main(
        ["--model", "yolo11n", "--dir", str(tmp_path), "--retries", "1", "--timeout", "12"]
    )
    assert exit_code == 0
    assert (tmp_path / "yolo11n.pt").read_bytes() == payload
    assert seen_timeouts == [12.0]


def test_cli_rejects_invalid_retries_and_timeout():
    with pytest.raises(SystemExit) as exc_retries:
        download_models.main(["--retries", "-1"])
    assert exc_retries.value.code == 2

    with pytest.raises(SystemExit) as exc_timeout:
        download_models.main(["--timeout", "0"])
    assert exc_timeout.value.code == 2
