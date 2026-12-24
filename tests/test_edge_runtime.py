"""Self-contained edge-runtime hygiene and CPU-first compatibility tests.

Uses only the Python standard library and pytest (no cv2, PyYAML, torch,
or YOLO model weights) so it can run in minimal CPU/ARM edge environments
and with ``pytest --noconftest``.
"""

from __future__ import annotations

import ast
import json
import re
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent

CUDA_ONLY_PACKAGE_PATTERNS = (
    re.compile(r"^nvidia-cuda(?:-|$)"),
    re.compile(r"^cupy-cuda"),
    re.compile(r"^tensorrt(?:-|$)"),
)
CUDA_WHEEL_INDEX_RE = re.compile(r"/whl/cu\d+", re.IGNORECASE)

DEVELOPER_PATH_RE = re.compile(
    r"(?i)(?:^|[^A-Za-z0-9_])(?:[A-Z]:[/\\]Users[/\\]|/Users/|/home/[^/\s]+/)"
)

CORE_STDLIB_MODULES = (
    "core/config.py",
    "core/logging_setup.py",
    "core/db.py",
)

CUDA_BASE_IMAGE_RE = re.compile(r"(?:^|[/:_-])(?:nvidia/cuda|cuda|cudnn|tensorrt)(?:[/:_.-]|$)", re.IGNORECASE)
LIGHTWEIGHT_PYTHON_IMAGE_RE = re.compile(
    r"^(?:docker\.io/(?:library/)?)?python:[0-9]+(?:\.[0-9]+)*-(?:slim(?:-[a-z0-9.]+)?|bookworm|alpine[0-9.]*)$",
    re.IGNORECASE,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _normalize_pkg_name(raw: str) -> str:
    """Normalize a PEP 508 requirement line to its canonical lowercase package name."""
    name = re.split(r"[<>=!~;\[\s@]", raw, maxsplit=1)[0].strip()
    return re.sub(r"[-_.]+", "-", name).lower()


def _parse_requirements_file(path: Path, *, _seen: set[Path] | None = None) -> tuple[list[str], list[str]]:
    """Return ``(package_names, index_urls)`` from a requirements file, following ``-r`` includes."""
    seen = _seen if _seen is not None else set()
    resolved = path.resolve()
    if resolved in seen or not resolved.is_file():
        return [], []
    seen.add(resolved)

    packages: list[str] = []
    index_urls: list[str] = []

    for raw_line in resolved.read_text(encoding="utf-8").splitlines():
        line = raw_line.split("#", 1)[0].strip()
        if not line:
            continue
        if line.startswith(("-r ", "--requirement ")):
            rel = line.split(None, 1)[1].strip()
            sub_pkgs, sub_urls = _parse_requirements_file(resolved.parent / rel, _seen=seen)
            packages.extend(sub_pkgs)
            index_urls.extend(sub_urls)
            continue
        if line.startswith(("--extra-index-url", "--index-url", "-i ")):
            parts = line.split(None, 1)
            if len(parts) == 2:
                index_urls.append(parts[1].strip())
            continue
        if line.startswith("-"):
            continue
        pkg = _normalize_pkg_name(line)
        if pkg:
            packages.append(pkg)

    return packages, index_urls


def _find_cuda_only_packages(packages: list[str]) -> list[str]:
    return [
        pkg
        for pkg in packages
        if any(pattern.search(pkg) for pattern in CUDA_ONLY_PACKAGE_PATTERNS)
    ]


def _find_unconditional_torch_cuda_refs(source: str, filename: str = "<string>") -> list[str]:
    """Parse ``source`` via AST and report unconditional import-time ``torch.cuda`` references.

    Walks module-level statements (excluding function/class definitions) so lazy
    references inside functions are ignored while import-time CUDA dependencies
    are flagged.
    """
    tree = ast.parse(source, filename=filename)
    findings: list[str] = []
    torch_aliases: set[str] = {"torch"}

    def _visit_expr(node: ast.AST) -> None:
        if isinstance(node, ast.Attribute) and node.attr == "cuda":
            if isinstance(node.value, ast.Name) and node.value.id in torch_aliases:
                findings.append(f"line {node.lineno}: {node.value.id}.cuda")
        for child in ast.iter_child_nodes(node):
            if not isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
                _visit_expr(child)

    def _visit_stmts(stmts: list[ast.stmt]) -> None:
        for stmt in stmts:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            if isinstance(stmt, ast.Import):
                for alias in stmt.names:
                    if alias.name == "torch":
                        torch_aliases.add(alias.asname or "torch")
                    elif alias.name == "torch.cuda" or alias.name.startswith("torch.cuda."):
                        findings.append(f"line {stmt.lineno}: import {alias.name}")
            elif isinstance(stmt, ast.ImportFrom):
                mod = stmt.module or ""
                if mod == "torch.cuda" or mod.startswith("torch.cuda."):
                    findings.append(f"line {stmt.lineno}: from {mod} import ...")
                elif mod == "torch" and any(a.name == "cuda" for a in stmt.names):
                    findings.append(f"line {stmt.lineno}: from torch import cuda")
            else:
                _visit_expr(stmt)
                for attr in ("body", "orelse", "finalbody"):
                    sub = getattr(stmt, attr, None)
                    if isinstance(sub, list):
                        _visit_stmts(sub)
                if isinstance(stmt, ast.Try):
                    for handler in stmt.handlers:
                        _visit_stmts(handler.body)

    _visit_stmts(tree.body)
    return findings


def _collect_top_level_imports(tree: ast.Module) -> set[str]:
    """Return top-level module names imported anywhere in an AST."""
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name.split(".", 1)[0])
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            imported.add(node.module.split(".", 1)[0])
    return imported


