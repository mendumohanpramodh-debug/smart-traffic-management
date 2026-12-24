#!/usr/bin/env python3
"""Authenticated backup encryption, decryption, verification, and key rotation CLI.

Uses only the Python standard library (zero third-party cryptographic packages).

Binary envelope format (STMENC01):
    +----------+------------+--------+--------+--------------+---------+
    | Magic    | Iterations | Salt   | Nonce  | Ciphertext   | MAC Tag |
    | 8 bytes  | 4 bytes BE | 16 B   | 16 B   | N bytes      | 32 B    |
    +----------+------------+--------+--------+--------------+---------+
    |<---------------- 44-byte Header ------->|              |         |
    |<--------------- Authenticated by HMAC-SHA256 --------->|         |

Cryptographic design:
    - Key derivation: PBKDF2-HMAC-SHA256 (default 200,000 iterations) derives a
      32-byte master key from the passphrase and per-file 16-byte random salt.
    - Subkey separation: domain-separated HMAC-SHA256 expands the master key
      into independent 32-byte encryption and MAC keys.
    - Encryption: SHA-256 CTR-mode keystream (SHA-256(enc_key || nonce || counter_be64))
      XORed with plaintext in streaming chunks.
    - Authentication (Encrypt-then-MAC): HMAC-SHA256 over header || ciphertext,
      verified in constant time with hmac.compare_digest BEFORE decrypting.

Examples:
    export BACKUP_ENCRYPTION_KEY="strong-passphrase"
    python3 scripts/encrypt_backup.py encrypt --input data/traffic.db --output backup.enc
    python3 scripts/encrypt_backup.py verify  --input backup.enc --json
    python3 scripts/encrypt_backup.py decrypt --input backup.enc --output restored.db
    export BACKUP_ENCRYPTION_NEW_KEY="new-strong-passphrase"
    python3 scripts/encrypt_backup.py rotate  --input backup.enc --output backup.enc --json
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import secrets
import struct
import sys
import tempfile
from pathlib import Path
from typing import Any

MAGIC = b"STMENC01"
FORMAT_VERSION = 1
SALT_SIZE = 16
NONCE_SIZE = 16
KEY_SIZE = 32
TAG_SIZE = 32
HEADER_STRUCT = struct.Struct(">8sI16s16s")
HEADER_SIZE = HEADER_STRUCT.size  # 44 bytes
MIN_ENVELOPE_SIZE = HEADER_SIZE + TAG_SIZE  # 76 bytes

DEFAULT_ITERATIONS = 200_000
MAX_ITERATIONS = 10_000_000
CHUNK_SIZE = 64 * 1024  # 64 KiB

DEFAULT_PASSPHRASE_ENV = "BACKUP_ENCRYPTION_KEY"
DEFAULT_NEW_PASSPHRASE_ENV = "BACKUP_ENCRYPTION_NEW_KEY"

_ENC_DOMAIN = b"STMENC01-enc"
_MAC_DOMAIN = b"STMENC01-mac"

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_AUTH_FAILURE = 2


class BackupEncryptionError(Exception):
    """Base exception for backup encryption and decryption errors."""


class EnvelopeFormatError(BackupEncryptionError):
    """Raised when an encrypted file has an invalid or truncated STMENC01 envelope."""


class AuthenticationError(BackupEncryptionError):
    """Raised when HMAC verification fails due to wrong passphrase or tampering."""


def _normalize_passphrase(passphrase: str | bytes) -> bytes:
    if isinstance(passphrase, str):
        raw = passphrase.encode("utf-8")
    elif isinstance(passphrase, (bytes, bytearray)):
        raw = bytes(passphrase)
    else:
        raise TypeError("passphrase must be str or bytes")
    if not raw:
        raise ValueError("passphrase must not be empty")
    return raw


def _validate_iterations(iterations: int) -> int:
    if isinstance(iterations, bool) or not isinstance(iterations, int):
        raise TypeError("iterations must be an integer")
    if iterations < 1 or iterations > MAX_ITERATIONS:
        raise ValueError(f"iterations must be between 1 and {MAX_ITERATIONS}")
    return iterations


def _derive_keys(passphrase_bytes: bytes, salt: bytes, iterations: int) -> tuple[bytes, bytes]:
    """Derive independent 256-bit encryption and MAC keys via PBKDF2-HMAC-SHA256."""
    master_key = hashlib.pbkdf2_hmac(
        "sha256",
        passphrase_bytes,
        salt,
        iterations,
        dklen=KEY_SIZE,
    )
    enc_key = hmac.new(master_key, _ENC_DOMAIN, hashlib.sha256).digest()
    mac_key = hmac.new(master_key, _MAC_DOMAIN, hashlib.sha256).digest()
    return enc_key, mac_key


class _CTRKeystream:
    """Streaming SHA-256 CTR-mode keystream generator, chunk-boundary independent."""

    __slots__ = ("_buffer", "_counter", "_prefix")

    def __init__(self, enc_key: bytes, nonce: bytes) -> None:
        self._prefix = enc_key + nonce
        self._counter = 0
        self._buffer = b""

    def xor(self, data: bytes) -> bytes:
        n = len(data)
        if n == 0:
            return b""

        buf = self._buffer
        if len(buf) < n:
            needed = n - len(buf)
            num_blocks = (needed + 31) // 32
            prefix = self._prefix
            start = self._counter
            pack_u64 = struct.Struct(">Q").pack
            sha256 = hashlib.sha256
            blocks = [
                sha256(prefix + pack_u64(c)).digest()
                for c in range(start, start + num_blocks)
            ]
            self._counter = start + num_blocks
            buf = buf + b"".join(blocks)

        keystream = buf[:n]
        self._buffer = buf[n:]
        return (int.from_bytes(data, "big") ^ int.from_bytes(keystream, "big")).to_bytes(n, "big")


def _parse_and_verify_envelope(
    path: Path,
    passphrase_bytes: bytes,
) -> tuple[int, bytes, bytes, bytes, int, int]:
    """Validate envelope header and verify HMAC-SHA256 tag before any decryption.

    Returns:
        (iterations, salt, nonce, enc_key, ciphertext_len, total_size)
    """
    if not path.exists():
        raise FileNotFoundError(f"Input file not found: {path}")
    if not path.is_file():
        raise IsADirectoryError(f"Input path is not a regular file: {path}")

    total_size = path.stat().st_size
    if total_size < MIN_ENVELOPE_SIZE:
        raise EnvelopeFormatError(
            f"File is too small to be a valid {MAGIC.decode('ascii')} envelope "
            f"({total_size} bytes < {MIN_ENVELOPE_SIZE} minimum)"
        )

    ciphertext_len = total_size - HEADER_SIZE - TAG_SIZE

    with path.open("rb") as handle:
        header = handle.read(HEADER_SIZE)
        if len(header) != HEADER_SIZE:
            raise EnvelopeFormatError("Failed to read complete envelope header")

        magic, iterations, salt, nonce = HEADER_STRUCT.unpack(header)
        if magic != MAGIC:
            raise EnvelopeFormatError(
                f"Invalid envelope magic header: expected {MAGIC!r}, got {magic!r}"
            )
        if iterations < 1 or iterations > MAX_ITERATIONS:
            raise EnvelopeFormatError(
                f"Invalid PBKDF2 iteration count in header: {iterations}"
            )

        enc_key, mac_key = _derive_keys(passphrase_bytes, salt, iterations)

        mac = hmac.new(mac_key, header, hashlib.sha256)
        remaining = ciphertext_len
        while remaining > 0:
            chunk = handle.read(min(CHUNK_SIZE, remaining))
            if not chunk:
                raise EnvelopeFormatError("Unexpected EOF while reading ciphertext")
            mac.update(chunk)
            remaining -= len(chunk)

        stored_tag = handle.read(TAG_SIZE)
        if len(stored_tag) != TAG_SIZE:
            raise EnvelopeFormatError("Unexpected EOF while reading authentication tag")

        # Ensure file did not grow concurrently while being verified
        if handle.read(1):
            raise EnvelopeFormatError("Trailing unexpected bytes after authentication tag")

    computed_tag = mac.digest()
    if not hmac.compare_digest(computed_tag, stored_tag):
        raise AuthenticationError(
            "Authentication failed: wrong passphrase or file has been tampered with"
        )

    return iterations, salt, nonce, enc_key, ciphertext_len, total_size


def _atomic_temp_file(dst: Path):
    """Create a secure temporary file in dst's parent directory for atomic replacement."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    return tempfile.NamedTemporaryFile(
        mode="wb",
        dir=dst.parent,
        prefix=f".{dst.name}.",
        suffix=".tmp",
        delete=False,
    )


