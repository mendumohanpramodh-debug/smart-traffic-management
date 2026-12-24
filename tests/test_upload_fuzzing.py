"""Deterministic upload validation & filename/magic-byte security fuzzing suite.

Pure standard library + ``pytest`` only: zero ``cv2``, ``PyYAML``, ``Flask``,
``werkzeug``, or YOLO weight dependencies.

Covers:
1. Inspection of existing upload validation constants and configuration in
   ``core/config.py`` and ``dashboard/app.py`` (plus ``core/upload_validator.py``
   if present on ``main``), parsed via AST where runtime dependencies such as
   Flask/OpenCV would otherwise be required.
2. Pure-Python upload security contract tests:
   - Safe filename sanitization and strict directory containment (including
     symlink escape prevention).
   - Path traversal rejection (``../``, ``..\\``, null bytes ``\\x00``,
     absolute POSIX paths ``/etc/passwd``, Windows drive/UNC paths ``C:\\...``,
     control characters, RTL-override spoofing, overlong names, Windows device
     names).
   - Double-extension attacks (``video.mp4.exe``, ``shell.php.mp4``, etc.) vs
     benign multi-dot video filenames.
   - Empty (0-byte), truncated, and oversized payload rejection.
   - Video container magic-byte sniffing (MP4/MOV ``ftyp``, AVI ``RIFF....AVI ``,
     MKV/WebM ``\\x1a\\x45\\xdf\\xa3``) vs disguised executables/scripts/archives
     (ELF ``\\x7fELF``, PE ``MZ``, HTML ``<!DOCTYPE html>``, ZIP ``PK\\x03\\x04``,
     PDF, shebang scripts, images, non-AVI RIFF containers, extension mismatches).
3. Deterministic seeded fuzzing (``random.Random``) over filenames and binary
   payloads executed in ``tmp_path``.
"""

from __future__ import annotations

import ast
import importlib
import json
import os
import random
import re
import struct
import sys
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core import config as core_config  # noqa: E402

# ---------------------------------------------------------------------------
# AST inspection helpers (zero Flask / OpenCV imports required)
# ---------------------------------------------------------------------------

APP_PY_PATH = PROJECT_ROOT / "dashboard" / "app.py"
UPLOAD_VALIDATOR_PATH = PROJECT_ROOT / "core" / "upload_validator.py"


def _parse_app_ast() -> ast.Module:
    return ast.parse(APP_PY_PATH.read_text(encoding="utf-8"), filename=str(APP_PY_PATH))


def _extract_allowed_video_from_app() -> set[str]:
    tree = _parse_app_ast()
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == "ALLOWED_VIDEO":
                    value = ast.literal_eval(node.value)
                    assert isinstance(value, (set, frozenset, list, tuple))
                    return {str(ext).lower() for ext in value}
    raise AssertionError("ALLOWED_VIDEO constant not found in dashboard/app.py")


def _app_function_names(tree: ast.Module) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            names.add(node.name)
    return names


# ---------------------------------------------------------------------------
# Pure-Python upload security contract (reference implementation under test)
# ---------------------------------------------------------------------------

EXPECTED_ALLOWED_VIDEO: frozenset[str] = frozenset({".mp4", ".avi", ".mov", ".mkv", ".webm"})

DANGEROUS_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".exe",
        ".dll",
        ".bat",
        ".cmd",
        ".com",
        ".msi",
        ".scr",
        ".pif",
        ".vbs",
        ".vbe",
        ".js",
        ".jse",
        ".mjs",
        ".cjs",
        ".wsf",
        ".ps1",
        ".sh",
        ".bash",
        ".zsh",
        ".ksh",
        ".csh",
        ".py",
        ".pyc",
        ".pyo",
        ".rb",
        ".pl",
        ".php",
        ".phtml",
        ".phar",
        ".asp",
        ".aspx",
        ".jsp",
        ".jspx",
        ".cgi",
        ".html",
        ".htm",
        ".xhtml",
        ".svg",
        ".xml",
        ".jar",
        ".war",
        ".zip",
        ".tar",
        ".gz",
        ".7z",
        ".rar",
        ".elf",
        ".so",
        ".dylib",
        ".bin",
        ".htaccess",
    }
)

WINDOWS_RESERVED_STEMS: frozenset[str] = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)

