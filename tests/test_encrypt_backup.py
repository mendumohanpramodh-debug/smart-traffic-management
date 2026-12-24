"""Unit and CLI tests for scripts/encrypt_backup.py.

Strictly isolated: requires only Python stdlib + pytest (no cv2, PyYAML,
cryptography, or YOLO weights).
"""

from __future__ import annotations

import gzip
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import encrypt_backup as eb

FAST_ITERATIONS = 5_000


def _make_sqlite_db(path: Path) -> Path:
    conn = sqlite3.connect(path)
    try:
        conn.execute(
            "CREATE TABLE violations (id INTEGER PRIMARY KEY, lane TEXT, payload BLOB)"
        )
        rows = [
            (i, f"lane-{i % 4}", os.urandom(256))
            for i in range(1, 51)
        ]
        conn.executemany(
            "INSERT INTO violations (id, lane, payload) VALUES (?, ?, ?)", rows
        )
        conn.commit()
    finally:
        conn.close()
    return path


def _make_gzip_file(path: Path) -> tuple[Path, bytes]:
    # Exceed 64 KiB CHUNK_SIZE to exercise multi-chunk CTR streaming.
    raw = (b"smart-traffic-backup-record-0123456789\n" * 4000) + os.urandom(80_000)
    compressed = gzip.compress(raw, compresslevel=6)
    path.write_bytes(compressed)
    return path, raw


def _flip_bit(path: Path, byte_offset: int, bit_mask: int = 0x01) -> None:
    data = bytearray(path.read_bytes())
    data[byte_offset] ^= bit_mask
    path.write_bytes(bytes(data))


def test_roundtrip_sqlite_binary_default_iterations(tmp_path: Path) -> None:
    db_src = _make_sqlite_db(tmp_path / "traffic.db")
    enc_path = tmp_path / "traffic.db.enc"
    dec_path = tmp_path / "traffic.restored.db"
    passphrase = "correct-horse-battery-staple!"

    enc_meta = eb.encrypt_file(db_src, enc_path, passphrase)
    assert enc_meta["ok"] is True
    assert enc_meta["iterations"] == eb.DEFAULT_ITERATIONS == 200_000
    assert enc_path.read_bytes().startswith(eb.MAGIC)

    ver_meta = eb.verify_file(enc_path, passphrase)
    assert ver_meta["valid"] is True
    assert ver_meta["magic"] == "STMENC01"
    assert ver_meta["iterations"] == 200_000
    assert ver_meta["ciphertext_bytes"] == db_src.stat().st_size

    dec_meta = eb.decrypt_file(enc_path, dec_path, passphrase)
    assert dec_meta["ok"] is True
    assert dec_path.read_bytes() == db_src.read_bytes()

    # Verify restored SQLite database integrity and contents.
    conn = sqlite3.connect(dec_path)
    try:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert conn.execute("SELECT COUNT(*) FROM violations").fetchone()[0] == 50
    finally:
        conn.close()


def test_roundtrip_multichunk_gzip_binary(tmp_path: Path) -> None:
    gz_src, original_raw = _make_gzip_file(tmp_path / "archive.bin.gz")
    assert gz_src.stat().st_size > eb.CHUNK_SIZE

    enc_path = tmp_path / "archive.bin.gz.enc"
    dec_path = tmp_path / "archive.restored.gz"
    passphrase = "gzip-archive-secret-key"

    eb.encrypt_file(gz_src, enc_path, passphrase, iterations=FAST_ITERATIONS)
    eb.decrypt_file(enc_path, dec_path, passphrase)

    assert dec_path.read_bytes() == gz_src.read_bytes()
    assert gzip.decompress(dec_path.read_bytes()) == original_raw


