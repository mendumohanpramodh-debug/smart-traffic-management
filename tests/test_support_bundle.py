"""Self-contained pytest suite for scripts/support_bundle.py.

Requires zero optional ML/CV dependencies (no cv2, PyYAML, or YOLO weights).
"""

from __future__ import annotations

import json
import sqlite3
import sys
import tarfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import support_bundle  # noqa: E402


def _create_sample_db(db_path: Path) -> None:
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute(
            "CREATE TABLE users (id INTEGER PRIMARY KEY, username TEXT, password_hash TEXT)"
        )
        conn.execute(
            "INSERT INTO users (username, password_hash) VALUES (?, ?)",
            ("alice_admin", "pbkdf2:sha256:600000$SALT123$SUPER_SECRET_HASH_VALUE"),
        )
        conn.execute(
            "INSERT INTO users (username, password_hash) VALUES (?, ?)",
            ("bob_operator", "pbkdf2:sha256:600000$SALT456$ANOTHER_HASH_VALUE"),
        )
        conn.execute(
            "CREATE TABLE violations (id INTEGER PRIMARY KEY, lane TEXT, kind TEXT)"
        )
        conn.executemany(
            "INSERT INTO violations (lane, kind) VALUES (?, ?)",
            [("north", "red_light"), ("south", "footpath"), ("east", "red_light")],
        )
        conn.commit()
    finally:
        conn.close()


def test_redact_value_handles_secrets_urls_and_nested_structures() -> None:
    assert support_bundle.redact_value("secret_key", "super-secret-64-hex") == "[REDACTED]"
    assert support_bundle.redact_value("TRAFFIC_ADMIN_PASSWORD", "P@ssw0rd!") == "[REDACTED]"
    assert support_bundle.redact_value("api_key", "live-api-key-999") == "[REDACTED]"
    assert support_bundle.redact_value("auth_token", "tok_123456") == "[REDACTED]"

    # Empty/None secret values stay empty/None without leaking anything
    assert support_bundle.redact_value("api_key", "") == ""
    assert support_bundle.redact_value("api_key", None) is None

    # Safe non-secret keys remain untouched
    assert support_bundle.redact_value("TRAFFIC_COOKIE_SECURE", "1") == "1"
    assert support_bundle.redact_value("TRAFFIC_LOG_LEVEL", "INFO") == "INFO"
    assert support_bundle.redact_value("fps", 25) == 25

    # RTSP and HTTP URLs have embedded credentials scrubbed
    redacted_rtsp = support_bundle.redact_value(
        "camera_source", "rtsp://camuser:rtsp_secret_pass@192.168.1.50:554/h264"
    )
    assert "rtsp_secret_pass" not in redacted_rtsp
    assert "camuser" not in redacted_rtsp
    assert redacted_rtsp == "rtsp://[REDACTED]@192.168.1.50:554/h264"

    # Nested dicts and lists are recursively redacted
    nested = {
        "cameras": [
            "rtsp://admin:camPass1@10.0.0.10:554/stream1",
            "data/demo.mp4",
        ],
        "security": {
            "secret_key": "top-secret-signing-key",
            "api_key": "machine-api-key-xyz",
            "host": "127.0.0.1",
            "port": 5000,
        },
    }
    cleaned = support_bundle.redact_value("", nested)
    assert cleaned["cameras"][0] == "rtsp://[REDACTED]@10.0.0.10:554/stream1"
    assert cleaned["cameras"][1] == "data/demo.mp4"
    assert cleaned["security"]["secret_key"] == "[REDACTED]"
    assert cleaned["security"]["api_key"] == "[REDACTED]"
    assert cleaned["security"]["host"] == "127.0.0.1"
    assert cleaned["security"]["port"] == 5000