_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:")
_URL_ENCODED_TRAVERSAL_RE = re.compile(r"(?i)(%2e%2e|%2f|%5c|%00)")
_SAFE_CHAR_RE = re.compile(r"[^A-Za-z0-9._-]+")
_BIDI_CONTROL_CHARS = frozenset(
    "\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069"
)

MAX_FILENAME_BYTES = 255
MIN_VIDEO_HEADER_BYTES = 12


@dataclass(frozen=True)
class ValidationResult:
    ok: bool
    reason: str
    sanitized_name: str | None = None
    detected_container: str | None = None


def validate_upload_filename(
    raw_filename: str | None,
    *,
    allowed_extensions: Iterable[str] = EXPECTED_ALLOWED_VIDEO,
) -> ValidationResult:
    """Strictly validate an untrusted upload filename before sanitization/storage."""
    if not isinstance(raw_filename, str) or not raw_filename:
        return ValidationResult(False, "empty filename")

    if raw_filename != raw_filename.strip():
        return ValidationResult(False, "leading or trailing whitespace in filename")

    if "\x00" in raw_filename:
        return ValidationResult(False, "null byte in filename")

    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw_filename):
        return ValidationResult(False, "control character in filename")

    if any(ch in _BIDI_CONTROL_CHARS for ch in raw_filename):
        return ValidationResult(False, "bidirectional override character in filename")

    if _URL_ENCODED_TRAVERSAL_RE.search(raw_filename):
        return ValidationResult(False, "percent-encoded traversal or null byte in filename")

    if raw_filename.startswith("/") or raw_filename.startswith("\\"):
        return ValidationResult(False, "absolute or UNC path not allowed")

    if _WINDOWS_DRIVE_RE.match(raw_filename):
        return ValidationResult(False, "Windows drive path not allowed")

    if "/" in raw_filename or "\\" in raw_filename:
        return ValidationResult(False, "path separator not allowed in filename")

    if ".." in raw_filename or raw_filename in (".", ".."):
        return ValidationResult(False, "path traversal sequence in filename")

    if len(raw_filename.encode("utf-8")) > MAX_FILENAME_BYTES:
        return ValidationResult(False, "filename exceeds 255 bytes")

    if raw_filename.startswith("."):
        return ValidationResult(False, "hidden dotfile not allowed")

    parts = raw_filename.split(".")
    if len(parts) < 2 or not parts[0]:
        return ValidationResult(False, "missing filename stem or extension")

    allowed = {ext.lower() for ext in allowed_extensions}
    final_ext = f".{parts[-1].lower()}"
    if final_ext not in allowed:
        return ValidationResult(False, f"disallowed extension: {final_ext}")

    # Reject double-extension attacks such as shell.php.mp4 or payload.exe.avi.
    for middle in parts[1:-1]:
        candidate_ext = f".{middle.lower()}"
        if candidate_ext in DANGEROUS_EXTENSIONS:
            return ValidationResult(False, f"dangerous double extension: {candidate_ext}")

    if parts[0].upper() in WINDOWS_RESERVED_STEMS:
        return ValidationResult(False, f"reserved Windows device name: {parts[0]}")

    sanitized = sanitize_upload_filename(raw_filename)
    if not sanitized:
        return ValidationResult(False, "filename empty after sanitization")

    return ValidationResult(True, "ok", sanitized_name=sanitized)


def sanitize_upload_filename(raw_filename: str) -> str:
    """Produce a safe, flat ASCII filename without path separators or control chars."""
    normalized = unicodedata.normalize("NFKD", raw_filename)
    cleaned = normalized.replace("\x00", "")
    # Take only the final path component across both POSIX and Windows separators.
    cleaned = re.split(r"[/\\]+", cleaned)[-1]
    cleaned = "".join(
        ch
        for ch in cleaned
        if ord(ch) >= 0x20 and ord(ch) != 0x7F and ch not in _BIDI_CONTROL_CHARS
    )
    cleaned = cleaned.encode("ascii", "ignore").decode("ascii")
    cleaned = _SAFE_CHAR_RE.sub("_", cleaned)
    cleaned = re.sub(r"\.{2,}", ".", cleaned)
    cleaned = cleaned.strip("._-")
    if not cleaned or cleaned in (".", ".."):
        return ""
    stem = cleaned.split(".", 1)[0]
    if stem.upper() in WINDOWS_RESERVED_STEMS:
        cleaned = f"_{cleaned}"
    return cleaned[:MAX_FILENAME_BYTES]