def test_wrong_passphrase_rejected_before_decrypt(tmp_path: Path) -> None:
    src = tmp_path / "secret.bin"
    src.write_bytes(b"sensitive traffic enforcement data" * 100)
    enc = tmp_path / "secret.bin.enc"
    dec = tmp_path / "should_not_exist.bin"

    eb.encrypt_file(src, enc, "right-passphrase", iterations=FAST_ITERATIONS)

    with pytest.raises(eb.AuthenticationError):
        eb.verify_file(enc, "wrong-passphrase")

    with pytest.raises(eb.AuthenticationError):
        eb.decrypt_file(enc, dec, "wrong-passphrase")

    assert not dec.exists()
    # Ensure no leftover temporary files in output directory.
    assert [p.name for p in tmp_path.iterdir() if p.name.endswith(".tmp")] == []


@pytest.mark.parametrize(
    ("region", "offset", "expected_exc"),
    [
        ("magic", 0, eb.EnvelopeFormatError),
        ("iterations_lsb", 11, eb.AuthenticationError),
        ("salt", 12, eb.AuthenticationError),
        ("nonce", 28, eb.AuthenticationError),
        ("ciphertext_start", eb.HEADER_SIZE, eb.AuthenticationError),
        ("ciphertext_mid", eb.HEADER_SIZE + 123, eb.AuthenticationError),
        ("tag_start", -eb.TAG_SIZE, eb.AuthenticationError),
        ("tag_end", -1, eb.AuthenticationError),
    ],
)
def test_single_bit_tamper_detection(
    tmp_path: Path,
    region: str,
    offset: int,
    expected_exc: type[Exception],
) -> None:
    src = tmp_path / "data.bin"
    src.write_bytes(os.urandom(512))
    enc = tmp_path / f"tampered_{region}.enc"
    dec = tmp_path / f"dec_{region}.bin"
    passphrase = "tamper-check-passphrase"

    eb.encrypt_file(src, enc, passphrase, iterations=FAST_ITERATIONS)
    _flip_bit(enc, offset, 0x01)

    with pytest.raises(expected_exc):
        eb.verify_file(enc, passphrase)

    with pytest.raises(expected_exc):
        eb.decrypt_file(enc, dec, passphrase)

    assert not dec.exists()


def test_truncated_and_extended_envelopes_rejected(tmp_path: Path) -> None:
    src = tmp_path / "data.bin"
    src.write_bytes(b"hello world" * 10)
    enc = tmp_path / "data.enc"
    passphrase = "truncate-passphrase"

    eb.encrypt_file(src, enc, passphrase, iterations=FAST_ITERATIONS)
    valid_bytes = enc.read_bytes()

    # Too short to contain header + tag
    too_short = tmp_path / "short.enc"
    too_short.write_bytes(valid_bytes[: eb.MIN_ENVELOPE_SIZE - 1])
    with pytest.raises(eb.EnvelopeFormatError):
        eb.verify_file(too_short, passphrase)

    # Truncated by 1 byte
    truncated = tmp_path / "trunc.enc"
    truncated.write_bytes(valid_bytes[:-1])
    with pytest.raises(eb.AuthenticationError):
        eb.verify_file(truncated, passphrase)

    # Appended trailing byte
    extended = tmp_path / "ext.enc"
    extended.write_bytes(valid_bytes + b"\x00")
    with pytest.raises(eb.AuthenticationError):
        eb.verify_file(extended, passphrase)


def test_empty_file_roundtrip_verify_and_rotate(tmp_path: Path) -> None:
    empty_src = tmp_path / "empty.bin"
    empty_src.write_bytes(b"")
    enc = tmp_path / "empty.enc"
    rot = tmp_path / "empty.rot.enc"
    dec = tmp_path / "empty.dec"

    enc_meta = eb.encrypt_file(empty_src, enc, "pass-1", iterations=FAST_ITERATIONS)
    assert enc_meta["plaintext_bytes"] == 0
    assert enc.stat().st_size == eb.MIN_ENVELOPE_SIZE

    ver_meta = eb.verify_file(enc, "pass-1")
    assert ver_meta["valid"] is True
    assert ver_meta["ciphertext_bytes"] == 0

    eb.rotate_key(enc, rot, "pass-1", "pass-2", iterations=FAST_ITERATIONS)
    with pytest.raises(eb.AuthenticationError):
        eb.verify_file(rot, "pass-1")
    assert eb.verify_file(rot, "pass-2")["valid"] is True

    eb.decrypt_file(rot, dec, "pass-2")
    assert dec.read_bytes() == b""