def encrypt_file(
    src: str | os.PathLike[str],
    dst: str | os.PathLike[str],
    passphrase: str | bytes,
    *,
    iterations: int = DEFAULT_ITERATIONS,
) -> dict[str, Any]:
    """Encrypt *src* into *dst* using the STMENC01 authenticated envelope format."""
    src_path = Path(src)
    dst_path = Path(dst)
    passphrase_bytes = _normalize_passphrase(passphrase)
    iterations = _validate_iterations(iterations)

    if not src_path.exists():
        raise FileNotFoundError(f"Input file not found: {src_path}")
    if not src_path.is_file():
        raise IsADirectoryError(f"Input path is not a regular file: {src_path}")

    salt = secrets.token_bytes(SALT_SIZE)
    nonce = secrets.token_bytes(NONCE_SIZE)
    header = HEADER_STRUCT.pack(MAGIC, iterations, salt, nonce)
    enc_key, mac_key = _derive_keys(passphrase_bytes, salt, iterations)

    stream = _CTRKeystream(enc_key, nonce)
    mac = hmac.new(mac_key, header, hashlib.sha256)
    plaintext_digest = hashlib.sha256()
    plaintext_bytes = 0

    tmp_path: Path | None = None
    try:
        with src_path.open("rb") as in_handle, _atomic_temp_file(dst_path) as tmp_handle:
            tmp_path = Path(tmp_handle.name)
            tmp_handle.write(header)

            while True:
                chunk = in_handle.read(CHUNK_SIZE)
                if not chunk:
                    break
                plaintext_bytes += len(chunk)
                plaintext_digest.update(chunk)
                ct_chunk = stream.xor(chunk)
                mac.update(ct_chunk)
                tmp_handle.write(ct_chunk)

            tag = mac.digest()
            tmp_handle.write(tag)
            tmp_handle.flush()
            os.fsync(tmp_handle.fileno())

        os.replace(tmp_path, dst_path)
        tmp_path = None
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)

    return {
        "ok": True,
        "operation": "encrypt",
        "input": str(src_path),
        "output": str(dst_path),
        "magic": MAGIC.decode("ascii"),
        "version": FORMAT_VERSION,
        "iterations": iterations,
        "plaintext_bytes": plaintext_bytes,
        "envelope_bytes": HEADER_SIZE + plaintext_bytes + TAG_SIZE,
        "plaintext_sha256": plaintext_digest.hexdigest(),
    }