def resolve_safe_upload_path(base_dir: Path, stored_name: str) -> Path:
    """Resolve ``stored_name`` inside ``base_dir`` and reject escapes or symlinks."""
    if not stored_name or "/" in stored_name or "\\" in stored_name or "\x00" in stored_name:
        raise ValueError("unsafe stored filename")
    base_resolved = base_dir.resolve()
    candidate = base_dir / stored_name
    if candidate.is_symlink():
        raise ValueError("symlink upload target rejected")
    resolved = candidate.resolve()
    if not resolved.is_relative_to(base_resolved) or resolved == base_resolved:
        raise ValueError("resolved path escapes upload directory")
    return resolved


def sniff_video_magic(header: bytes) -> str | None:
    """Identify supported video container formats strictly from leading magic bytes.

    Returns one of ``"mp4"``, ``"mov"``, ``"avi"``, ``"mkv"``, ``"webm"``, or
    ``None`` for unrecognised / disguised non-video payloads.
    """
    if len(header) < 4:
        return None

    # Explicitly reject known dangerous / non-video signatures first.
    if (
        header.startswith(b"\x7fELF")
        or header.startswith(b"MZ")
        or header.startswith(b"PK\x03\x04")
        or header.startswith(b"PK\x05\x06")
        or header.startswith(b"%PDF-")
        or header.startswith(b"#!")
        or header.startswith(b"\x89PNG\r\n\x1a\n")
        or header.startswith(b"\xff\xd8\xff")
        or header.startswith((b"GIF87a", b"GIF89a"))
    ):
        return None

    stripped = header.lstrip(b" \t\r\n")
    lower_prefix = stripped[:32].lower()
    if lower_prefix.startswith((b"<!doctype html", b"<html", b"<script", b"<?xml", b"<svg")):
        return None

    # EBML (Matroska / WebM): 0x1A 0x45 0xDF 0xA3
    if header[:4] == b"\x1a\x45\xdf\xa3":
        lower_hdr = header[:64].lower()
        if b"webm" in lower_hdr:
            return "webm"
        return "mkv"

    # AVI (RIFF container with 'AVI ' form type at bytes 8..12)
    if len(header) >= 12 and header[:4] == b"RIFF" and header[8:12] == b"AVI ":
        return "avi"

    # ISO Base Media File Format (MP4 / QuickTime MOV): [4-byte BE box size]['ftyp'][4-byte brand]
    if len(header) >= 12 and header[4:8] == b"ftyp":
        box_size = struct.unpack(">I", header[:4])[0]
        if box_size == 0 or box_size >= 12:
            major_brand = header[8:12]
            if major_brand == b"qt  ":
                return "mov"
            if major_brand in {
                b"isom",
                b"iso2",
                b"iso5",
                b"iso6",
                b"mp41",
                b"mp42",
                b"avc1",
                b"M4V ",
                b"M4A ",
                b"MSNV",
                b"dash",
                b"3gp4",
                b"3gp5",
                b"f4v ",
            }:
                return "mp4"

    return None


CONTAINER_COMPATIBLE_EXTENSIONS: dict[str, frozenset[str]] = {
    "mp4": frozenset({".mp4", ".mov"}),
    "mov": frozenset({".mov", ".mp4"}),
    "avi": frozenset({".avi"}),
    "mkv": frozenset({".mkv", ".webm"}),
    "webm": frozenset({".webm", ".mkv"}),
}