def _find_hardcoded_developer_paths(data: Any, prefix: str = "$") -> list[tuple[str, str]]:
    """Recursively locate string values containing hardcoded developer machine paths."""
    hits: list[tuple[str, str]] = []
    if isinstance(data, dict):
        for key, value in data.items():
            hits.extend(_find_hardcoded_developer_paths(value, f"{prefix}.{key}"))
    elif isinstance(data, list):
        for idx, item in enumerate(data):
            hits.extend(_find_hardcoded_developer_paths(item, f"{prefix}[{idx}]"))
    elif isinstance(data, str):
        if DEVELOPER_PATH_RE.search(data):
            hits.append((prefix, data))
    return hits


def _extract_dockerfile_base_images(dockerfile_text: str) -> list[str]:
    """Extract external base image references from ``FROM`` instructions."""
    stage_aliases: set[str] = set()
    external_images: list[str] = []

    for raw_line in dockerfile_text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if not re.match(r"^FROM\s+", line, re.IGNORECASE):
            continue
        tokens = line.split()[1:]
        while tokens and tokens[0].startswith("--"):
            tokens.pop(0)
        if not tokens:
            continue
        image = tokens[0]
        if len(tokens) >= 3 and tokens[1].upper() == "AS":
            stage_aliases.add(tokens[2].lower())
        if image.lower() not in stage_aliases:
            external_images.append(image)

    return external_images


def _is_lightweight_python_image(image: str) -> bool:
    if CUDA_BASE_IMAGE_RE.search(image):
        return False
    return bool(LIGHTWEIGHT_PYTHON_IMAGE_RE.match(image))


# ---------------------------------------------------------------------------
# 1. CPU-first requirements hygiene
# ---------------------------------------------------------------------------


def test_requirements_cpu_excludes_cuda_only_packages():
    req_cpu = REPO_ROOT / "requirements-cpu.txt"
    if not req_cpu.exists():
        pytest.skip("requirements-cpu.txt not present")

    packages, index_urls = _parse_requirements_file(req_cpu)
    assert packages, "requirements-cpu.txt should declare at least one dependency"

    cuda_pkgs = _find_cuda_only_packages(packages)
    assert not cuda_pkgs, f"CUDA-only packages found in requirements-cpu.txt: {cuda_pkgs}"

    cuda_indices = [url for url in index_urls if CUDA_WHEEL_INDEX_RE.search(url)]
    assert not cuda_indices, f"CUDA wheel index found in requirements-cpu.txt: {cuda_indices}"


@pytest.mark.parametrize(
    "bad_pkg",
    [
        "nvidia-cuda-runtime-cu12",
        "nvidia-cuda-nvrtc-cu12",
        "cupy-cuda12x",
        "tensorrt",
        "tensorrt-cu12",
    ],
)
def test_cuda_only_package_detector_catches_gpu_packages(bad_pkg: str):
    assert _find_cuda_only_packages([_normalize_pkg_name(f"{bad_pkg}>=1.0")]) == [bad_pkg]


# ---------------------------------------------------------------------------
# 2. Core stdlib-only module AST checks
# ---------------------------------------------------------------------------


