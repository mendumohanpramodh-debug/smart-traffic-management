"""OWASP Top 10 static & code-hygiene security contract matrix.

Pure stdlib + pytest (zero cv2, PyYAML, or YOLO weights).
Scans production and script modules across ``core/``, ``signal_control/``,
``detection/``, ``dashboard/``, and ``scripts/`` for static security
invariants, and verifies each detector with synthetic ``tmp_path`` fixtures.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path
from typing import Iterable

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
PRODUCTION_DIRS = ("core", "signal_control", "detection", "dashboard")
ALL_SCANNED_DIRS = ("core", "signal_control", "detection", "dashboard", "scripts")
TEMPLATES_DIR = REPO_ROOT / "dashboard" / "templates"

_SUBPROCESS_CALLS = frozenset(
    {"run", "Popen", "call", "check_call", "check_output", "getoutput", "getstatusoutput"}
)
_WEAK_HASH_ALGOS = frozenset({"md5", "sha1"})
_SAFE_YAML_LOADERS = frozenset({"SafeLoader", "CSafeLoader"})

_PRIVATE_KEY_RE = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")
_EXTERNAL_CDN_RE = re.compile(
    r"https?://(?:cdn\.|unpkg\.com|cdnjs\.)",
    re.IGNORECASE,
)
_INLINE_HANDLER_RE = re.compile(
    r"\bon(?:click|error|load|mouseover|mouseout|focus|blur|submit|change|input|keydown|keyup)\s*=",
    re.IGNORECASE,
)
_JINJA_SAFE_FILTER_RE = re.compile(r"\|\s*safe\b")

_SALTED_HASH_MARKERS = ("pbkdf2", "scrypt", "generate_password_hash")
_CONSTANT_TIME_MARKERS = ("hmac.compare_digest", "compare_digest", "check_password_hash")


def _iter_python_files(root: Path, subdirs: Iterable[str]) -> list[Path]:
    files: list[Path] = []
    for subdir in subdirs:
        base = root / subdir
        if not base.exists():
            continue
        for path in sorted(base.rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            files.append(path)
    return files


def _iter_repo_text_files(root: Path, subdirs: Iterable[str]) -> list[Path]:
    text_suffixes = {
        ".py",
        ".html",
        ".htm",
        ".js",
        ".css",
        ".yml",
        ".yaml",
        ".json",
        ".toml",
        ".ini",
        ".cfg",
        ".txt",
        ".md",
        ".sh",
        ".ps1",
        ".bat",
        ".env",
        ".pem",
        ".key",
    }
    files: list[Path] = []
    for subdir in subdirs:
        base = root / subdir
        if not base.exists():
            continue
        for path in sorted(base.rglob("*")):
            if not path.is_file() or "__pycache__" in path.parts:
                continue
            if path.suffix.lower() in text_suffixes or path.name.startswith(".env"):
                files.append(path)
    for top_name in ("main.py", "wsgi.py"):
        candidate = root / top_name
        if candidate.is_file():
            files.append(candidate)
    return files


def _collect_import_aliases(tree: ast.AST) -> tuple[dict[str, str], dict[str, str]]:
    """Return ``(module_aliases, symbol_aliases)`` from import statements."""
    module_aliases: dict[str, str] = {}
    symbol_aliases: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                local = alias.asname or alias.name
                module_aliases[local] = alias.name
        elif isinstance(node, ast.ImportFrom) and node.module:
            for alias in node.names:
                local = alias.asname or alias.name
                symbol_aliases[local] = f"{node.module}.{alias.name}"
    return module_aliases, symbol_aliases


def _resolve_call_name(
    func: ast.expr,
    module_aliases: dict[str, str],
    symbol_aliases: dict[str, str],
) -> str | None:
    if isinstance(func, ast.Name):
        return symbol_aliases.get(func.id, func.id)
    if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
        mod = module_aliases.get(func.value.id, func.value.id)
        return f"{mod}.{func.attr}"
    return None


def _is_true_constant(node: ast.expr) -> bool:
    return isinstance(node, ast.Constant) and node.value is True


def _is_safe_yaml_loader(node: ast.expr) -> bool:
    if isinstance(node, ast.Name):
        return node.id in _SAFE_YAML_LOADERS
    if isinstance(node, ast.Attribute):
        return node.attr in _SAFE_YAML_LOADERS
    return False


# ---------------------------------------------------------------------------
# A01: Broken Access Control / Command Execution
# ---------------------------------------------------------------------------


def find_shell_exec_violations(files: Iterable[Path]) -> list[str]:
    """Detect ``os.system(...)`` and ``subprocess.*(..., shell=True)`` calls."""
    violations: list[str] = []
    for path in files:
        source = path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(path))
        mod_aliases, sym_aliases = _collect_import_aliases(tree)

        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            target = _resolve_call_name(node.func, mod_aliases, sym_aliases)
            if target == "os.system":
                violations.append(f"{path}:{node.lineno}: forbidden os.system() call")
            elif target and target.startswith("subprocess."):
                fn_name = target.split(".", 1)[1]
                if fn_name in _SUBPROCESS_CALLS:
                    for kw in node.keywords:
                        if kw.arg == "shell" and _is_true_constant(kw.value):
                            violations.append(
                                f"{path}:{node.lineno}: forbidden {target}(..., shell=True)"
                            )
    return violations


# ---------------------------------------------------------------------------
# A02: Cryptographic Failures
# ---------------------------------------------------------------------------


def find_weak_hash_violations(files: Iterable[Path]) -> list[str]:
    """Detect ``hashlib.md5``, ``hashlib.sha1``, or ``hashlib.new('md5'|'sha1')``."""
    violations: list[str] = []
    for path in files:
        source = path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(path))
        mod_aliases, sym_aliases = _collect_import_aliases(tree)

        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            target = _resolve_call_name(node.func, mod_aliases, sym_aliases)
            if target in {"hashlib.md5", "hashlib.sha1"}:
                violations.append(f"{path}:{node.lineno}: insecure weak hash {target}()")
            elif target == "hashlib.new" and node.args:
                first_arg = node.args[0]
                if (
                    isinstance(first_arg, ast.Constant)
                    and isinstance(first_arg.value, str)
                    and first_arg.value.lower() in _WEAK_HASH_ALGOS
                ):
                    violations.append(
                        f"{path}:{node.lineno}: insecure weak hash hashlib.new({first_arg.value!r})"
                    )
    return violations


def find_private_key_violations(files: Iterable[Path]) -> list[str]:
    """Detect hardcoded PEM private keys (``-----BEGIN ... PRIVATE KEY-----``)."""
    violations: list[str] = []
    for path in files:
        text = path.read_text(encoding="utf-8", errors="ignore")
        for lineno, line in enumerate(text.splitlines(), start=1):
            if _PRIVATE_KEY_RE.search(line):
                violations.append(f"{path}:{lineno}: hardcoded private key material detected")
    return violations


# ---------------------------------------------------------------------------
# A03: Injection (SQLi / Code Execution)
# ---------------------------------------------------------------------------


def find_code_injection_violations(files: Iterable[Path]) -> list[str]:
    """Detect ``eval(``, ``exec(``, ``pickle.loads(``, and unsafe ``yaml.load(``."""
    violations: list[str] = []
    for path in files:
        source = path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(path))
        mod_aliases, sym_aliases = _collect_import_aliases(tree)

        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            target = _resolve_call_name(node.func, mod_aliases, sym_aliases)
            if target in {"eval", "exec", "builtins.eval", "builtins.exec"}:
                violations.append(f"{path}:{node.lineno}: forbidden dynamic execution {target}()")
            elif target == "pickle.loads":
                violations.append(f"{path}:{node.lineno}: forbidden unsafe deserialization pickle.loads()")
            elif target == "yaml.load":
                loader_kw = next((kw for kw in node.keywords if kw.arg == "Loader"), None)
                if loader_kw is None or not _is_safe_yaml_loader(loader_kw.value):
                    violations.append(
                        f"{path}:{node.lineno}: unsafe yaml.load() without SafeLoader"
                    )
    return violations


# ---------------------------------------------------------------------------
# A05: Security Misconfiguration / CSP
# ---------------------------------------------------------------------------


def find_template_csp_violations(template_files: Iterable[Path]) -> list[str]:
    """Detect external CDN URLs, inline event handlers, and ``|safe`` filters."""
    violations: list[str] = []
    for path in template_files:
        text = path.read_text(encoding="utf-8")
        for lineno, line in enumerate(text.splitlines(), start=1):
            if _EXTERNAL_CDN_RE.search(line):
                violations.append(f"{path}:{lineno}: external CDN URL not allowed under CSP")
            if _INLINE_HANDLER_RE.search(line):
                violations.append(f"{path}:{lineno}: inline JS event handler not allowed under CSP")
            if _JINJA_SAFE_FILTER_RE.search(line):
                violations.append(f"{path}:{lineno}: Jinja |safe filter risks XSS")
    return violations


# ---------------------------------------------------------------------------
# A07: Identification and Authentication Failures / Secrets
# ---------------------------------------------------------------------------


def find_auth_crypto_violations(auth_files: Iterable[Path]) -> list[str]:
    """Verify salted password hashing and constant-time comparison across auth files."""
    combined_text = "\n".join(path.read_text(encoding="utf-8") for path in auth_files)
    violations: list[str] = []

    if not any(marker in combined_text for marker in _SALTED_HASH_MARKERS):
        violations.append(
            "missing salted password hashing (expected pbkdf2, scrypt, or generate_password_hash)"
        )
    if not any(marker in combined_text for marker in _CONSTANT_TIME_MARKERS):
        violations.append(
            "missing constant-time secret comparison (expected hmac.compare_digest or check_password_hash)"
        )
    return violations


# ===========================================================================
# Repository Security Contract Tests (OWASP Top 10 Matrix)
# ===========================================================================


def test_a01_no_shell_execution_in_production_modules():
    """A01: Production modules must never invoke os.system or subprocess(..., shell=True)."""
    files = _iter_python_files(REPO_ROOT, PRODUCTION_DIRS)
    assert files, "expected production Python modules to scan"
    violations = find_shell_exec_violations(files)
    assert violations == [], "A01 shell execution violations:\n" + "\n".join(violations)


def test_a02_no_weak_hashes_in_scanned_modules():
    """A02: No insecure hashlib.md5 / hashlib.sha1 calls in scanned modules."""
    files = _iter_python_files(REPO_ROOT, ALL_SCANNED_DIRS)
    assert files, "expected Python modules to scan"
    violations = find_weak_hash_violations(files)
    assert violations == [], "A02 weak hash violations:\n" + "\n".join(violations)


def test_a02_no_hardcoded_private_keys_in_repo():
    """A02: No hardcoded PEM private key blocks in repository source/config files."""
    files = _iter_repo_text_files(REPO_ROOT, (*ALL_SCANNED_DIRS, "config"))
    assert files, "expected repository files to scan"
    violations = find_private_key_violations(files)
    assert violations == [], "A02 private key violations:\n" + "\n".join(violations)


def test_a03_no_code_injection_or_unsafe_deserialization():
    """A03: No eval/exec/pickle.loads/unsafe yaml.load in production modules."""
    files = _iter_python_files(REPO_ROOT, PRODUCTION_DIRS)
    assert files, "expected production Python modules to scan"
    violations = find_code_injection_violations(files)
    assert violations == [], "A03 code injection violations:\n" + "\n".join(violations)


def test_a05_dashboard_templates_enforce_csp_hygiene():
    """A05: HTML templates must have zero external CDNs, inline handlers, or |safe filters."""
    templates = sorted(TEMPLATES_DIR.rglob("*.html"))
    assert templates, f"expected HTML templates under {TEMPLATES_DIR}"
    violations = find_template_csp_violations(templates)
    assert violations == [], "A05 template CSP violations:\n" + "\n".join(violations)


def test_a07_auth_and_db_use_salted_hashing_and_constant_time_compare():
    """A07: core/db.py + core/security.py enforce salted password hashing & constant-time compare."""
    db_file = REPO_ROOT / "core" / "db.py"
    security_file = REPO_ROOT / "core" / "security.py"
    assert db_file.is_file(), "core/db.py must exist"
    assert security_file.is_file(), "core/security.py must exist"

    violations = find_auth_crypto_violations([db_file, security_file])
    assert violations == [], "A07 auth/crypto violations:\n" + "\n".join(violations)

    db_source = db_file.read_text(encoding="utf-8")
    assert "password_hash" in db_source, "core/db.py must store password_hash, not plaintext passwords"
    assert "secrets.token_urlsafe" in db_source, "core/db.py must generate CSPRNG session tokens"
    assert "hashlib.sha256" in db_source, "core/db.py must hash stored session identifiers"


# ===========================================================================
# Synthetic tmp_path Unit Tests for Each Detector
# ===========================================================================


def test_detector_a01_catches_shell_exec_and_allows_safe_subprocess(tmp_path: Path):
    bad = tmp_path / "bad_a01.py"
    bad.write_text(
        "import os\n"
        "import subprocess\n"
        "from subprocess import Popen\n"
        "os.system('ls')\n"
        "subprocess.run('ls -la', shell=True)\n"
        "Popen('id', shell=True)\n",
        encoding="utf-8",
    )
    good = tmp_path / "good_a01.py"
    good.write_text(
        "import subprocess\n"
        "subprocess.run(['ls', '-la'], shell=False, check=True)\n"
        "subprocess.check_output(['echo', 'ok'])\n",
        encoding="utf-8",
    )

    bad_hits = find_shell_exec_violations([bad])
    assert len(bad_hits) == 3
    assert any("os.system" in h for h in bad_hits)
    assert any("subprocess.run" in h for h in bad_hits)
    assert any("subprocess.Popen" in h for h in bad_hits)
    assert find_shell_exec_violations([good]) == []


def test_detector_a02_catches_weak_hashes_and_allows_sha256(tmp_path: Path):
    bad = tmp_path / "bad_a02_hash.py"
    bad.write_text(
        "import hashlib\n"
        "from hashlib import sha1\n"
        "a = hashlib.md5(b'pw').hexdigest()\n"
        "b = sha1(b'pw').hexdigest()\n"
        "c = hashlib.new('md5', b'pw').hexdigest()\n",
        encoding="utf-8",
    )
    good = tmp_path / "good_a02_hash.py"
    good.write_text(
        "import hashlib\n"
        "digest = hashlib.sha256(b'token').hexdigest()\n"
        "kdf = hashlib.pbkdf2_hmac('sha256', b'pw', b'salt', 600_000)\n",
        encoding="utf-8",
    )

    bad_hits = find_weak_hash_violations([bad])
    assert len(bad_hits) == 3
    assert any("hashlib.md5" in h for h in bad_hits)
    assert any("hashlib.sha1" in h for h in bad_hits)
    assert any("hashlib.new" in h for h in bad_hits)
    assert find_weak_hash_violations([good]) == []


def test_detector_a02_catches_private_keys(tmp_path: Path):
    pem_header = "-----BEGIN " + "RSA PRIVATE KEY-----"
    bad = tmp_path / "leaked.pem"
    bad.write_text(f"{pem_header}\nMIIEpAIBAAKCAQEA...\n", encoding="utf-8")

    good = tmp_path / "clean.py"
    good.write_text("PUBLIC_INFO = 'no secrets here'\n", encoding="utf-8")

    bad_hits = find_private_key_violations([bad])
    assert len(bad_hits) == 1
    assert "private key" in bad_hits[0].lower()
    assert find_private_key_violations([good]) == []


def test_detector_a03_catches_injection_and_allows_safe_alternatives(tmp_path: Path):
    bad = tmp_path / "bad_a03.py"
    bad.write_text(
        "import pickle\n"
        "import yaml\n"
        "eval('1 + 1')\n"
        "exec('x = 1')\n"
        "pickle.loads(b'data')\n"
        "yaml.load('a: 1')\n"
        "yaml.load('a: 1', Loader=yaml.FullLoader)\n",
        encoding="utf-8",
    )
    good = tmp_path / "good_a03.py"
    good.write_text(
        "import yaml\n"
        "class Model:\n"
        "    def eval(self):\n"
        "        return self\n"
        "Model().eval()\n"
        "yaml.safe_load('a: 1')\n"
        "yaml.load('a: 1', Loader=yaml.SafeLoader)\n",
        encoding="utf-8",
    )

    bad_hits = find_code_injection_violations([bad])
    assert len(bad_hits) == 5
    assert any("eval" in h for h in bad_hits)
    assert any("exec" in h for h in bad_hits)
    assert any("pickle.loads" in h for h in bad_hits)
    assert sum("yaml.load" in h for h in bad_hits) == 2
    assert find_code_injection_violations([good]) == []


def test_detector_a05_catches_csp_violations_and_allows_clean_html(tmp_path: Path):
    bad = tmp_path / "bad.html"
    bad.write_text(
        '<script src="https://cdn.example.com/lib.js"></script>\n'
        '<script src="https://unpkg.com/pkg@1.0.0"></script>\n'
        '<script src="https://cdnjs.cloudflare.com/ajax/libs/x.js"></script>\n'
        '<button onclick="alert(1)">Click</button>\n'
        '<img src="x" onerror="alert(1)">\n'
        '<div>{{ user_input|safe }}</div>\n',
        encoding="utf-8",
    )
    good = tmp_path / "good.html"
    good.write_text(
        '<!doctype html>\n'
        '<html lang="en">\n'
        '<head><meta name="viewport" content="width=device-width, initial-scale=1"></head>\n'
        '<body>\n'
        '  <script src="{{ url_for(\'static\', filename=\'js/app.js\') }}"></script>\n'
        '  <div>{{ user_input }}</div>\n'
        '</body>\n'
        '</html>\n',
        encoding="utf-8",
    )

    bad_hits = find_template_csp_violations([bad])
    assert len(bad_hits) == 6
    assert sum("CDN" in h for h in bad_hits) == 3
    assert sum("inline JS event handler" in h for h in bad_hits) == 2
    assert sum("|safe" in h for h in bad_hits) == 1
    assert find_template_csp_violations([good]) == []


def test_detector_a07_catches_missing_salted_hash_and_constant_time_compare(tmp_path: Path):
    bad = tmp_path / "bad_auth.py"
    bad.write_text(
        "def verify(stored, supplied):\n"
        "    return stored == supplied\n",
        encoding="utf-8",
    )
    good = tmp_path / "good_auth.py"
    good.write_text(
        "import hmac\n"
        "from werkzeug.security import generate_password_hash, check_password_hash\n"
        "def make_hash(pw):\n"
        "    return generate_password_hash(pw, method='pbkdf2:sha256:600000')\n"
        "def verify(h, pw):\n"
        "    return check_password_hash(h, pw) and hmac.compare_digest('a', 'a')\n",
        encoding="utf-8",
    )

    bad_hits = find_auth_crypto_violations([bad])
    assert len(bad_hits) == 2
    assert any("salted password hashing" in h for h in bad_hits)
    assert any("constant-time" in h for h in bad_hits)
    assert find_auth_crypto_violations([good]) == []