def test_full_bundle_creation_and_redaction(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Populate environment with safe and secret TRAFFIC_* vars plus unrelated vars
    monkeypatch.setenv("TRAFFIC_LOG_LEVEL", "DEBUG")
    monkeypatch.setenv("TRAFFIC_COOKIE_SECURE", "1")
    monkeypatch.setenv("TRAFFIC_CAMERA_SOURCE", "rtsp://ops:env_rtsp_pw@10.20.30.40:554/live")
    monkeypatch.setenv("TRAFFIC_ADMIN_PASSWORD", "env-admin-secret-pw")
    monkeypatch.setenv("TRAFFIC_SECRET_KEY", "env-signing-secret-key")
    monkeypatch.setenv("TRAFFIC_API_KEY", "env-machine-api-key")
    monkeypatch.setenv("UNRELATED_SECRET", "should-not-appear-at-all")

    config_path = tmp_path / "system_config.json"
    config_path.write_text(
        json.dumps(
            {
                "camera_source": "rtsp://operator:cfg_rtsp_pw@10.0.0.5:554/main",
                "fps": 25,
                "security": {
                    "host": "127.0.0.1",
                    "port": 5000,
                    "secret_key": "cfg-secret-key-value",
                    "api_key": "cfg-api-key-value",
                    "webhook_token": "cfg-webhook-token-value",
                },
            }
        ),
        encoding="utf-8",
    )

    db_path = tmp_path / "traffic.db"
    _create_sample_db(db_path)

    log_path = tmp_path / "traffic.log"
    log_lines = [f"2026-01-01T00:00:{i:02d}Z INFO heartbeat line {i}\n" for i in range(15)]
    log_lines.extend(
        [
            "2026-01-01T00:01:00Z INFO connecting to rtsp://cam:log_rtsp_pw@10.0.0.9:554/stream\n",
            "2026-01-01T00:01:01Z WARN auth failed Authorization: Bearer jwt_secret_token_999\n",
            "2026-01-01T00:01:02Z WARN header X-API-Key: header_api_key_secret\n",
            "2026-01-01T00:01:03Z INFO bootstrap password=log_inline_password_123\n",
            "2026-01-01T00:01:04Z INFO callback https://hooks.example.com/ev?token=query_secret_tok\n",
        ]
    )
    log_path.write_text("".join(log_lines), encoding="utf-8")

    output_path = tmp_path / "out" / "support_bundle.tar.gz"
    rc = support_bundle.main(
        [
            "--output",
            str(output_path),
            "--config",
            str(config_path),
            "--db",
            str(db_path),
            "--log-file",
            str(log_path),
            "--max-log-lines",
            "6",
        ]
    )
    assert rc == 0
    assert output_path.is_file()

    with tarfile.open(output_path, "r:gz") as tar:
        names = tar.getnames()
        expected = [
            "config_redacted.json",
            "db_summary.json",
            "logs/traffic.log",
            "manifest.json",
            "system_info.json",
        ]
        assert sorted(names) == expected

        members: dict[str, str] = {}
        for name in names:
            extracted = tar.extractfile(name)
            assert extracted is not None
            members[name] = extracted.read().decode("utf-8")

    # Verify manifest.json
    manifest = json.loads(members["manifest.json"])
    assert manifest["bundle_version"] == support_bundle.BUNDLE_VERSION
    assert "timestamp" in manifest and manifest["timestamp"]
    assert manifest["included_files"] == expected
    assert manifest["skipped"] == []

    # Verify system_info.json
    sys_info = json.loads(members["system_info.json"])
    assert sys_info["python_version"]
    assert sys_info["platform"]
    assert sys_info["cpu_count"] is None or sys_info["cpu_count"] >= 1
    assert sys_info["env"]["TRAFFIC_LOG_LEVEL"] == "DEBUG"
    assert sys_info["env"]["TRAFFIC_COOKIE_SECURE"] == "1"
    assert sys_info["env"]["TRAFFIC_CAMERA_SOURCE"] == "rtsp://[REDACTED]@10.20.30.40:554/live"
    assert sys_info["env"]["TRAFFIC_ADMIN_PASSWORD"] == "[REDACTED]"
    assert sys_info["env"]["TRAFFIC_SECRET_KEY"] == "[REDACTED]"
    assert sys_info["env"]["TRAFFIC_API_KEY"] == "[REDACTED]"
    assert "UNRELATED_SECRET" not in sys_info["env"]

    # Verify config_redacted.json
    cfg = json.loads(members["config_redacted.json"])
    assert cfg["camera_source"] == "rtsp://[REDACTED]@10.0.0.5:554/main"
    assert cfg["fps"] == 25
    assert cfg["security"]["secret_key"] == "[REDACTED]"
    assert cfg["security"]["api_key"] == "[REDACTED]"
    assert cfg["security"]["webhook_token"] == "[REDACTED]"
    assert cfg["security"]["host"] == "127.0.0.1"

    # Verify db_summary.json (schema & counts only, no PII or hashes)
    db_summary = json.loads(members["db_summary.json"])
    assert db_summary["file_size_bytes"] > 0
    assert db_summary["journal_mode"].lower() == "wal"
    assert db_summary["quick_check"] == ["ok"]
    assert db_summary["tables"] == ["users", "violations"]
    assert db_summary["row_counts"] == {"users": 2, "violations": 3}

    # Verify log tailing (--max-log-lines 6) and scrubbing
    log_text = members["logs/traffic.log"]
    assert len(log_text.splitlines()) == 6
    assert "heartbeat line 14" in log_text
    assert "heartbeat line 0" not in log_text
    assert "rtsp://[REDACTED]@10.0.0.9:554/stream" in log_text
    assert "Authorization: Bearer [REDACTED]" in log_text
    assert "X-API-Key: [REDACTED]" in log_text
    assert "password=[REDACTED]" in log_text
    assert "token=[REDACTED]" in log_text

    # Confirm zero secrets or PII/password hashes appear anywhere in the entire archive
    combined_archive_text = "\n".join(members.values())
    forbidden_substrings = [
        "env_rtsp_pw",
        "env-admin-secret-pw",
        "env-signing-secret-key",
        "env-machine-api-key",
        "should-not-appear-at-all",
        "cfg_rtsp_pw",
        "cfg-secret-key-value",
        "cfg-api-key-value",
        "cfg-webhook-token-value",
        "log_rtsp_pw",
        "jwt_secret_token_999",
        "header_api_key_secret",
        "log_inline_password_123",
        "query_secret_tok",
        "SUPER_SECRET_HASH_VALUE",
        "ANOTHER_HASH_VALUE",
        "alice_admin",
        "bob_operator",
    ]
    for secret in forbidden_substrings:
        assert secret not in combined_archive_text, f"Leaked sensitive value: {secret}"


def test_dry_run_json_outputs_manifest_without_writing_archive(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config_path = tmp_path / "cfg.json"
    config_path.write_text('{"fps": 30}', encoding="utf-8")
    output_path = tmp_path / "should_not_exist.tar.gz"

    rc = support_bundle.main(
        [
            "--dry-run",
            "--json",
            "--output",
            str(output_path),
            "--config",
            str(config_path),
        ]
    )
    assert rc == 0
    assert not output_path.exists()

    captured = capsys.readouterr()
    manifest = json.loads(captured.out)
    assert manifest["bundle_version"] == support_bundle.BUNDLE_VERSION
    assert "timestamp" in manifest
    assert sorted(manifest["included_files"]) == [
        "config_redacted.json",
        "manifest.json",
        "system_info.json",
    ]


def test_missing_optional_inputs_handled_gracefully(tmp_path: Path) -> None:
    # 1. All optional inputs omitted
    output_minimal = tmp_path / "minimal.tar.gz"
    rc = support_bundle.main(["--output", str(output_minimal)])
    assert rc == 0
    with tarfile.open(output_minimal, "r:gz") as tar:
        assert sorted(tar.getnames()) == ["manifest.json", "system_info.json"]

    # 2. Non-existent paths provided for config, db, and log-file
    output_missing = tmp_path / "missing_inputs.tar.gz"
    rc = support_bundle.main(
        [
            "--output",
            str(output_missing),
            "--config",
            str(tmp_path / "no_such_config.json"),
            "--db",
            str(tmp_path / "no_such.db"),
            "--log-file",
            str(tmp_path / "no_such.log"),
        ]
    )
    assert rc == 0
    with tarfile.open(output_missing, "r:gz") as tar:
        assert sorted(tar.getnames()) == ["manifest.json", "system_info.json"]
        manifest_file = tar.extractfile("manifest.json")
        assert manifest_file is not None
        manifest = json.loads(manifest_file.read().decode("utf-8"))
        skipped_artifacts = {item["artifact"] for item in manifest["skipped"]}
        assert skipped_artifacts == {
            "config_redacted.json",
            "db_summary.json",
            "logs/no_such.log",
        }


def test_output_required_unless_dry_run(capsys: pytest.CaptureFixture[str]) -> None:
    rc = support_bundle.main([])
    assert rc == 2
    assert "--output is required" in capsys.readouterr().err


def test_invalid_config_and_non_sqlite_db_degrade_gracefully(tmp_path: Path) -> None:
    bad_cfg = tmp_path / "bad.json"
    bad_cfg.write_text("{not valid json", encoding="utf-8")

    bad_db = tmp_path / "bad.db"
    bad_db.write_text("definitely not a sqlite database", encoding="utf-8")

    files = support_bundle.collect_bundle_files(
        config_path=bad_cfg,
        db_path=bad_db,
        env={},
    )
    cfg_data = json.loads(files["config_redacted.json"].decode("utf-8"))
    db_data = json.loads(files["db_summary.json"].decode("utf-8"))
    assert "error" in cfg_data
    assert "error" in db_data
