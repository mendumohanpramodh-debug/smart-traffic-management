"""Stdlib-only validation suite for the GCP Cloud Run Terraform IaC module."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
TF_DIR = REPO_ROOT / "deploy" / "terraform" / "gcp"
TF_FILES = ("main.tf", "variables.tf", "outputs.tf")


def _read_text(filename: str) -> str:
    return (TF_DIR / filename).read_text(encoding="utf-8")


def _strip_hcl_comments(source: str) -> str:
    """Remove HCL # / // line comments and /* ... */ block comments outside strings."""
    out: list[str] = []
    i = 0
    n = len(source)
    in_string = False

    while i < n:
        ch = source[i]
        if in_string:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(source[i + 1])
                i += 2
                continue
            if ch == '"':
                in_string = False
            i += 1
            continue

        if ch == '"':
            in_string = True
            out.append(ch)
            i += 1
        elif ch == "#":
            while i < n and source[i] != "\n":
                i += 1
        elif ch == "/" and i + 1 < n and source[i + 1] == "/":
            while i < n and source[i] != "\n":
                i += 1
        elif ch == "/" and i + 1 < n and source[i + 1] == "*":
            i += 2
            while i + 1 < n and not (source[i] == "*" and source[i + 1] == "/"):
                i += 1
            i += 2
        else:
            out.append(ch)
            i += 1

    return "".join(out)


def _extract_hcl_block(source: str, header_pattern: str) -> str:
    """Extract the full braced body of the first HCL block matching header_pattern."""
    cleaned = _strip_hcl_comments(source)
    match = re.search(header_pattern, cleaned)
    assert match is not None, f"Could not find HCL block matching: {header_pattern}"

    brace_start = cleaned.find("{", match.end() - 1)
    assert brace_start != -1, f"Missing opening brace for block: {header_pattern}"

    depth = 0
    in_string = False
    i = brace_start
    while i < len(cleaned):
        ch = cleaned[i]
        if in_string:
            if ch == "\\" and i + 1 < len(cleaned):
                i += 2
                continue
            if ch == '"':
                in_string = False
        else:
            if ch == '"':
                in_string = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    return cleaned[brace_start : i + 1]
        i += 1

    raise AssertionError(f"Unclosed HCL block matching: {header_pattern}")


def _check_hcl_balance(source: str, filename: str) -> None:
    """Verify balanced quotes, braces, brackets, and parentheses in HCL source."""
    cleaned = _strip_hcl_comments(source)
    stack: list[tuple[str, int]] = []
    pairs = {"{": "}", "[": "]", "(": ")"}
    closing = {v: k for k, v in pairs.items()}

    in_string = False
    line = 1
    i = 0
    n = len(cleaned)

    while i < n:
        ch = cleaned[i]
        if ch == "\n":
            line += 1

        if in_string:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == '"':
                in_string = False
            i += 1
            continue

        if ch == '"':
            in_string = True
        elif ch in pairs:
            stack.append((ch, line))
        elif ch in closing:
            assert stack, f"{filename}:{line}: unexpected closing '{ch}'"
            opener, open_line = stack.pop()
            assert opener == closing[ch], (
                f"{filename}:{line}: mismatched '{ch}' closing '{opener}' from line {open_line}"
            )
        i += 1

    assert not in_string, f"{filename}: unclosed double-quoted string"
    assert not stack, f"{filename}: unclosed delimiter(s): {stack}"


def test_required_module_files_exist() -> None:
    for filename in (*TF_FILES, "README.md"):
        path = TF_DIR / filename
        assert path.is_file(), f"Missing required Terraform module file: {path}"
        assert path.read_text(encoding="utf-8").strip(), f"File is empty: {path}"


@pytest.mark.parametrize("filename", TF_FILES)
def test_hcl_syntax_balance(filename: str) -> None:
    _check_hcl_balance(_read_text(filename), filename)


def test_required_gcp_resources_declared() -> None:
    main_tf = _strip_hcl_comments(_read_text("main.tf"))
    required_resources = (
        "google_cloud_run_v2_service",
        "google_artifact_registry_repository",
        "google_service_account",
        "google_secret_manager_secret",
        "google_secret_manager_secret_iam_member",
        "google_project_iam_member",
    )
    for resource_type in required_resources:
        pattern = rf'resource\s+"{re.escape(resource_type)}"\s+"[^"]+"\s*\{{'
        assert re.search(pattern, main_tf), f"Missing required resource {resource_type} in main.tf"


def test_cloud_run_enforces_single_instance_safety() -> None:
    main_tf = _read_text("main.tf")
    service_block = _extract_hcl_block(main_tf, r'resource\s+"google_cloud_run_v2_service"\s+"[^"]+"\s*\{')
    scaling_block = _extract_hcl_block(service_block, r"\bscaling\s*\{")

    assert re.search(r"\bmax_instance_count\s*=\s*1\b", scaling_block), (
        "google_cloud_run_v2_service must lock max_instance_count = 1 for single-worker safety"
    )
    assert not re.search(r"\bmax_instance_count\s*=\s*(?!1\b)\S+", service_block), (
        "max_instance_count must not be overridden to anything other than 1"
    )


def test_cloud_run_healthz_startup_and_liveness_probes() -> None:
    main_tf = _read_text("main.tf")
    service_block = _extract_hcl_block(main_tf, r'resource\s+"google_cloud_run_v2_service"\s+"[^"]+"\s*\{')

    for probe_name in ("startup_probe", "liveness_probe"):
        probe_block = _extract_hcl_block(service_block, rf"\b{probe_name}\s*\{{")
        http_get_block = _extract_hcl_block(probe_block, r"\bhttp_get\s*\{")
        assert re.search(r'\bpath\s*=\s*"/healthz"', http_get_block), (
            f"{probe_name}.http_get must target /healthz"
        )