def test_non_deterministic_ciphertext_unique_salt_and_nonce(tmp_path: Path) -> None:
    src = tmp_path / "same.bin"
    src.write_bytes(b"identical-plaintext-payload" * 50)
    enc1 = tmp_path / "same1.enc"
    enc2 = tmp_path / "same2.enc"
    passphrase = "same-passphrase"

    eb.encrypt_file(src, enc1, passphrase, iterations=FAST_ITERATIONS)
    eb.encrypt_file(src, enc2, passphrase, iterations=FAST_ITERATIONS)

    b1 = enc1.read_bytes()
    b2 = enc2.read_bytes()
    assert b1 != b2

    _, _, salt1, nonce1 = eb.HEADER_STRUCT.unpack(b1[: eb.HEADER_SIZE])
    _, _, salt2, nonce2 = eb.HEADER_STRUCT.unpack(b2[: eb.HEADER_SIZE])
    assert salt1 != salt2
    assert nonce1 != nonce2
    assert b1[eb.HEADER_SIZE : -eb.TAG_SIZE] != b2[eb.HEADER_SIZE : -eb.TAG_SIZE]
    assert b1[-eb.TAG_SIZE :] != b2[-eb.TAG_SIZE :]


def test_key_rotation_separate_and_inplace(tmp_path: Path) -> None:
    src = _make_sqlite_db(tmp_path / "rotate.db")
    enc = tmp_path / "rotate.enc"
    enc_rotated = tmp_path / "rotate_new.enc"
    dec = tmp_path / "rotate_out.db"

    eb.encrypt_file(src, enc, "old-secret", iterations=FAST_ITERATIONS)
    orig_bytes = enc.read_bytes()

    # Rotate to a new destination path
    rot_meta = eb.rotate_key(
        enc, enc_rotated, "old-secret", "new-secret", iterations=FAST_ITERATIONS
    )
    assert rot_meta["ok"] is True
    assert enc_rotated.read_bytes() != orig_bytes

    with pytest.raises(eb.AuthenticationError):
        eb.verify_file(enc_rotated, "old-secret")
    assert eb.verify_file(enc_rotated, "new-secret")["valid"] is True

    # Failed in-place rotation with wrong old passphrase must not corrupt original
    with pytest.raises(eb.AuthenticationError):
        eb.rotate_key(
            enc_rotated, enc_rotated, "wrong-secret", "third-secret", iterations=FAST_ITERATIONS
        )
    assert eb.verify_file(enc_rotated, "new-secret")["valid"] is True

    # Successful atomic in-place rotation
    eb.rotate_key(
        enc_rotated, enc_rotated, "new-secret", "third-secret", iterations=FAST_ITERATIONS
    )
    with pytest.raises(eb.AuthenticationError):
        eb.verify_file(enc_rotated, "new-secret")
    eb.decrypt_file(enc_rotated, dec, "third-secret")
    assert dec.read_bytes() == src.read_bytes()


def test_input_validation_errors(tmp_path: Path) -> None:
    src = tmp_path / "f.bin"
    src.write_bytes(b"abc")
    dst = tmp_path / "f.enc"

    with pytest.raises(ValueError):
        eb.encrypt_file(src, dst, "", iterations=FAST_ITERATIONS)
    with pytest.raises(ValueError):
        eb.encrypt_file(src, dst, "pw", iterations=0)
    with pytest.raises(ValueError):
        eb.encrypt_file(src, dst, "pw", iterations=eb.MAX_ITERATIONS + 1)
    with pytest.raises(FileNotFoundError):
        eb.encrypt_file(tmp_path / "missing.bin", dst, "pw", iterations=FAST_ITERATIONS)