def verify_file(
    path: str | os.PathLike[str],
    passphrase: str | bytes,
) -> dict[str, Any]:
    """Verify an STMENC01 envelope's header and HMAC-SHA256 tag without decrypting."""
    file_path = Path(path)
    passphrase_bytes = _normalize_passphrase(passphrase)
    iterations, _salt, _nonce, _enc_key, ciphertext_len, total_size = (
        _parse_and_verify_envelope(file_path, passphrase_bytes)
    )
    return {
        "ok": True,
        "valid": True,
        "operation": "verify",
        "path": str(file_path),
        "magic": MAGIC.decode("ascii"),
        "version": FORMAT_VERSION,
        "iterations": iterations,
        "ciphertext_bytes": ciphertext_len,
        "envelope_bytes": total_size,
    }


def decrypt_file(
    src: str | os.PathLike[str],
    dst: str | os.PathLike[str],
    passphrase: str | bytes,
) -> dict[str, Any]:
    """Verify HMAC-SHA256 tag and decrypt *src* atomically into *dst*."""
    src_path = Path(src)
    dst_path = Path(dst)
    passphrase_bytes = _normalize_passphrase(passphrase)

    # Verify MAC strictly BEFORE decrypting any byte or creating any output file.
    iterations, _salt, nonce, enc_key, ciphertext_len, total_size = (
        _parse_and_verify_envelope(src_path, passphrase_bytes)
    )

    stream = _CTRKeystream(enc_key, nonce)
    plaintext_digest = hashlib.sha256()

    tmp_path: Path | None = None
    try:
        with src_path.open("rb") as in_handle, _atomic_temp_file(dst_path) as tmp_handle:
            tmp_path = Path(tmp_handle.name)
            in_handle.seek(HEADER_SIZE)

            remaining = ciphertext_len
            while remaining > 0:
                ct_chunk = in_handle.read(min(CHUNK_SIZE, remaining))
                if not ct_chunk:
                    raise EnvelopeFormatError("Unexpected EOF during decryption")
                pt_chunk = stream.xor(ct_chunk)
                plaintext_digest.update(pt_chunk)
                tmp_handle.write(pt_chunk)
                remaining -= len(ct_chunk)

            tmp_handle.flush()
            os.fsync(tmp_handle.fileno())

        os.replace(tmp_path, dst_path)
        tmp_path = None
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)

    return {
        "ok": True,
        "operation": "decrypt",
        "input": str(src_path),
        "output": str(dst_path),
        "magic": MAGIC.decode("ascii"),
        "version": FORMAT_VERSION,
        "iterations": iterations,
        "plaintext_bytes": ciphertext_len,
        "envelope_bytes": total_size,
        "plaintext_sha256": plaintext_digest.hexdigest(),
    }


