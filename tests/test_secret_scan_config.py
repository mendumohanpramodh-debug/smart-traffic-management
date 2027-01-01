"""Validation tests for Gitleaks configuration and secret-scan workflow.

Stdlib-only (tomllib + re + pathlib + subprocess): requires no PyYAML or ML weights.
"""

from __future__ import annotations

import pathlib
import re
import subprocess
import tomllib

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
GITLEAKS_CONFIG = ROOT / ".gitleaks.toml"
WORKFLOW_FILE = ROOT / ".github" / "workflows" / "secret-scan.yml"
ENV_EXAMPLE = ROOT / ".env.example"

REQUIRED_RULE_IDS = {
    "stm-traffic-api-key",
    "stm-flask-secret-key",
    "stm-rtsp-credentials",
    "stm-backup-encryption-key",
    "stm-scoped-api-key",
}


def _load_gitleaks_config() -> dict:
    assert GITLEAKS_CONFIG.is_file(), f"Missing {GITLEAKS_CONFIG}"
    return tomllib.loads(GITLEAKS_CONFIG.read_text(encoding="utf-8"))


def _rules_by_id(config: dict) -> dict[str, dict]:
    return {rule["id"]: rule for rule in config.get("rules", [])}


def _extract_secret(rule: dict, text: str) -> str | None:
    match = re.search(rule["regex"], text)
    if not match:
        return None
    group_idx = rule.get("secretGroup", 0)
    return match.group(group_idx)


def _is_allowlisted_secret(config: dict, secret: str) -> bool:
    allowlist = config.get("allowlist", {})
    return any(re.search(pattern, secret) for pattern in allowlist.get("regexes", []))


def _is_allowlisted_path(config: dict, rel_path: str) -> bool:
    allowlist = config.get("allowlist", {})
    return any(re.search(pattern, rel_path) for pattern in allowlist.get("paths", []))