def test_cli_json_workflow_env_and_file_passphrases(tmp_path: Path) -> None:
    script = ROOT / "scripts" / "encrypt_backup.py"
    src = _make_sqlite_db(tmp_path / "cli.db")
    enc = tmp_path / "cli.db.enc"
    rot = tmp_path / "cli.db.rot.enc"
    dec = tmp_path / "cli.db.dec"

    pass_file = tmp_path / "new_key.txt"
    pass_file.write_text("file-based-new-secret\n", encoding="utf-8")

    env = os.environ.copy()
    env["BACKUP_ENCRYPTION_KEY"] = "env-initial-secret"

    def run_cli(*args: str, custom_env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(script), *args],
            env=custom_env if custom_env is not None else env,
            capture_output=True,
            text=True,
            check=False,
        )

    # 1. Encrypt using default BACKUP_ENCRYPTION_KEY env var
    r_enc = run_cli(
        "encrypt",
        "--input",
        str(src),
        "--output",
        str(enc),
        "--iterations",
        str(FAST_ITERATIONS),
        "--json",
    )
    assert r_enc.returncode == eb.EXIT_OK, r_enc.stderr
    enc_json = json.loads(r_enc.stdout)
    assert enc_json["ok"] is True
    assert enc_json["operation"] == "encrypt"
    assert enc_json["plaintext_bytes"] == src.stat().st_size

    # 2. Verify with correct passphrase -> exit 0
    r_ver = run_cli("verify", "--input", str(enc), "--json")
    assert r_ver.returncode == eb.EXIT_OK, r_ver.stderr
    ver_json = json.loads(r_ver.stdout)
    assert ver_json["ok"] is True
    assert ver_json["valid"] is True

    # 3. Verify with wrong passphrase -> exit 2 + JSON valid=False
    bad_env = env.copy()
    bad_env["BACKUP_ENCRYPTION_KEY"] = "not-the-right-key"
    r_bad = run_cli("verify", "--input", str(enc), "--json", custom_env=bad_env)
    assert r_bad.returncode == eb.EXIT_AUTH_FAILURE
    bad_json = json.loads(r_bad.stdout)
    assert bad_json["ok"] is False
    assert bad_json["valid"] is False
    assert bad_json["error_type"] == "AuthenticationError"

    # 4. Rotate from env key to --new-passphrase-file -> exit 0
    r_rot = run_cli(
        "--json",
        "rotate",
        "--input",
        str(enc),
        "--output",
        str(rot),
        "--new-passphrase-file",
        str(pass_file),
        "--iterations",
        str(FAST_ITERATIONS),
    )
    assert r_rot.returncode == eb.EXIT_OK, r_rot.stderr
    rot_json = json.loads(r_rot.stdout)
    assert rot_json["ok"] is True
    assert rot_json["operation"] == "rotate"

    # 5. Decrypt using --passphrase-file -> exit 0 and byte-identical output
    r_dec = run_cli(
        "decrypt",
        "--input",
        str(rot),
        "--output",
        str(dec),
        "--passphrase-file",
        str(pass_file),
        "--json",
    )
    assert r_dec.returncode == eb.EXIT_OK, r_dec.stderr
    dec_json = json.loads(r_dec.stdout)
    assert dec_json["ok"] is True
    assert dec.read_bytes() == src.read_bytes()

    # 6. Missing passphrase env var -> exit 1 + JSON error
    empty_env = {k: v for k, v in env.items() if k != "BACKUP_ENCRYPTION_KEY"}
    r_missing = run_cli(
        "verify",
        "--input",
        str(rot),
        "--passphrase-env",
        "UNSET_BACKUP_KEY_VAR",
        "--json",
        custom_env=empty_env,
    )
    assert r_missing.returncode == eb.EXIT_ERROR
    missing_json = json.loads(r_missing.stdout)
    assert missing_json["ok"] is False
    assert missing_json["error_type"] == "ValueError"