def rotate_key(
    src: str | os.PathLike[str],
    dst: str | os.PathLike[str],
    old_passphrase: str | bytes,
    new_passphrase: str | bytes,
    *,
    iterations: int = DEFAULT_ITERATIONS,
) -> dict[str, Any]:
    """Re-encrypt *src* under *new_passphrase* into *dst* without writing plaintext to disk.

    Supports safe atomic in-place rotation when *src* and *dst* refer to the same file.
    """
    src_path = Path(src)
    dst_path = Path(dst)
    old_bytes = _normalize_passphrase(old_passphrase)
    new_bytes = _normalize_passphrase(new_passphrase)
    new_iterations = _validate_iterations(iterations)

    # Verify the existing envelope before touching any output.
    old_iterations, _old_salt, old_nonce, old_enc_key, ciphertext_len, _total_size = (
        _parse_and_verify_envelope(src_path, old_bytes)
    )

    new_salt = secrets.token_bytes(SALT_SIZE)
    new_nonce = secrets.token_bytes(NONCE_SIZE)
    new_header = HEADER_STRUCT.pack(MAGIC, new_iterations, new_salt, new_nonce)
    new_enc_key, new_mac_key = _derive_keys(new_bytes, new_salt, new_iterations)

    old_stream = _CTRKeystream(old_enc_key, old_nonce)
    new_stream = _CTRKeystream(new_enc_key, new_nonce)
    new_mac = hmac.new(new_mac_key, new_header, hashlib.sha256)
    plaintext_digest = hashlib.sha256()

    tmp_path: Path | None = None
    try:
        with src_path.open("rb") as in_handle, _atomic_temp_file(dst_path) as tmp_handle:
            tmp_path = Path(tmp_handle.name)
            in_handle.seek(HEADER_SIZE)
            tmp_handle.write(new_header)

            remaining = ciphertext_len
            while remaining > 0:
                old_ct_chunk = in_handle.read(min(CHUNK_SIZE, remaining))
                if not old_ct_chunk:
                    raise EnvelopeFormatError("Unexpected EOF during key rotation")
                pt_chunk = old_stream.xor(old_ct_chunk)
                plaintext_digest.update(pt_chunk)
                new_ct_chunk = new_stream.xor(pt_chunk)
                new_mac.update(new_ct_chunk)
                tmp_handle.write(new_ct_chunk)
                remaining -= len(old_ct_chunk)

            tmp_handle.write(new_mac.digest())
            tmp_handle.flush()
            os.fsync(tmp_handle.fileno())

        os.replace(tmp_path, dst_path)
        tmp_path = None
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)

    return {
        "ok": True,
        "operation": "rotate",
        "input": str(src_path),
        "output": str(dst_path),
        "magic": MAGIC.decode("ascii"),
        "version": FORMAT_VERSION,
        "old_iterations": old_iterations,
        "iterations": new_iterations,
        "plaintext_bytes": ciphertext_len,
        "envelope_bytes": HEADER_SIZE + ciphertext_len + TAG_SIZE,
        "plaintext_sha256": plaintext_digest.hexdigest(),
    }


