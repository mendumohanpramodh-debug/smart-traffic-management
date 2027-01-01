"""Stdlib-only validation tests for turnkey Cloud PaaS deployment templates.

Validates ``fly.toml`` (via ``tomllib``), ``railway.json`` (via ``json``), and
``render.yaml`` (via a lightweight stdlib line/regex parser with no ``PyYAML``
dependency) for health checks, persistent storage, single-instance constraints,
and absence of hardcoded secrets.
"""

from __future__ import annotations

import json
import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FLY_TOML = ROOT / "fly.toml"
RENDER_YAML = ROOT / "render.yaml"
RAILWAY_JSON = ROOT / "railway.json"
DOCKERFILE = ROOT / "Dockerfile"

SECRET_ENV_KEYS = (
    "TRAFFIC_SECRET_KEY",
    "TRAFFIC_API_KEY",
    "TRAFFIC_ADMIN_PASSWORD",
)

FORBIDDEN_SECRET_PATTERNS = (
    re.compile(r"replace-with-", re.IGNORECASE),
    re.compile(r"ChangeMe", re.IGNORECASE),
    re.compile(r"BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY"),
    re.compile(r"\b(?:ghp|gho|sk_live|rk_live|AKIA)[A-Za-z0-9_]{8,}\b"),
)


