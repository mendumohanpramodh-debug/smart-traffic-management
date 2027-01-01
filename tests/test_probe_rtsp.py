"""Deterministic unit and CLI tests for scripts/probe_rtsp.py.

Uses a local ephemeral TCP listener (127.0.0.1:0) and temporary files so tests
never require external network access, OpenCV, ffprobe, PyYAML, or YOLO weights.
"""

from __future__ import annotations

import json
import socket
import subprocess
import sys
import threading
from pathlib import Path
from unittest import mock

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import probe_rtsp  # noqa: E402


@pytest.fixture
def tcp_listener():
    """Start a local ephemeral TCP listener on 127.0.0.1:0 and yield its port."""
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind(("127.0.0.1", 0))
    server.listen(8)
    port = server.getsockname()[1]
    stop_event = threading.Event()

    def _accept_loop() -> None:
        server.settimeout(0.2)
        while not stop_event.is_set():
            try:
                conn, _ = server.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            else:
                conn.close()

    thread = threading.Thread(target=_accept_loop, daemon=True)
    thread.start()
    try:
        yield port
    finally:
        stop_event.set()
        server.close()
        thread.join(timeout=1.0)


@pytest.fixture
def closed_port() -> int:
    """Return an ephemeral local TCP port that is immediately closed (refuses connections)."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


class TestRedactStreamUrl:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            (
                "rtsp://admin:SuperSecret123@192.168.1.10:554/stream1",
                "rtsp://***:***@192.168.1.10:554/stream1",
            ),
            (
                "rtsps://operator:p@ss:word@cam.local:322/live?ch=1",
                "rtsps://***:***@cam.local:322/live?ch=1",
            ),
            (
                "http://user:pass@10.0.0.5:8080/mjpeg",
                "http://***:***@10.0.0.5:8080/mjpeg",
            ),
            (
                "https://tokenuser:tokensecret@example.com/feed",
                "https://***:***@example.com/feed",
            ),
            (
                "RTSP://Admin:MyPass@192.168.1.20/h264",
                "rtsp://***:***@192.168.1.20/h264",
            ),
            (
                "rtsp://useronly@192.168.1.10/stream",
                "rtsp://***@192.168.1.10/stream",
            ),
            (
                "rtsp://admin:secret@[::1]:554/live",
                "rtsp://***:***@[::1]:554/live",
            ),
            (
                "rtsp://192.168.1.10:554/stream1",
                "rtsp://192.168.1.10:554/stream1",
            ),
            (
                "data/demo.mp4",
                "data/demo.mp4",
            ),
            (
                "/tmp/user:pass@clip.mp4",
                "/tmp/user:pass@clip.mp4",
            ),
            (
                "0",
                "0",
            ),
            (
                "",
                "",
            ),
        ],
    )
    def test_redaction(self, raw: str, expected: str) -> None:
        assert probe_rtsp.redact_stream_url(raw) == expected


class TestParseStreamTarget:
    def test_rtsp_default_port(self) -> None:
        parsed = probe_rtsp.parse_stream_target("rtsp://admin:secret@192.168.1.10/live")
        assert parsed["valid"] is True
        assert parsed["kind"] == "rtsp"
        assert parsed["scheme"] == "rtsp"
        assert parsed["host"] == "192.168.1.10"
        assert parsed["port"] == 554
        assert parsed["has_credentials"] is True
        assert "secret" not in parsed["source"]
        assert "admin" not in parsed["source"]

    def test_rtsps_default_port(self) -> None:
        parsed = probe_rtsp.parse_stream_target("rtsps://cam.example.com/stream")
        assert parsed["valid"] is True
        assert parsed["kind"] == "rtsp"
        assert parsed["scheme"] == "rtsps"
        assert parsed["host"] == "cam.example.com"
        assert parsed["port"] == 322

    def test_rtsp_explicit_port(self) -> None:
        parsed = probe_rtsp.parse_stream_target("rtsp://127.0.0.1:8554/north")
        assert parsed["valid"] is True
        assert parsed["kind"] == "rtsp"
        assert parsed["host"] == "127.0.0.1"
        assert parsed["port"] == 8554

    def test_http_and_https_defaults(self) -> None:
        http_parsed = probe_rtsp.parse_stream_target("http://cam.local/mjpeg")
        assert http_parsed["valid"] is True
        assert http_parsed["kind"] == "http"
        assert http_parsed["port"] == 80

        https_parsed = probe_rtsp.parse_stream_target("https://cam.local/mjpeg")
        assert https_parsed["valid"] is True
        assert https_parsed["kind"] == "http"
        assert https_parsed["port"] == 443

    def test_file_and_file_uri(self) -> None:
        local = probe_rtsp.parse_stream_target("data/demo.mp4")
        assert local["valid"] is True
        assert local["kind"] == "file"
        assert local["path"] == "data/demo.mp4"

        uri = probe_rtsp.parse_stream_target("file:///tmp/sample.mp4")
        assert uri["valid"] is True
        assert uri["kind"] == "file"
        assert uri["path"] == "/tmp/sample.mp4"

    def test_device_index(self) -> None:
        dev = probe_rtsp.parse_stream_target("0")
        assert dev["valid"] is True
        assert dev["kind"] == "device"
        assert dev["device_index"] == 0

        neg = probe_rtsp.parse_stream_target("-1")
        assert neg["valid"] is False
        assert neg["kind"] == "device"
        assert neg["error"] is not None

    @pytest.mark.parametrize(
        "bad_source",
        [
            "",
            "   ",
            "rtsp:///stream",
            "rtsp://:554/stream",
            "rtsp://127.0.0.1:/stream",
            "rtsp://127.0.0.1:notaport/stream",
            "rtsp://127.0.0.1:70000/stream",
            "rtsp://127.0.0.1:0/stream",
            "rtsp://bad host/stream",
            "ftp://example.com/video.mp4",
        ],
    )
    def test_invalid_targets(self, bad_source: str) -> None:
        parsed = probe_rtsp.parse_stream_target(bad_source)
        assert parsed["valid"] is False
        assert parsed["error"]


class TestProbeTcp:
    def test_reachable_listener(self, tcp_listener: int) -> None:
        res = probe_rtsp.probe_tcp("127.0.0.1", tcp_listener, timeout_s=2.0)
        assert res["reachable"] is True
        assert isinstance(res["latency_ms"], float)
        assert res["latency_ms"] >= 0.0
        assert res["error"] is None

    def test_refused_port(self, closed_port: int) -> None:
        res = probe_rtsp.probe_tcp("127.0.0.1", closed_port, timeout_s=1.0)
        assert res["reachable"] is False
        assert res["latency_ms"] is None
        assert res["error"]

    def test_invalid_inputs(self) -> None:
        assert probe_rtsp.probe_tcp("", 554)["reachable"] is False
        assert probe_rtsp.probe_tcp("127.0.0.1", 0)["reachable"] is False
        assert probe_rtsp.probe_tcp("127.0.0.1", 554, timeout_s=-1.0)["reachable"] is False


class TestProbeSource:
    def test_reachable_rtsp_redacts_credentials(self, tcp_listener: int) -> None:
        url = f"rtsp://cam_user:TopSecret99@127.0.0.1:{tcp_listener}/north"
        report = probe_rtsp.probe_source(url, timeout_s=2.0)
        assert report["valid"] is True
        assert report["reachable"] is True
        assert report["kind"] == "rtsp"
        assert report["latency_ms"] is not None
        assert report["error"] is None
        assert report["source"] == f"rtsp://***:***@127.0.0.1:{tcp_listener}/north"
        serialized = json.dumps(report)
        assert "cam_user" not in serialized
        assert "TopSecret99" not in serialized

    def test_refused_rtsp_redacts_credentials(self, closed_port: int) -> None:
        url = f"rtsp://cam_user:TopSecret99@127.0.0.1:{closed_port}/south"
        report = probe_rtsp.probe_source(url, timeout_s=1.0)
        assert report["valid"] is True
        assert report["reachable"] is False
        assert report["latency_ms"] is None
        assert report["error"]
        serialized = json.dumps(report)
        assert "cam_user" not in serialized
        assert "TopSecret99" not in serialized

    def test_local_file_exists_missing_and_dir(self, tmp_path: Path) -> None:
        clip = tmp_path / "intersection.mp4"
        payload = b"0123456789abcdef"
        clip.write_bytes(payload)

        ok_report = probe_rtsp.probe_source(str(clip))
        assert ok_report["valid"] is True
        assert ok_report["reachable"] is True
        assert ok_report["kind"] == "file"
        assert ok_report["file_size_bytes"] == len(payload)
        assert ok_report["error"] is None

        missing_report = probe_rtsp.probe_source(str(tmp_path / "missing.mp4"))
        assert missing_report["valid"] is True
        assert missing_report["reachable"] is False
        assert "not found" in (missing_report["error"] or "").lower()

        dir_report = probe_rtsp.probe_source(str(tmp_path))
        assert dir_report["valid"] is True
        assert dir_report["reachable"] is False
        assert "directory" in (dir_report["error"] or "").lower()

    def test_device_index_probe(self) -> None:
        report = probe_rtsp.probe_source("0")
        assert report["valid"] is True
        assert report["reachable"] is True
        assert report["kind"] == "device"
        assert report["device_index"] == 0

    def test_ffprobe_unavailable_graceful(self, tcp_listener: int) -> None:
        url = f"rtsp://127.0.0.1:{tcp_listener}/cam1"
        with mock.patch("scripts.probe_rtsp.shutil.which", return_value=None):
            report = probe_rtsp.probe_source(url, timeout_s=2.0, check_ffprobe=True)
        assert report["reachable"] is True
        assert report["ffprobe"]["available"] is False
        assert report["ffprobe"]["ok"] is False

    def test_ffprobe_metadata_and_credential_redaction(self, tcp_listener: int) -> None:
        url = f"rtsp://secret_u:secret_p@127.0.0.1:{tcp_listener}/cam1"
        fake_json = json.dumps(
            {
                "streams": [
                    {
                        "codec_type": "video",
                        "codec_name": "h264",
                        "width": 1920,
                        "height": 1080,
                        "avg_frame_rate": "30/1",
                    }
                ],
                "format": {
                    "format_name": "rtsp",
                    "filename": url,
                    "bit_rate": "4000000",
                },
            }
        )
        fake_proc = subprocess.CompletedProcess(args=["ffprobe"], returncode=0, stdout=fake_json, stderr="")
        with (
            mock.patch("scripts.probe_rtsp.shutil.which", return_value="/usr/bin/ffprobe"),
            mock.patch("scripts.probe_rtsp.subprocess.run", return_value=fake_proc),
        ):
            report = probe_rtsp.probe_source(url, timeout_s=2.0, check_ffprobe=True)

        assert report["ffprobe"]["available"] is True
        assert report["ffprobe"]["ok"] is True
        assert report["ffprobe"]["streams"][0]["codec_name"] == "h264"
        assert report["ffprobe"]["streams"][0]["width"] == 1920
        serialized = json.dumps(report)
        assert "secret_u" not in serialized
        assert "secret_p" not in serialized


class TestCli:
    def test_cli_multi_source_json_all_reachable(
        self,
        tcp_listener: int,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        clip = tmp_path / "demo.mp4"
        clip.write_bytes(b"fake-video-bytes")
        secret_url = f"rtsp://admin_hidden:UltraSecretPwd!@127.0.0.1:{tcp_listener}/cam_north"

        exit_code = probe_rtsp.main(
            [
                "--source",
                secret_url,
                "--source",
                str(clip),
                "--source",
                "0",
                "--timeout",
                "2.0",
                "--json",
            ]
        )
        captured = capsys.readouterr()
        assert exit_code == 0
        assert "admin_hidden" not in captured.out
        assert "UltraSecretPwd!" not in captured.out
        assert "admin_hidden" not in captured.err
        assert "UltraSecretPwd!" not in captured.err

        data = json.loads(captured.out)
        assert data["ok"] is True
        assert data["total"] == 3
        assert data["reachable"] == 3
        assert data["unreachable"] == 0
        assert [r["kind"] for r in data["results"]] == ["rtsp", "file", "device"]
        assert data["results"][0]["source"] == f"rtsp://***:***@127.0.0.1:{tcp_listener}/cam_north"

    def test_cli_multi_source_json_partial_failure_returns_one(
        self,
        tcp_listener: int,
        closed_port: int,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        ok_url = f"rtsp://user_a:PassA123@127.0.0.1:{tcp_listener}/cam1"
        bad_url = f"rtsp://user_b:PassB456@127.0.0.1:{closed_port}/cam2"

        exit_code = probe_rtsp.main(
            ["--source", ok_url, "--source", bad_url, "--timeout", "1.0", "--json"]
        )
        captured = capsys.readouterr()
        assert exit_code == 1
        for secret in ("user_a", "PassA123", "user_b", "PassB456"):
            assert secret not in captured.out
            assert secret not in captured.err

        data = json.loads(captured.out)
        assert data["ok"] is False
        assert data["total"] == 2
        assert data["reachable"] == 1
        assert data["unreachable"] == 1
        assert data["results"][0]["reachable"] is True
        assert data["results"][1]["reachable"] is False

    def test_cli_subprocess_human_and_json_no_credential_leak(
        self,
        tcp_listener: int,
        closed_port: int,
    ) -> None:
        script_path = ROOT / "scripts" / "probe_rtsp.py"
        secret_ok = f"rtsp://op_secret:CredLeakTest1@127.0.0.1:{tcp_listener}/live"
        secret_fail = f"rtsp://op_secret2:CredLeakTest2@127.0.0.1:{closed_port}/live"

        proc_ok = subprocess.run(
            [sys.executable, str(script_path), "--source", secret_ok, "--timeout", "2.0"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc_ok.returncode == 0
        assert "[OK]" in proc_ok.stdout
        assert "op_secret" not in proc_ok.stdout
        assert "CredLeakTest1" not in proc_ok.stdout

        proc_fail = subprocess.run(
            [
                sys.executable,
                str(script_path),
                "--source",
                secret_ok,
                "--source",
                secret_fail,
                "--timeout",
                "1.0",
                "--json",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc_fail.returncode == 1
        combined = proc_fail.stdout + proc_fail.stderr
        for secret in ("op_secret", "CredLeakTest1", "op_secret2", "CredLeakTest2"):
            assert secret not in combined
        parsed = json.loads(proc_fail.stdout)
        assert parsed["ok"] is False
        assert parsed["reachable"] == 1
        assert parsed["unreachable"] == 1