def test_core_stdlib_modules_have_no_import_time_torch_cuda():
    existing = [REPO_ROOT / rel for rel in CORE_STDLIB_MODULES if (REPO_ROOT / rel).is_file()]
    if not existing:
        pytest.skip("No target core/ stdlib modules present")

    allowed_stdlib = set(sys.stdlib_module_names) | set(sys.builtin_module_names) | {"core"}

    for module_path in existing:
        source = module_path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(module_path))

        cuda_refs = _find_unconditional_torch_cuda_refs(source, filename=str(module_path))
        assert not cuda_refs, f"{module_path.name} references torch.cuda at import time: {cuda_refs}"

        imported = _collect_top_level_imports(tree)
        non_stdlib = sorted(imported - allowed_stdlib)
        assert not non_stdlib, f"{module_path.name} imports non-stdlib modules: {non_stdlib}"


@pytest.mark.parametrize(
    "snippet",
    [
        "import torch.cuda\n",
        "from torch import cuda\n",
        "from torch.cuda import is_available\n",
        "import torch\nHAS_GPU = torch.cuda.is_available()\n",
        "import torch as th\nDEVICE = 'cuda' if th.cuda.is_available() else 'cpu'\n",
    ],
)
def test_ast_checker_flags_unconditional_torch_cuda(snippet: str):
    assert _find_unconditional_torch_cuda_refs(snippet)


def test_ast_checker_allows_lazy_torch_cuda_inside_function():
    snippet = "def detect_device():\n    import torch\n    return 'cuda' if torch.cuda.is_available() else 'cpu'\n"
    assert _find_unconditional_torch_cuda_refs(snippet) == []


# ---------------------------------------------------------------------------
# 3. Configuration portability & edge hygiene
# ---------------------------------------------------------------------------


def test_system_config_parses_cleanly_and_has_no_developer_paths():
    config_path = REPO_ROOT / "config" / "system_config.json"
    assert config_path.is_file(), "config/system_config.json is missing"

    raw = config_path.read_text(encoding="utf-8")
    parsed = json.loads(raw)
    assert isinstance(parsed, dict), "config/system_config.json must decode to a JSON object"

    hits = _find_hardcoded_developer_paths(parsed)
    assert not hits, f"Hardcoded developer paths found in system_config.json: {hits}"

    models = parsed.get("models", {})
    device = str(models.get("device", "auto")).lower()
    assert not device.startswith("cuda"), f"models.device should not hardcode CUDA: {device!r}"
    assert models.get("allow_download") is False, "models.allow_download should default to false for edge deployments"


@pytest.mark.parametrize(
    "bad_path",
    [
        "/Users/alice/projects/smart-traffic/demo.mp4",
        r"C:\Users\bob\Videos\intersection.mp4",
        "C:/Users/bob/models/yolo11m.pt",
        "/home/devuser/data/traffic.db",
    ],
)
def test_developer_path_checker_flags_machine_specific_paths(bad_path: str):
    hits = _find_hardcoded_developer_paths({"camera_source": bad_path})
    assert hits == [("$.camera_source", bad_path)]


# ---------------------------------------------------------------------------
# 4. Dockerfile lightweight base image check
# ---------------------------------------------------------------------------


def test_dockerfile_uses_lightweight_python_base_image():
    dockerfile = REPO_ROOT / "Dockerfile"
    if not dockerfile.is_file():
        pytest.skip("Dockerfile not present")

    images = _extract_dockerfile_base_images(dockerfile.read_text(encoding="utf-8"))
    assert images, "Dockerfile must declare at least one FROM base image"

    for image in images:
        assert not CUDA_BASE_IMAGE_RE.search(image), f"Dockerfile should not use a CUDA base image: {image}"
        assert _is_lightweight_python_image(image), (
            f"Dockerfile base image should be a slim/bookworm/alpine Python image, got: {image}"
        )


@pytest.mark.parametrize(
    ("dockerfile_snippet", "expected_valid"),
    [
        ("FROM python:3.12-slim\n", True),
        ("FROM --platform=linux/arm64 python:3.11-bookworm AS builder\n", True),
        ("FROM python:3.12-alpine3.20\n", True),
        ("FROM nvidia/cuda:12.4.1-runtime-ubuntu22.04\n", False),
        ("FROM pytorch/pytorch:2.4.0-cuda12.1-cudnn9-runtime\n", False),
    ],
)
def test_dockerfile_base_image_validator(dockerfile_snippet: str, expected_valid: bool):
    images = _extract_dockerfile_base_images(dockerfile_snippet)
    assert len(images) == 1
    assert _is_lightweight_python_image(images[0]) is expected_valid