def _strip_yaml_quotes(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
        return value[1:-1]
    return value


def _parse_render_env_vars(text: str) -> dict[str, dict[str, str]]:
    """Parse ``envVars:`` list items from ``render.yaml`` without PyYAML."""
    env_vars: dict[str, dict[str, str]] = {}
    in_env_vars = False
    env_indent = -1
    current_key: str | None = None

    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue

        indent = len(raw_line) - len(raw_line.lstrip(" "))
        if not in_env_vars:
            if stripped == "envVars:":
                in_env_vars = True
                env_indent = indent
            continue

        if indent <= env_indent:
            break

        item_match = re.match(r"^-\s+key:\s*(.+)$", stripped)
        if item_match:
            current_key = _strip_yaml_quotes(item_match.group(1))
            env_vars[current_key] = {}
            continue

        if current_key is not None:
            kv_match = re.match(r"^([A-Za-z0-9_]+):\s*(.+)$", stripped)
            if kv_match:
                k, v = kv_match.group(1), _strip_yaml_quotes(kv_match.group(2))
                env_vars[current_key][k] = v

    return env_vars


def _parse_render_disk(text: str) -> dict[str, str]:
    """Parse the ``disk:`` mapping from ``render.yaml`` without PyYAML."""
    disk: dict[str, str] = {}
    in_disk = False
    disk_indent = -1

    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue

        indent = len(raw_line) - len(raw_line.lstrip(" "))
        if not in_disk:
            if stripped == "disk:":
                in_disk = True
                disk_indent = indent
            continue

        if indent <= disk_indent:
            break

        kv_match = re.match(r"^([A-Za-z0-9_]+):\s*(.+)$", stripped)
        if kv_match:
            disk[kv_match.group(1)] = _strip_yaml_quotes(kv_match.group(2))

    return disk


# ---------------------------------------------------------------------------
# Fly.io (fly.toml)
# ---------------------------------------------------------------------------


def test_fly_toml_valid_structure_and_build():
    assert FLY_TOML.is_file(), "fly.toml must exist at repository root"
    data = tomllib.loads(FLY_TOML.read_text(encoding="utf-8"))

    assert data.get("app")
    build = data.get("build", {})
    assert build.get("dockerfile") == "Dockerfile"
    assert (ROOT / build["dockerfile"]).is_file()


def test_fly_toml_http_service_healthcheck_and_single_instance():
    data = tomllib.loads(FLY_TOML.read_text(encoding="utf-8"))
    http = data["http_service"]

    assert http["internal_port"] == 5000
    assert http["force_https"] is True
    assert http["min_machines_running"] == 1
    assert http.get("auto_stop_machines") in ("off", False)

    checks = http.get("checks", [])
    assert checks, "fly.toml must define at least one HTTP health check"
    assert any(c.get("path") == "/healthz" for c in checks)


def test_fly_toml_persistence_and_proxy_env():
    data = tomllib.loads(FLY_TOML.read_text(encoding="utf-8"))

    mounts = data.get("mounts")
    if isinstance(mounts, dict):
        mounts = [mounts]
    assert isinstance(mounts, list) and mounts, "fly.toml must define a persistent mount"
    assert any(m.get("destination") == "/app/data" for m in mounts)

    env = data.get("env", {})
    assert env.get("TRAFFIC_TRUST_PROXY") == "1"
    assert env.get("TRAFFIC_COOKIE_SECURE") == "1"
    assert env.get("TRAFFIC_DB_PATH", "").startswith("/app/data/")


def test_fly_toml_has_no_hardcoded_secrets():
    data = tomllib.loads(FLY_TOML.read_text(encoding="utf-8"))
    env = data.get("env", {})
    for secret_key in SECRET_ENV_KEYS:
        assert secret_key not in env, f"{secret_key} must be set via fly secrets, not fly.toml [env]"


# ---------------------------------------------------------------------------
# Render (render.yaml)
# ---------------------------------------------------------------------------


def test_render_yaml_service_healthcheck_and_disk():
    assert RENDER_YAML.is_file(), "render.yaml must exist at repository root"
    text = RENDER_YAML.read_text(encoding="utf-8")

    assert re.search(r"^services:\s*$", text, re.MULTILINE)
    assert re.search(r"^\s*-\s+type:\s*web\s*$", text, re.MULTILINE)
    assert re.search(r"^\s+env:\s*docker\s*$", text, re.MULTILINE)
    assert re.search(r"^\s+dockerfilePath:\s*\.?/Dockerfile\s*$", text, re.MULTILINE)
    assert re.search(r"^\s+healthCheckPath:\s*/healthz\s*$", text, re.MULTILINE)
    assert re.search(r"^\s+numInstances:\s*1\s*$", text, re.MULTILINE)

    disk = _parse_render_disk(text)
    assert disk.get("mountPath") == "/app/data"
    assert int(disk.get("sizeGB", "0")) >= 1


def test_render_yaml_env_vars_and_secret_handling():
    text = RENDER_YAML.read_text(encoding="utf-8")
    env_vars = _parse_render_env_vars(text)

    assert env_vars.get("TRAFFIC_TRUST_PROXY", {}).get("value") == "1"
    assert env_vars.get("TRAFFIC_COOKIE_SECURE", {}).get("value") == "1"
    assert env_vars.get("TRAFFIC_DB_PATH", {}).get("value", "").startswith("/app/data/")

    for generated_key in ("TRAFFIC_SECRET_KEY", "TRAFFIC_API_KEY"):
        entry = env_vars.get(generated_key, {})
        assert entry.get("generateValue") == "true", f"{generated_key} must use generateValue: true"
        assert "value" not in entry, f"{generated_key} must not have a hardcoded value"

    admin_pw = env_vars.get("TRAFFIC_ADMIN_PASSWORD", {})
    assert admin_pw.get("sync") == "false", "TRAFFIC_ADMIN_PASSWORD must use sync: false"
    assert "value" not in admin_pw, "TRAFFIC_ADMIN_PASSWORD must not have a hardcoded value"


# ---------------------------------------------------------------------------
# Railway (railway.json)
# ---------------------------------------------------------------------------


def test_railway_json_schema_build_and_deploy():
    assert RAILWAY_JSON.is_file(), "railway.json must exist at repository root"
    data = json.loads(RAILWAY_JSON.read_text(encoding="utf-8"))

    assert data.get("$schema", "").startswith("https://railway.app/")

    build = data.get("build", {})
    assert build.get("builder") == "DOCKERFILE"
    assert build.get("dockerfilePath") == "Dockerfile"
    assert (ROOT / build["dockerfilePath"]).is_file()

    deploy = data.get("deploy", {})
    assert deploy.get("healthcheckPath") == "/healthz"
    assert deploy.get("numReplicas") == 1
    assert deploy.get("restartPolicyType") in ("ON_FAILURE", "ALWAYS", "NEVER")
    assert isinstance(deploy.get("restartPolicyMaxRetries"), int)
    assert deploy["restartPolicyMaxRetries"] >= 1


# ---------------------------------------------------------------------------
# Cross-template security and Dockerfile alignment
# ---------------------------------------------------------------------------


def test_all_templates_have_zero_hardcoded_secrets():
    for template_path in (FLY_TOML, RENDER_YAML, RAILWAY_JSON):
        content = template_path.read_text(encoding="utf-8")
        for pattern in FORBIDDEN_SECRET_PATTERNS:
            assert not pattern.search(content), (
                f"{template_path.name} matched forbidden secret pattern {pattern.pattern!r}"
            )
        # Ensure no secret key is assigned a literal value on any non-comment line.
        for line in content.splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            for secret_key in SECRET_ENV_KEYS:
                assert not re.search(rf"\b{secret_key}\s*=", stripped), (
                    f"{template_path.name} assigns a literal value to {secret_key}"
                )


def test_templates_align_with_dockerfile():
    dockerfile_text = DOCKERFILE.read_text(encoding="utf-8")
    assert re.search(r"^EXPOSE\s+5000\b", dockerfile_text, re.MULTILINE)
    assert "/healthz" in dockerfile_text