class TestGitleaksConfig:
    def test_parses_cleanly_and_extends_default(self):
        config = _load_gitleaks_config()
        assert config.get("extend", {}).get("useDefault") is True

    def test_required_custom_rules_present_and_valid(self):
        config = _load_gitleaks_config()
        rules = _rules_by_id(config)
        assert REQUIRED_RULE_IDS.issubset(rules.keys())

        for rule_id, rule in rules.items():
            assert rule.get("description"), f"Rule {rule_id} missing description"
            assert rule.get("regex"), f"Rule {rule_id} missing regex"
            compiled = re.compile(rule["regex"])
            secret_group = rule.get("secretGroup", 0)
            assert secret_group <= compiled.groups, (
                f"Rule {rule_id} secretGroup={secret_group} exceeds regex groups={compiled.groups}"
            )

    @pytest.mark.parametrize(
        ("rule_id", "sample", "expected_secret"),
        [
            (
                "stm-traffic-api-key",
                "TRAFFIC_API_KEY=9a8b7c6d5e4f3a2b1c0d9e8f7a6b5c4d",
                "9a8b7c6d5e4f3a2b1c0d9e8f7a6b5c4d",
            ),
            (
                "stm-traffic-api-key",
                'TRAFFIC_API_KEY: "kJ8mN2pQ5rS7tU9vW1xY3zA4"',
                "kJ8mN2pQ5rS7tU9vW1xY3zA4",
            ),
            (
                "stm-flask-secret-key",
                "FLASK_SECRET_KEY=0f1e2d3c4b5a69788796a5b4c3d2e1f0",
                "0f1e2d3c4b5a69788796a5b4c3d2e1f0",
            ),
            (
                "stm-flask-secret-key",
                'SECRET_KEY = "aBcDeFgHiJkLmNoPqRsTuVwXyZ012345"',
                "aBcDeFgHiJkLmNoPqRsTuVwXyZ012345",
            ),
            (
                "stm-flask-secret-key",
                "TRAFFIC_SECRET_KEY=4c7e9a1b3d5f802468ace013579bdf24",
                "4c7e9a1b3d5f802468ace013579bdf24",
            ),
            (
                "stm-rtsp-credentials",
                "TRAFFIC_CAMERA_SOURCE=rtsp://cam_ops:Tr4ff1cP4ss99@10.20.30.40:554/stream1",
                "Tr4ff1cP4ss99",
            ),
            (
                "stm-rtsp-credentials",
                "rtsps://operator:S3cur3C4mK3y@cams.city.local:322/live",
                "S3cur3C4mK3y",
            ),
            (
                "stm-backup-encryption-key",
                "BACKUP_ENCRYPTION_KEY=Zm9vYmFyYmF6cXV4MTIzNDU2Nzg5MDEyMzQ1Ng==",
                "Zm9vYmFyYmF6cXV4MTIzNDU2Nzg5MDEyMzQ1Ng==",
            ),
            (
                "stm-scoped-api-key",
                "Authorization: Bearer stm_live_8f7e6d5c4b3a291807f6e5d4c3b2a1",
                "stm_live_8f7e6d5c4b3a291807f6e5d4c3b2a1",
            ),
            (
                "stm-scoped-api-key",
                "api_token = 'stm_9a8b7c6d5e4f3a2b1c0d9e8f7a6b'",
                "stm_9a8b7c6d5e4f3a2b1c0d9e8f7a6b",
            ),
        ],
    )
    def test_custom_rules_match_realistic_leaks(self, rule_id: str, sample: str, expected_secret: str):
        config = _load_gitleaks_config()
        rule = _rules_by_id(config)[rule_id]
        extracted = _extract_secret(rule, sample)
        assert extracted == expected_secret
        assert not _is_allowlisted_secret(config, extracted), (
            f"Realistic secret for {rule_id} was unexpectedly allowlisted: {extracted}"
        )

    @pytest.mark.parametrize(
        "safe_sample",
        [
            "TRAFFIC_API_KEY=",
            "TRAFFIC_API_KEY=change-me-in-production-1234",
            "FLASK_SECRET_KEY=example_flask_secret_value_0000",
            "SECRET_KEY=dummy-secret-value-for-local-dev",
            "BACKUP_ENCRYPTION_KEY=replace-with-base64-encryption-key",
            "rtsp://127.0.0.1:554/live",
            "rtsp://camuser:***@127.0.0.1:554/live",
            "rtsp://operator:example_password@10.0.0.10:554/live",
            "stm_live_example_scoped_token_00000000",
            "stm_dummy_scoped_token_1234567890123456",
            "stm_change_me_scoped_token_123456789012",
            "SECRET_KEY=secret,",
        ],
    )
    def test_no_false_positives_on_placeholders_and_redacted_values(self, safe_sample: str):
        config = _load_gitleaks_config()
        for rule in config["rules"]:
            extracted = _extract_secret(rule, safe_sample)
            if extracted is not None:
                assert _is_allowlisted_secret(config, extracted), (
                    f"Rule {rule['id']} falsely flagged safe sample {safe_sample!r} "
                    f"(extracted {extracted!r})"
                )

    def test_no_false_positives_on_env_example(self):
        config = _load_gitleaks_config()
        assert ENV_EXAMPLE.is_file(), f"Missing {ENV_EXAMPLE}"
        assert _is_allowlisted_path(config, ".env.example")

        for line_no, line in enumerate(ENV_EXAMPLE.read_text(encoding="utf-8").splitlines(), start=1):
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            for rule in config["rules"]:
                extracted = _extract_secret(rule, stripped)
                if extracted is not None:
                    assert _is_allowlisted_secret(config, extracted), (
                        f".env.example:{line_no} matched rule {rule['id']} without allowlist match: {stripped!r}"
                    )

    def test_allowlist_covers_tests_env_example_and_placeholders(self):
        config = _load_gitleaks_config()
        allowlist = config.get("allowlist", {})
        assert allowlist.get("paths"), "allowlist.paths must be configured"
        assert allowlist.get("regexes"), "allowlist.regexes must be configured"

        for pattern in allowlist["paths"] + allowlist["regexes"]:
            re.compile(pattern)

        assert _is_allowlisted_path(config, ".env.example")
        assert _is_allowlisted_path(config, "tests/test_secret_scan_config.py")
        assert _is_allowlisted_path(config, "tests/test_config.py")
        assert not _is_allowlisted_path(config, "core/security.py")
        assert not _is_allowlisted_path(config, ".env")

        for placeholder in ("change-me", "example", "dummy"):
            assert _is_allowlisted_secret(config, placeholder), (
                f"Allowlist regexes must ignore placeholder {placeholder!r}"
            )