def validate_upload_file(
    raw_filename: str | None,
    file_path: Path,
    *,
    max_bytes: int,
    allowed_extensions: Iterable[str] = EXPECTED_ALLOWED_VIDEO,
) -> ValidationResult:
    """Run full filename, size, containment, and magic-byte validation on a staged file."""
    name_res = validate_upload_filename(raw_filename, allowed_extensions=allowed_extensions)
    if not name_res.ok:
        return name_res

    if not file_path.exists() or not file_path.is_file():
        return ValidationResult(False, "file does not exist")

    size = file_path.stat().st_size
    if size == 0:
        return ValidationResult(False, "empty 0-byte file")
    if size < MIN_VIDEO_HEADER_BYTES:
        return ValidationResult(False, "file too small to contain valid video header")
    if max_bytes > 0 and size > max_bytes:
        return ValidationResult(False, f"file exceeds maximum size ({max_bytes} bytes)")

    with file_path.open("rb") as fh:
        header = fh.read(64)

    container = sniff_video_magic(header)
    if container is None:
        return ValidationResult(False, "unrecognised or disallowed file magic bytes")

    ext = Path(name_res.sanitized_name or "").suffix.lower()
    if ext not in CONTAINER_COMPATIBLE_EXTENSIONS.get(container, frozenset()):
        return ValidationResult(
            False,
            f"container {container!r} does not match file extension {ext!r}",
        )

    return ValidationResult(
        True,
        "ok",
        sanitized_name=name_res.sanitized_name,
        detected_container=container,
    )


# ---------------------------------------------------------------------------
# Helpers to synthesize valid minimal container headers in tmp_path
# ---------------------------------------------------------------------------


def _mp4_bytes(brand: bytes = b"isom", pad_bytes: int = 32) -> bytes:
    header = struct.pack(">I", 24) + b"ftyp" + brand + struct.pack(">I", 512) + b"isomiso2"
    return header + (b"\x00" * pad_bytes)


def _mov_bytes(pad_bytes: int = 32) -> bytes:
    header = struct.pack(">I", 20) + b"ftyp" + b"qt  " + struct.pack(">I", 0) + b"qt  "
    return header + (b"\x00" * pad_bytes)


def _avi_bytes(pad_bytes: int = 32) -> bytes:
    payload = b"AVI " + (b"\x00" * pad_bytes)
    return b"RIFF" + struct.pack("<I", len(payload)) + payload


def _ebml_bytes(doctype: bytes = b"matroska", pad_bytes: int = 32) -> bytes:
    # EBML magic + minimal doctype tag payload
    return b"\x1a\x45\xdf\xa3\x9f\x42\x86\x81\x01\x42\x82" + bytes([len(doctype)]) + doctype + (b"\x00" * pad_bytes)


# ===========================================================================
# 1. Codebase inspection tests (core/config.py, dashboard/app.py, optional validator)
# ===========================================================================


class TestRepositoryUploadContracts:
    """Verify upload constants & guardrails defined in the repository."""

    def test_core_config_upload_defaults_are_bounded_and_positive(self) -> None:
        uploads = core_config.DEFAULTS["uploads"]
        assert uploads["dir"] == "uploads"
        assert uploads["output_dir"] == "output"
        assert uploads["max_mb"] > 0
        assert uploads["max_frames"] > 0
        assert uploads["max_duration_seconds"] > 0
        assert uploads["max_workers"] >= 1
        assert uploads["max_queue_size"] >= 1
        assert uploads["output_retention_hours"] > 0
        assert uploads["max_output_files"] > 0
        assert uploads["max_output_mb"] > 0

    def test_core_config_load_config_merges_upload_overrides_in_tmp_path(self, tmp_path: Path) -> None:
        cfg_file = tmp_path / "custom_config.json"
        cfg_file.write_text(
            json.dumps(
                {
                    "uploads": {
                        "dir": str(tmp_path / "up"),
                        "output_dir": str(tmp_path / "out"),
                        "max_mb": 25,
                        "max_frames": 120,
                    }
                }
            ),
            encoding="utf-8",
        )
        loaded = core_config.load_config(cfg_file)
        assert loaded["uploads"]["max_mb"] == 25
        assert loaded["uploads"]["max_frames"] == 120
        # Unspecified keys inherit safe defaults.
        assert loaded["uploads"]["max_queue_size"] == core_config.DEFAULTS["uploads"]["max_queue_size"]
        assert loaded["uploads"]["max_duration_seconds"] == core_config.DEFAULTS["uploads"]["max_duration_seconds"]

    def test_dashboard_app_allowed_video_extensions_via_ast(self) -> None:
        allowed = _extract_allowed_video_from_app()
        assert allowed == set(EXPECTED_ALLOWED_VIDEO)
        # Ensure no dangerous/executable extensions are ever present in ALLOWED_VIDEO.
        assert allowed.isdisjoint(DANGEROUS_EXTENSIONS)
        assert all(ext.startswith(".") and ext == ext.lower() for ext in allowed)

    def test_dashboard_app_defines_upload_security_guards_via_ast(self) -> None:
        tree = _parse_app_ast()
        source = APP_PY_PATH.read_text(encoding="utf-8")
        funcs = _app_function_names(tree)
        assert "_ext" in funcs
        assert "upload" in funcs
        assert "output_file" in funcs
        # Confirm upload route uses secure_filename, ALLOWED_VIDEO, MAX_CONTENT_LENGTH,
        # and output_file checks parent containment.
        assert "secure_filename" in source
        assert "ALLOWED_VIDEO" in source
        assert "MAX_CONTENT_LENGTH" in source
        assert "output_dir.resolve() not in target.parents" in source

    def test_optional_core_upload_validator_module_if_present(self) -> None:
        if UPLOAD_VALIDATOR_PATH.exists():
            mod = importlib.import_module("core.upload_validator")
            assert mod is not None
        else:
            # On current main, upload validation lives in dashboard/app.py + core/config.py.
            assert APP_PY_PATH.exists()
            assert (PROJECT_ROOT / "core" / "config.py").exists()