def test_secret_manager_env_references() -> None:
    main_tf = _read_text("main.tf")
    service_block = _extract_hcl_block(main_tf, r'resource\s+"google_cloud_run_v2_service"\s+"[^"]+"\s*\{')

    for secret_env in ("TRAFFIC_SECRET_KEY", "TRAFFIC_API_KEY", "TRAFFIC_ADMIN_PASSWORD"):
        env_block = _extract_hcl_block(
            service_block,
            rf'\benv\s*\{{\s*name\s*=\s*"{secret_env}"',
        )
        assert "secret_key_ref" in env_block, f"{secret_env} must be injected via secret_key_ref"
        assert "google_secret_manager_secret" in env_block, (
            f"{secret_env} must reference a google_secret_manager_secret resource"
        )
        assert not re.search(r'\bvalue\s*=\s*"', env_block), (
            f"{secret_env} must not use a plaintext value attribute"
        )


def test_least_privilege_service_account_and_cloud_logging() -> None:
    main_tf = _strip_hcl_comments(_read_text("main.tf"))
    service_block = _extract_hcl_block(main_tf, r'resource\s+"google_cloud_run_v2_service"\s+"[^"]+"\s*\{')

    assert re.search(r"\bservice_account\s*=\s*google_service_account\.runtime\.email\b", service_block), (
        "Cloud Run service must use the dedicated runtime service account"
    )
    assert '"roles/logging.logWriter"' in main_tf, "Runtime SA must grant roles/logging.logWriter for Cloud Logging"
    assert '"roles/secretmanager.secretAccessor"' in main_tf, (
        "Runtime SA must grant least-privilege roles/secretmanager.secretAccessor"
    )
    assert '"roles/artifactregistry.reader"' in main_tf, (
        "Runtime SA must grant repository-scoped roles/artifactregistry.reader"
    )
    for forbidden_role in ("roles/owner", "roles/editor", "roles/secretmanager.admin"):
        assert forbidden_role not in main_tf, f"Overly permissive IAM role found: {forbidden_role}"


def test_optional_data_volume_mounts_gcs_fuse_and_filestore() -> None:
    main_tf = _read_text("main.tf")
    service_block = _extract_hcl_block(main_tf, r'resource\s+"google_cloud_run_v2_service"\s+"[^"]+"\s*\{')

    assert 'execution_environment = "EXECUTION_ENVIRONMENT_GEN2"' in service_block, (
        "Cloud Run v2 Gen2 execution environment is required for GCS FUSE and NFS volume mounts"
    )
    assert re.search(r'\bmount_path\s*=\s*"/app/data"', service_block), (
        "Optional persistent volume must mount at /app/data"
    )
    assert re.search(r"\bgcs\s*\{", service_block), "GCS FUSE volume block must be configured"
    assert re.search(r"\bnfs\s*\{", service_block), "Filestore NFS volume block must be configured"


@pytest.mark.parametrize("filename", TF_FILES)
def test_zero_hardcoded_credentials(filename: str) -> None:
    content = _strip_hcl_comments(_read_text(filename))

    forbidden_patterns = (
        (r"\bsecret_data\s*=", "Inline secret_data is forbidden in Terraform configs"),
        (r'resource\s+"google_secret_manager_secret_version"', "Secret versions must be populated out-of-band"),
        (r"-----BEGIN [A-Z ]*PRIVATE KEY-----", "Hardcoded private key detected"),
        (r"AIza[0-9A-Za-z\-_]{35}", "Hardcoded GCP API key detected"),
        (r"AKIA[0-9A-Z]{16}", "Hardcoded AWS access key detected"),
        (
            r'variable\s+"[^"]*(?:secret_key|api_key|admin_password)[^"]*"',
            "Secret credential values must not be passed as Terraform input variables",
        ),
    )
    for pattern, message in forbidden_patterns:
        assert not re.search(pattern, content, flags=re.IGNORECASE), f"{filename}: {message}"


def test_variables_and_outputs_consistency() -> None:
    main_tf = _strip_hcl_comments(_read_text("main.tf"))
    variables_tf = _strip_hcl_comments(_read_text("variables.tf"))
    outputs_tf = _strip_hcl_comments(_read_text("outputs.tf"))

    declared_vars = set(re.findall(r'variable\s+"([a-zA-Z0-9_]+)"\s*\{', variables_tf))
    referenced_vars = set(re.findall(r"\bvar\.([a-zA-Z0-9_]+)\b", main_tf + "\n" + outputs_tf))

    missing_vars = referenced_vars - declared_vars
    assert not missing_vars, f"Referenced variables not declared in variables.tf: {sorted(missing_vars)}"

    url_output_block = _extract_hcl_block(outputs_tf, r'output\s+"service_url"\s*\{')
    assert "google_cloud_run_v2_service.traffic.uri" in url_output_block, (
        "outputs.tf must expose service_url from google_cloud_run_v2_service.traffic.uri"
    )


def test_readme_documents_plan_apply_and_secrets() -> None:
    readme = _read_text("README.md")
    assert "terraform plan" in readme, "README.md must document terraform plan"
    assert "terraform apply" in readme, "README.md must document terraform apply"
    assert "gcloud secrets versions add" in readme, (
        "README.md must document out-of-band Secret Manager version creation"
    )
    assert "max_instance_count = 1" in readme, "README.md must explain single-instance safety"
