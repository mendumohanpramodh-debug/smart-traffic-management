"""Stdlib-only validation tests for the AWS ECS Fargate + ALB Terraform module.

These tests intentionally avoid requiring PyYAML or the `terraform` binary so
they run cleanly in any Python CI environment.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
TF_DIR = ROOT / "deploy" / "terraform" / "aws"
TF_FILES = ("main.tf", "variables.tf", "outputs.tf")


def _read(filename: str) -> str:
    return (TF_DIR / filename).read_text(encoding="utf-8")


def _extract_block(text: str, header_pattern: str) -> str:
    """Return the full HCL block body matching `header_pattern` (including outer braces)."""
    match = re.search(header_pattern, text)
    assert match, f"Could not find HCL block matching: {header_pattern}"
    start = text.find("{", match.start())
    assert start != -1, f"Missing opening brace for block: {header_pattern}"

    depth = 0
    in_string = False
    escaped = False
    i = start
    while i < len(text):
        ch = text[i]
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
        else:
            if ch == '"':
                in_string = True
            elif ch == "#" or text[i : i + 2] == "//":
                newline = text.find("\n", i)
                i = len(text) if newline == -1 else newline
                continue
            elif text[i : i + 2] == "/*":
                end_comment = text.find("*/", i + 2)
                assert end_comment != -1, "Unterminated block comment"
                i = end_comment + 2
                continue
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    return text[start : i + 1]
        i += 1
    raise AssertionError(f"Unclosed HCL block matching: {header_pattern}")


def _check_hcl_balance(text: str, filename: str) -> None:
    """Verify balanced {}, [], (), quotes, block comments, and heredocs in HCL."""
    pairs = {"{": "}", "[": "]", "(": ")"}
    closing = set(pairs.values())
    stack: list[tuple[str, int]] = []

    i = 0
    line = 1
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "\n":
            line += 1
            i += 1
            continue

        # Single-line comments (# or //)
        if ch == "#" or text[i : i + 2] == "//":
            newline = text.find("\n", i)
            if newline == -1:
                break
            i = newline
            continue

        # Multi-line block comments (/* ... */)
        if text[i : i + 2] == "/*":
            end_comment = text.find("*/", i + 2)
            assert end_comment != -1, f"{filename}:{line}: unterminated /* comment"
            line += text[i : end_comment + 2].count("\n")
            i = end_comment + 2
            continue

        # Heredocs (<<EOF or <<-EOF)
        if text[i : i + 2] == "<<":
            heredoc_match = re.match(r"<<-?([A-Za-z_][A-Za-z0-9_]*)[ \t]*\n", text[i:])
            if heredoc_match:
                marker = heredoc_match.group(1)
                i += heredoc_match.end()
                line += 1
                end_pattern = re.compile(rf"^[ \t]*{re.escape(marker)}[ \t]*$", re.MULTILINE)
                end_match = end_pattern.search(text, i)
                assert end_match is not None, f"{filename}:{line}: unterminated heredoc <<{marker}"
                line += text[i : end_match.end()].count("\n")
                i = end_match.end()
                continue

        # Double-quoted strings (supports \" escapes)
        if ch == '"':
            start_line = line
            i += 1
            escaped = False
            closed = False
            while i < n:
                c = text[i]
                if c == "\n":
                    line += 1
                if escaped:
                    escaped = False
                elif c == "\\":
                    escaped = True
                elif c == '"':
                    closed = True
                    i += 1
                    break
                i += 1
            assert closed, f"{filename}:{start_line}: unterminated string literal"
            continue

        if ch in pairs:
            stack.append((ch, line))
        elif ch in closing:
            assert stack, f"{filename}:{line}: unexpected closing '{ch}'"
            opener, open_line = stack.pop()
            assert pairs[opener] == ch, (
                f"{filename}:{line}: mismatched '{opener}' (line {open_line}) and '{ch}'"
            )

        i += 1

    assert not stack, f"{filename}: unclosed delimiters remaining: {stack}"


def test_required_module_files_exist():
    for name in (*TF_FILES, "README.md"):
        path = TF_DIR / name
        assert path.is_file(), f"Missing required Terraform module file: {path}"
        assert path.stat().st_size > 0, f"Terraform module file is empty: {path}"


@pytest.mark.parametrize("filename", TF_FILES)
def test_hcl_syntax_is_balanced(filename: str):
    _check_hcl_balance(_read(filename), filename)


def test_no_duplicate_declarations():
    main_tf = _read("main.tf")
    resources = re.findall(r'resource\s+"([^"]+)"\s+"([^"]+)"', main_tf)
    assert len(resources) == len(set(resources)), f"Duplicate resource declarations: {resources}"

    variables = re.findall(r'variable\s+"([^"]+)"', _read("variables.tf"))
    assert len(variables) == len(set(variables)), f"Duplicate variable declarations: {variables}"

    outputs = re.findall(r'output\s+"([^"]+)"', _read("outputs.tf"))
    assert len(outputs) == len(set(outputs)), f"Duplicate output declarations: {outputs}"


def test_required_aws_resources_present():
    main_tf = _read("main.tf")
    declared_types = set(re.findall(r'resource\s+"([^"]+)"\s+"[^"]+"', main_tf))
    required_types = {
        "aws_ecs_cluster",
        "aws_ecs_service",
        "aws_ecs_task_definition",
        "aws_lb",
        "aws_lb_target_group",
        "aws_lb_listener",
        "aws_efs_file_system",
        "aws_efs_mount_target",
        "aws_efs_access_point",
        "aws_cloudwatch_log_group",
        "aws_iam_role",
        "aws_security_group",
    }
    missing = required_types - declared_types
    assert not missing, f"Missing required Terraform resources in main.tf: {sorted(missing)}"


def test_ecs_service_enforces_single_instance_guard():
    service_block = _extract_block(_read("main.tf"), r'resource\s+"aws_ecs_service"\s+"app"')

    assert re.search(r"\bdesired_count\s*=\s*1\b", service_block), (
        "aws_ecs_service must pin desired_count = 1 for SQLite/camera safety"
    )
    assert re.search(r"\bdeployment_minimum_healthy_percent\s*=\s*0\b", service_block), (
        "aws_ecs_service must set deployment_minimum_healthy_percent = 0"
    )
    assert re.search(r"\bdeployment_maximum_percent\s*=\s*100\b", service_block), (
        "aws_ecs_service must set deployment_maximum_percent = 100"
    )
    assert re.search(r"\bassign_public_ip\s*=\s*false\b", service_block), (
        "ECS Fargate tasks must run in private subnets with assign_public_ip = false"
    )


def test_alb_health_check_and_tls_listeners():
    main_tf = _read("main.tf")

    tg_block = _extract_block(main_tf, r'resource\s+"aws_lb_target_group"\s+"app"')
    assert re.search(r'\bpath\s*=\s*"/healthz"', tg_block), (
        "ALB target group health check must probe /healthz"
    )
    assert re.search(r'\bmatcher\s*=\s*"200"', tg_block)

    http_block = _extract_block(main_tf, r'resource\s+"aws_lb_listener"\s+"http"')
    assert re.search(r"\bport\s*=\s*80\b", http_block)
    assert re.search(r'\btype\s*=\s*"redirect"', http_block)
    assert re.search(r'\bprotocol\s*=\s*"HTTPS"', http_block)
    assert re.search(r'\bport\s*=\s*"443"', http_block)
    assert re.search(r'\bstatus_code\s*=\s*"HTTP_301"', http_block)

    https_block = _extract_block(main_tf, r'resource\s+"aws_lb_listener"\s+"https"')
    assert re.search(r"\bport\s*=\s*443\b", https_block)
    assert re.search(r'\bprotocol\s*=\s*"HTTPS"', https_block)
    assert re.search(r"\bcertificate_arn\s*=\s*var\.acm_certificate_arn\b", https_block)


def test_efs_persistent_volume_for_app_data():
    main_tf = _read("main.tf")

    efs_block = _extract_block(main_tf, r'resource\s+"aws_efs_file_system"\s+"data"')
    assert re.search(r"\bencrypted\s*=\s*true\b", efs_block), "EFS must be encrypted at rest"

    task_block = _extract_block(main_tf, r'resource\s+"aws_ecs_task_definition"\s+"app"')
    assert re.search(r'\btransit_encryption\s*=\s*"ENABLED"', task_block), (
        "EFS volume must enable transit encryption"
    )
    assert re.search(r'\bcontainerPath\s*=\s*"/app/data"', task_block), (
        "EFS volume must mount at /app/data"
    )
    assert '"/app/data/traffic.db"' in task_block


def test_required_variables_and_secrets_manager_wiring():
    variables_tf = _read("variables.tf")
    declared_vars = set(re.findall(r'variable\s+"([^"]+)"', variables_tf))
    required_vars = {
        "container_image",
        "vpc_id",
        "public_subnet_ids",
        "private_subnet_ids",
        "acm_certificate_arn",
        "traffic_secret_key_arn",
        "traffic_api_key_arn",
        "traffic_admin_password_arn",
    }
    missing = required_vars - declared_vars
    assert not missing, f"Missing required variables in variables.tf: {sorted(missing)}"

    task_block = _extract_block(_read("main.tf"), r'resource\s+"aws_ecs_task_definition"\s+"app"')
    for env_name, var_name in (
        ("TRAFFIC_SECRET_KEY", "var.traffic_secret_key_arn"),
        ("TRAFFIC_API_KEY", "var.traffic_api_key_arn"),
        ("TRAFFIC_ADMIN_PASSWORD", "var.traffic_admin_password_arn"),
    ):
        assert re.search(
            rf'name\s*=\s*"{env_name}"\s*,\s*valueFrom\s*=\s*{re.escape(var_name)}',
            task_block,
        ), f"{env_name} must be injected via Secrets Manager ({var_name})"
        assert not re.search(
            rf'name\s*=\s*"{env_name}"\s*,\s*value\s*=',
            task_block,
        ), f"{env_name} must never be set as a plaintext environment value"


def test_required_outputs_declared():
    outputs_tf = _read("outputs.tf")
    declared_outputs = set(re.findall(r'output\s+"([^"]+)"', outputs_tf))
    required_outputs = {
        "alb_dns_name",
        "service_url",
        "ecs_cluster_name",
        "ecs_service_name",
        "efs_file_system_id",
        "cloudwatch_log_group_name",
    }
    missing = required_outputs - declared_outputs
    assert not missing, f"Missing required outputs in outputs.tf: {sorted(missing)}"


def test_least_privilege_security_groups():
    main_tf = _read("main.tf")

    ecs_ingress = _extract_block(
        main_tf, r'resource\s+"aws_vpc_security_group_ingress_rule"\s+"ecs_from_alb"'
    )
    assert "aws_security_group.alb.id" in ecs_ingress
    assert "0.0.0.0/0" not in ecs_ingress

    efs_ingress = _extract_block(
        main_tf, r'resource\s+"aws_vpc_security_group_ingress_rule"\s+"efs_from_ecs"'
    )
    assert "aws_security_group.ecs_tasks.id" in efs_ingress
    assert re.search(r"\bfrom_port\s*=\s*2049\b", efs_ingress)
    assert "0.0.0.0/0" not in efs_ingress


def test_zero_hardcoded_secrets():
    forbidden_patterns = (
        (r"AKIA[0-9A-Z]{16}", "Hardcoded AWS access key ID detected"),
        (r"ASIA[0-9A-Z]{16}", "Hardcoded AWS temporary access key ID detected"),
        (r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----", "Hardcoded private key detected"),
        (r'(?i)(?:secret_key|api_key|admin_password)\s*=\s*"[^"$]+"', "Hardcoded secret literal"),
    )
    for filename in TF_FILES:
        content = _read(filename)
        for pattern, message in forbidden_patterns:
            assert not re.search(pattern, content), f"{filename}: {message}"


def test_readme_documents_deployment_and_secrets():
    readme = _read("README.md")
    for required_term in (
        "terraform init",
        "terraform apply",
        "TRAFFIC_SECRET_KEY",
        "TRAFFIC_API_KEY",
        "TRAFFIC_ADMIN_PASSWORD",
        "/healthz",
        "/app/data",
        "desired_count = 1",
    ):
        assert required_term in readme, f"README.md is missing documentation for: {required_term}"