# ===========================================================================
# 2. Filename sanitization & path traversal rejection
# ===========================================================================


class TestFilenameSanitizationAndTraversal:
    @pytest.mark.parametrize(
        "filename",
        [
            "clip.mp4",
            "intersection_north_01.avi",
            "cam-south-2026.mkv",
            "feed_4k.webm",
            "capture.mov",
            "CAMERA.MP4",
            "camera.2026.01.north.mp4",
            "a1_b2-c3.mp4",
        ],
    )
    def test_valid_filenames_accepted(self, filename: str) -> None:
        allowed = _extract_allowed_video_from_app()
        res = validate_upload_filename(filename, allowed_extensions=allowed)
        assert res.ok, f"expected {filename!r} to be accepted, got {res.reason}"
        assert res.sanitized_name

    @pytest.mark.parametrize(
        "malicious_name",
        [
            "../secret.mp4",
            "../../etc/passwd",
            "../../../etc/shadow.mp4",
            "foo/../../bar.mp4",
            "..\\secret.mp4",
            "..\\..\\windows\\system32\\cmd.exe",
            "subdir\\clip.mp4",
            "subdir/clip.mp4",
            "/etc/passwd",
            "/etc/passwd.mp4",
            "/tmp/evil.mp4",
            "\\etc\\passwd.mp4",
            "\\\\server\\share\\clip.mp4",
            "C:\\Users\\admin\\video.mp4",
            "C:/Users/admin/video.mp4",
            "D:video.mp4",
            "video.mp4\x00.txt",
            "video\x00.mp4",
            "\x00",
            "video\n.mp4",
            "video\r\n.mp4",
            "clip\x7f.mp4",
            "clip\u202e4pm.exe",
            "clip\u202eexe.mp4",
            "..%2f..%2fetc%2fpasswd.mp4",
            "video%00.mp4",
            ".hidden.mp4",
            ".",
            "..",
            "...",
            "",
            "   ",
            " clip.mp4",
            "clip.mp4 ",
            "CON.mp4",
            "NUL.avi",
            "COM1.mkv",
            "LPT9.webm",
            ("a" * 252) + ".mp4",  # 256 bytes > 255
        ],
    )
    def test_path_traversal_and_malformed_filenames_rejected(self, malicious_name: str) -> None:
        allowed = _extract_allowed_video_from_app()
        res = validate_upload_filename(malicious_name, allowed_extensions=allowed)
        assert not res.ok, f"expected {malicious_name!r} to be rejected"

    def test_sanitize_strips_traversal_and_keeps_path_inside_uploads_dir(self, tmp_path: Path) -> None:
        uploads_dir = tmp_path / "uploads"
        uploads_dir.mkdir()

        raw_inputs = [
            "../../etc/passwd",
            "..\\..\\Windows\\System32\\evil.mp4",
            "/abs/path/to/clip.mp4",
            "C:\\fakepath\\dashcam 01.mp4",
            "video\x00name.mp4",
            "clip\u202e4pm.mp4",
        ]
        for raw in raw_inputs:
            safe = sanitize_upload_filename(raw)
            assert "/" not in safe and "\\" not in safe and "\x00" not in safe
            assert ".." not in safe
            if safe:
                resolved = resolve_safe_upload_path(uploads_dir, safe)
                assert resolved.is_relative_to(uploads_dir.resolve())

    def test_symlink_escape_inside_uploads_dir_is_rejected(self, tmp_path: Path) -> None:
        uploads_dir = tmp_path / "uploads"
        uploads_dir.mkdir()
        outside_file = tmp_path / "secret.txt"
        outside_file.write_text("top-secret", encoding="utf-8")

        link_path = uploads_dir / "escape.mp4"
        try:
            os.symlink(outside_file, link_path)
        except (OSError, NotImplementedError):
            pytest.skip("symlinks not permitted in this environment")

        with pytest.raises(ValueError, match="symlink"):
            resolve_safe_upload_path(uploads_dir, "escape.mp4")

    def test_resolve_safe_upload_path_rejects_escape_components(self, tmp_path: Path) -> None:
        uploads_dir = tmp_path / "uploads"
        uploads_dir.mkdir()
        for bad in ("../outside.mp4", "a/b.mp4", "a\\b.mp4", "bad\x00.mp4", "", "."):
            with pytest.raises(ValueError):
                resolve_safe_upload_path(uploads_dir, bad)