def _read_passphrase(
    *,
    env_name: str,
    file_path: str | None,
    label: str = "passphrase",
) -> str:
    """Safely load a passphrase from a file or environment variable (never argv)."""
    if file_path is not None:
        p = Path(file_path)
        if not p.exists():
            raise FileNotFoundError(f"Passphrase file not found ({label}): {p}")
        value = p.read_text(encoding="utf-8").rstrip("\r\n")
        if not value:
            raise ValueError(f"Passphrase file is empty ({label}): {p}")
        return value

    value = os.environ.get(env_name, "")
    if not value:
        raise ValueError(
            f"Missing {label}: set environment variable {env_name} or provide a passphrase file"
        )
    return value


def _add_json_arg(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--json",
        action="store_true",
        default=argparse.SUPPRESS,
        help="emit machine-readable JSON output",
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="encrypt_backup.py",
        description=(
            "Standalone authenticated backup encryption & decryption tool "
            "(STMENC01: PBKDF2-HMAC-SHA256 + SHA-256 CTR + Encrypt-then-MAC HMAC-SHA256)."
        ),
    )
    parser.add_argument(
        "--json",
        action="store_true",
        default=False,
        help="emit machine-readable JSON output",
    )

    subparsers = parser.add_subparsers(dest="command", required=True)

    # encrypt
    p_enc = subparsers.add_parser("encrypt", help="encrypt a backup file")
    p_enc.add_argument("--input", "-i", required=True, help="source plaintext file")
    p_enc.add_argument("--output", "-o", required=True, help="destination encrypted file")
    p_enc.add_argument(
        "--passphrase-env",
        default=DEFAULT_PASSPHRASE_ENV,
        help=f"environment variable holding the passphrase (default: {DEFAULT_PASSPHRASE_ENV})",
    )
    p_enc.add_argument(
        "--passphrase-file",
        default=None,
        help="path to a file containing the passphrase (overrides --passphrase-env)",
    )
    p_enc.add_argument(
        "--iterations",
        type=int,
        default=DEFAULT_ITERATIONS,
        help=f"PBKDF2-HMAC-SHA256 iteration count (default: {DEFAULT_ITERATIONS})",
    )
    _add_json_arg(p_enc)

    # decrypt
    p_dec = subparsers.add_parser("decrypt", help="authenticate and decrypt a backup file")
    p_dec.add_argument("--input", "-i", required=True, help="source encrypted file")
    p_dec.add_argument("--output", "-o", required=True, help="destination plaintext file")
    p_dec.add_argument(
        "--passphrase-env",
        default=DEFAULT_PASSPHRASE_ENV,
        help=f"environment variable holding the passphrase (default: {DEFAULT_PASSPHRASE_ENV})",
    )
    p_dec.add_argument(
        "--passphrase-file",
        default=None,
        help="path to a file containing the passphrase (overrides --passphrase-env)",
    )
    _add_json_arg(p_dec)

    # verify
    p_ver = subparsers.add_parser("verify", help="verify envelope integrity and HMAC tag")
    p_ver.add_argument("--input", "-i", required=True, help="encrypted file to verify")
    p_ver.add_argument(
        "--passphrase-env",
        default=DEFAULT_PASSPHRASE_ENV,
        help=f"environment variable holding the passphrase (default: {DEFAULT_PASSPHRASE_ENV})",
    )
    p_ver.add_argument(
        "--passphrase-file",
        default=None,
        help="path to a file containing the passphrase (overrides --passphrase-env)",
    )
    _add_json_arg(p_ver)

    # rotate
    p_rot = subparsers.add_parser(
        "rotate",
        help="re-encrypt a backup file with a new passphrase (supports in-place rotation)",
    )
    p_rot.add_argument("--input", "-i", required=True, help="source encrypted file")
    p_rot.add_argument("--output", "-o", required=True, help="destination encrypted file")
    p_rot.add_argument(
        "--old-passphrase-env",
        "--passphrase-env",
        dest="old_passphrase_env",
        default=DEFAULT_PASSPHRASE_ENV,
        help=(
            "environment variable holding the current passphrase "
            f"(default: {DEFAULT_PASSPHRASE_ENV})"
        ),
    )
    p_rot.add_argument(
        "--old-passphrase-file",
        "--passphrase-file",
        dest="old_passphrase_file",
        default=None,
        help="path to a file containing the current passphrase",
    )
    p_rot.add_argument(
        "--new-passphrase-env",
        default=DEFAULT_NEW_PASSPHRASE_ENV,
        help=(
            "environment variable holding the new passphrase "
            f"(default: {DEFAULT_NEW_PASSPHRASE_ENV})"
        ),
    )
    p_rot.add_argument(
        "--new-passphrase-file",
        default=None,
        help="path to a file containing the new passphrase",
    )
    p_rot.add_argument(
        "--iterations",
        type=int,
        default=DEFAULT_ITERATIONS,
        help=f"PBKDF2-HMAC-SHA256 iteration count for new envelope (default: {DEFAULT_ITERATIONS})",
    )
    _add_json_arg(p_rot)

    return parser