class TestSecretScanWorkflow:
    def test_workflow_exists_and_has_required_triggers(self):
        assert WORKFLOW_FILE.is_file(), f"Missing {WORKFLOW_FILE}"
        text = WORKFLOW_FILE.read_text(encoding="utf-8")

        assert re.search(r"(?m)^on:\s*$", text), "Workflow missing 'on:' block"
        assert re.search(r"(?m)^\s{2}push:\s*$", text), "Workflow missing 'push' trigger"
        assert re.search(r"(?m)^\s{4}branches:\s*\n\s{6}-\s*main\b|branches:\s*\[\s*['\"]?main['\"]?\s*\]", text), (
            "Workflow 'push' trigger must target 'main'"
        )
        assert re.search(r"(?m)^\s{2}pull_request:\s*$", text), "Workflow missing 'pull_request' trigger"
        assert re.search(r"(?m)^\s{2}workflow_dispatch:\s*$", text), "Workflow missing 'workflow_dispatch' trigger"

    def test_workflow_has_least_privilege_permissions(self):
        text = WORKFLOW_FILE.read_text(encoding="utf-8")
        perms_match = re.search(r"(?ms)^permissions:\s*\n((?:^[ \t]+.*\n?)*)", text)
        assert perms_match, "Workflow missing top-level 'permissions:' block"
        perms_block = perms_match.group(1)
        assert re.search(r"(?m)^\s+contents:\s*read\s*$", perms_block), (
            "Workflow permissions must set 'contents: read'"
        )
        assert not re.search(r":\s*write\b", perms_block), (
            "Secret-scan workflow should not request write permissions"
        )

    def test_workflow_has_concurrency_cancellation(self):
        text = WORKFLOW_FILE.read_text(encoding="utf-8")
        conc_match = re.search(r"(?ms)^concurrency:\s*\n((?:^[ \t]+.*\n?)*)", text)
        assert conc_match, "Workflow missing 'concurrency:' block"
        conc_block = conc_match.group(1)
        assert re.search(r"(?m)^\s+group:\s*\S+", conc_block), "concurrency missing 'group'"
        assert re.search(r"(?m)^\s+cancel-in-progress:\s*\S+", conc_block), (
            "concurrency missing 'cancel-in-progress'"
        )

    def test_workflow_runs_gitleaks_and_env_check(self):
        text = WORKFLOW_FILE.read_text(encoding="utf-8")
        assert "actions/checkout@v4" in text
        assert re.search(r"(?m)^\s+fetch-depth:\s*0\s*$", text), "Checkout must use fetch-depth: 0"
        assert "gitleaks/gitleaks-action@v2" in text
        assert ".gitleaks.toml" in text
        assert "git" in text and "ls-files" in text and ".env" in text

    def test_no_env_files_currently_tracked_in_git(self):
        tracked = subprocess.check_output(
            ["git", "ls-files"],
            cwd=str(ROOT),
            text=True,
        ).splitlines()
        allowed = {".env.example", ".env.sample", ".env.template"}
        flagged = [
            path
            for path in tracked
            if (pathlib.Path(path).name == ".env" or pathlib.Path(path).name.startswith(".env."))
            and pathlib.Path(path).name not in allowed
        ]
        assert not flagged, f"Tracked .env files found in repository: {flagged}"