# ===========================================================================
# 3. Double-extension attacks
# ===========================================================================


class TestDoubleExtensionAttacks:
    @pytest.mark.parametrize(
        "attack_name",
        [
            "video.mp4.exe",
            "video.mp4.sh",
            "video.mp4.bat",
            "video.mp4.py",
            "video.mp4.php",
            "video.mp4.html",
            "video.mp4.js",
            "video.avi.dll",
            "video.mkv.zip",
            "VIDEO.MP4.EXE",
            "shell.php.mp4",
            "shell.PHP.mp4",
            "payload.exe.mp4",
            "exploit.jsp.avi",
            "script.sh.mkv",
            "macro.bat.webm",
            "xss.html.mov",
            "xss.svg.mp4",
            "dropper.dll.mp4",
            "archive.zip.mp4",
            "backdoor.phtml.mp4",
            "nested.a.php.b.mp4",
        ],
    )
    def test_double_extension_attacks_rejected(self, attack_name: str) -> None:
        allowed = _extract_allowed_video_from_app()
        res = validate_upload_filename(attack_name, allowed_extensions=allowed)
        assert not res.ok, f"double-extension attack {attack_name!r} should be rejected"


# ===========================================================================
# 4. Payload size limits (empty 0-byte, truncated, oversized)
# ===========================================================================


class TestPayloadSizeLimits:
    def test_empty_zero_byte_file_rejected(self, tmp_path: Path) -> None:
        empty = tmp_path / "empty.mp4"
        empty.write_bytes(b"")
        res = validate_upload_file("empty.mp4", empty, max_bytes=1024 * 1024)
        assert not res.ok
        assert "empty" in res.reason

    @pytest.mark.parametrize("length", [1, 4, 8, 11])
    def test_truncated_header_file_rejected(self, tmp_path: Path, length: int) -> None:
        short = tmp_path / f"short_{length}.mp4"
        short.write_bytes(b"\x00" * length)
        res = validate_upload_file(short.name, short, max_bytes=1024 * 1024)
        assert not res.ok
        assert "too small" in res.reason

    def test_exact_size_boundary_allowed_and_plus_one_rejected(self, tmp_path: Path) -> None:
        max_bytes = 512
        base_header = _mp4_bytes(pad_bytes=0)

        exact = tmp_path / "exact.mp4"
        exact.write_bytes(base_header + b"\x00" * (max_bytes - len(base_header)))
        assert exact.stat().st_size == max_bytes
        res_ok = validate_upload_file("exact.mp4", exact, max_bytes=max_bytes)
        assert res_ok.ok, res_ok.reason
        assert res_ok.detected_container == "mp4"

        oversized = tmp_path / "oversized.mp4"
        oversized.write_bytes(base_header + b"\x00" * (max_bytes - len(base_header) + 1))
        assert oversized.stat().st_size == max_bytes + 1
        res_bad = validate_upload_file("oversized.mp4", oversized, max_bytes=max_bytes)
        assert not res_bad.ok
        assert "exceeds maximum size" in res_bad.reason

    def test_configured_max_mb_limit_matches_expected_byte_cap(self) -> None:
        max_mb = int(core_config.DEFAULTS["uploads"]["max_mb"])
        max_bytes = max_mb * 1024 * 1024
        assert max_bytes == 200 * 1024 * 1024
        assert max_bytes > 0