def _emit(payload: dict[str, Any], *, as_json: bool, stream: Any = None) -> None:
    target = stream if stream is not None else sys.stdout
    if as_json:
        print(json.dumps(payload, sort_keys=True), file=target)
        return

    if payload.get("ok"):
        op = payload.get("operation", "")
        if op == "encrypt":
            print(
                f"Encrypted {payload['input']} -> {payload['output']} "
                f"({payload['plaintext_bytes']} bytes, {payload['iterations']} iterations)",
                file=target,
            )
        elif op == "decrypt":
            print(
                f"Decrypted {payload['input']} -> {payload['output']} "
                f"({payload['plaintext_bytes']} bytes)",
                file=target,
            )
        elif op == "verify":
            print(
                f"Verified {payload['path']} "
                f"(format={payload['magic']}, iterations={payload['iterations']}, "
                f"ciphertext={payload['ciphertext_bytes']} bytes)",
                file=target,
            )
        elif op == "rotate":
            print(
                f"Rotated key {payload['input']} -> {payload['output']} "
                f"({payload['plaintext_bytes']} bytes, {payload['iterations']} iterations)",
                file=target,
            )
        else:
            print(json.dumps(payload, sort_keys=True), file=target)
    else:
        print(f"Error: {payload.get('error', 'unknown error')}", file=target)


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    as_json = bool(getattr(args, "json", False))

    try:
        if args.command == "encrypt":
            passphrase = _read_passphrase(
                env_name=args.passphrase_env,
                file_path=args.passphrase_file,
            )
            result = encrypt_file(
                args.input,
                args.output,
                passphrase,
                iterations=args.iterations,
            )
        elif args.command == "decrypt":
            passphrase = _read_passphrase(
                env_name=args.passphrase_env,
                file_path=args.passphrase_file,
            )
            result = decrypt_file(args.input, args.output, passphrase)
        elif args.command == "verify":
            passphrase = _read_passphrase(
                env_name=args.passphrase_env,
                file_path=args.passphrase_file,
            )
            result = verify_file(args.input, passphrase)
        elif args.command == "rotate":
            old_passphrase = _read_passphrase(
                env_name=args.old_passphrase_env,
                file_path=args.old_passphrase_file,
                label="old passphrase",
            )
            new_passphrase = _read_passphrase(
                env_name=args.new_passphrase_env,
                file_path=args.new_passphrase_file,
                label="new passphrase",
            )
            result = rotate_key(
                args.input,
                args.output,
                old_passphrase,
                new_passphrase,
                iterations=args.iterations,
            )
        else:  # pragma: no cover
            parser.error(f"Unknown command: {args.command}")
            return EXIT_ERROR

        _emit(result, as_json=as_json)
        return EXIT_OK

    except (AuthenticationError, EnvelopeFormatError) as exc:
        payload: dict[str, Any] = {
            "ok": False,
            "operation": args.command,
            "error_type": type(exc).__name__,
            "error": str(exc),
        }
        if args.command == "verify":
            payload["valid"] = False
        _emit(payload, as_json=as_json, stream=sys.stdout if as_json else sys.stderr)
        return EXIT_AUTH_FAILURE

    except (OSError, ValueError) as exc:
        payload = {
            "ok": False,
            "operation": args.command,
            "error_type": type(exc).__name__,
            "error": str(exc),
        }
        _emit(payload, as_json=as_json, stream=sys.stdout if as_json else sys.stderr)
        return EXIT_ERROR


if __name__ == "__main__":
    raise SystemExit(main())