# ===========================================================================
# 5. Video container magic-byte verification vs disguised payloads
# ===========================================================================


class TestMagicByteVerification:
    @pytest.mark.parametrize(
        ("filename", "payload", "expected_container"),
        [
            ("clip_isom.mp4", _mp4_bytes(b"isom"), "mp4"),
            ("clip_mp42.mp4", _mp4_bytes(b"mp42"), "mp4"),
            ("clip_avc1.mp4", _mp4_bytes(b"avc1"), "mp4"),
            ("clip_qt.mov", _mov_bytes(), "mov"),
            ("clip.avi", _avi_bytes(), "avi"),
            ("clip.mkv", _ebml_bytes(b"matroska"), "mkv"),
            ("clip.webm", _ebml_bytes(b"webm"), "webm"),
        ],
    )
    def test_valid_video_containers_accepted(
        self,
        tmp_path: Path,
        filename: str,
        payload: bytes,
        expected_container: str,
    ) -> None:
        p = tmp_path / filename
        p.write_bytes(payload)
        res = validate_upload_file(filename, p, max_bytes=1024 * 1024)
        assert res.ok, f"{filename} failed: {res.reason}"
        assert res.detected_container == expected_container

    @pytest.mark.parametrize(
        ("label", "payload"),
        [
            ("elf_binary", b"\x7fELF\x02\x01\x01\x00" + b"\x00" * 40),
            ("pe_executable", b"MZ\x90\x00\x03\x00\x00\x00\x04\x00\x00\x00" + b"\x00" * 32),
            ("html_doctype", b"<!DOCTYPE html><html><body><script>alert(1)</script></body></html>"),
            ("html_whitespace_prefix", b"   \n\t<!doctype html><html></html>"),
            ("html_script_tag", b"<script>fetch('/api/audit')</script>"),
            ("zip_archive", b"PK\x03\x04\x14\x00\x00\x00\x08\x00" + b"\x00" * 32),
            ("pdf_document", b"%PDF-1.7\n%Fake PDF payload for fuzzing\n"),
            ("shell_script", b"#!/bin/sh\nrm -rf /tmp/nonexistent\n"),
            ("python_script", b"#!/usr/bin/env python3\nprint('pwn')\n"),
            ("xml_svg", b"<?xml version='1.0'?><svg xmlns='http://www.w3.org/2000/svg'/>"),
            ("png_image", b"\x89PNG\r\n\x1a\n" + b"\x00" * 32),
            ("jpeg_image", b"\xff\xd8\xff\xe0\x00\x10JFIF" + b"\x00" * 32),
            ("gif_image", b"GIF89a" + b"\x00" * 32),
            ("riff_wav_not_avi", b"RIFF\x24\x00\x00\x00WAVEfmt " + b"\x00" * 32),
            ("riff_webp_not_avi", b"RIFF\x24\x00\x00\x00WEBPVP8 " + b"\x00" * 32),
            ("plain_text", b"This is plain text pretending to be an MP4 video file."),
            ("zero_filled", b"\x00" * 64),
        ],
    )
    @pytest.mark.parametrize("ext", [".mp4", ".avi", ".mov", ".mkv", ".webm"])
    def test_disguised_non_video_payloads_rejected(
        self,
        tmp_path: Path,
        label: str,
        payload: bytes,
        ext: str,
    ) -> None:
        filename = f"{label}{ext}"
        p = tmp_path / filename
        p.write_bytes(payload)
        res = validate_upload_file(filename, p, max_bytes=1024 * 1024)
        assert not res.ok, f"disguised {label} as {ext} should be rejected"
        assert res.detected_container is None

    @pytest.mark.parametrize(
        ("filename", "payload"),
        [
            ("wrong_ext.avi", _mp4_bytes(b"isom")),
            ("wrong_ext.mkv", _avi_bytes()),
            ("wrong_ext.mp4", _avi_bytes()),
            ("wrong_ext.mp4", _ebml_bytes(b"matroska")),
            ("wrong_ext.avi", _ebml_bytes(b"webm")),
        ],
    )
    def test_container_extension_mismatch_rejected(
        self,
        tmp_path: Path,
        filename: str,
        payload: bytes,
    ) -> None:
        p = tmp_path / filename
        p.write_bytes(payload)
        res = validate_upload_file(filename, p, max_bytes=1024 * 1024)
        assert not res.ok
        assert "does not match" in res.reason


# ===========================================================================
# 6. Deterministic seeded fuzzing in tmp_path
# ===========================================================================


class TestDeterministicSeededFuzzing:
    def test_seeded_filename_fuzzer_never_crashes_or_escapes_uploads_dir(self, tmp_path: Path) -> None:
        rng = random.Random(20260419)
        uploads_dir = tmp_path / "uploads"
        uploads_dir.mkdir()
        allowed = _extract_allowed_video_from_app()

        fragments = [
            "../",
            "..\\",
            "/",
            "\\",
            "\x00",
            "\r\n",
            "\u202e",
            "%2e%2e%2f",
            "C:\\",
            "\\\\host\\share\\",
            "video",
            "clip",
            "shell",
            ".php",
            ".exe",
            ".sh",
            ".html",
            ".mp4",
            ".avi",
            ".mkv",
            ".webm",
            ".mov",
            ".",
            "..",
            "CON",
            " ",
            "cam_01",
        ]

        accepted_count = 0
        rejected_count = 0
        for _ in range(250):
            k = rng.randint(1, 5)
            candidate = "".join(rng.choices(fragments, k=k))
            res = validate_upload_filename(candidate, allowed_extensions=allowed)
            assert isinstance(res, ValidationResult)
            if res.ok:
                accepted_count += 1
                assert res.sanitized_name
                resolved = resolve_safe_upload_path(uploads_dir, res.sanitized_name)
                assert resolved.is_relative_to(uploads_dir.resolve())
                assert Path(res.sanitized_name).suffix.lower() in allowed
            else:
                rejected_count += 1
                assert res.reason

        # Adversarial fragment grammar must reject the vast majority of generated inputs.
        assert rejected_count > accepted_count
        assert rejected_count >= 200

    def test_seeded_binary_payload_fuzzer_rejects_random_bytes_in_tmp_path(self, tmp_path: Path) -> None:
        rng = random.Random(133742)
        extensions = sorted(_extract_allowed_video_from_app())
        max_bytes = 256

        for idx in range(200):
            length = rng.randint(0, 320)
            data = bytes(rng.getrandbits(8) for _ in range(length))
            # Avoid the negligible chance of random bytes starting with a valid header.
            if sniff_video_magic(data[:64]) is not None:
                data = b"NOISE" + data
            ext = extensions[idx % len(extensions)]
            fname = f"fuzz_{idx:03d}{ext}"
            fpath = tmp_path / fname
            fpath.write_bytes(data)

            res = validate_upload_file(fname, fpath, max_bytes=max_bytes)
            assert not res.ok, f"random fuzz payload {idx} unexpectedly accepted: {res}"
            assert res.reason

    def test_seeded_valid_video_payload_fuzzer_accepts_bounded_containers(self, tmp_path: Path) -> None:
        rng = random.Random(987654)
        max_bytes = 2048
        generators = [
            (".mp4", lambda pad: _mp4_bytes(b"isom", pad_bytes=pad)),
            (".mov", lambda pad: _mov_bytes(pad_bytes=pad)),
            (".avi", lambda pad: _avi_bytes(pad_bytes=pad)),
            (".mkv", lambda pad: _ebml_bytes(b"matroska", pad_bytes=pad)),
            (".webm", lambda pad: _ebml_bytes(b"webm", pad_bytes=pad)),
        ]

        for idx in range(50):
            ext, make_bytes = generators[idx % len(generators)]
            pad = rng.randint(16, 512)
            payload = make_bytes(pad)
            fname = f"valid_clip_{idx:02d}{ext}"
            fpath = tmp_path / fname
            fpath.write_bytes(payload)

            res = validate_upload_file(fname, fpath, max_bytes=max_bytes)
            assert res.ok, f"valid container {fname} failed: {res.reason}"
            assert res.detected_container is not None
