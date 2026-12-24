"""Download the YOLO weights used by the detector, with integrity checks.

    python scripts/download_models.py --model yolo11m
    python scripts/download_models.py --model all
    python scripts/download_models.py --check
    python scripts/download_models.py --list [--json]
    python scripts/download_models.py --verify-only [--model yolo11n]

Weights are intentionally *not* committed to git.  Every file is verified
against a pinned SHA-256 digest, so a government deployment can mirror the
artifacts internally and prove that the deployed file is the reviewed one.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import tempfile
import time
import urllib.error
import urllib.request
from collections.abc import Sequence
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.config import load_config, project_path, resolve_model_path  # noqa: E402

DEFAULT_RETRIES = 3
DEFAULT_TIMEOUT = 60.0
DEFAULT_BACKOFF_BASE = 1.0
RETRYABLE_HTTP_CODES = frozenset({408, 429, 500, 502, 503, 504})

MODELS = {
    "yolo11n": {
        "filename": "yolo11n.pt",
        "url": "https://github.com/ultralytics/assets/releases/download/v8.3.0/yolo11n.pt",
        "sha256": "0ebbc80d4a7680d14987a577cd21342b65ecfd94632bd9a8da63ae6417644ee1",
        "size": 5613764,
    },
    "yolo11m": {
        "filename": "yolo11m.pt",
        "url": "https://github.com/ultralytics/assets/releases/download/v8.3.0/yolo11m.pt",
        "sha256": "d5ffc1a674953a08e11a8d21e022781b1b23a19b730afc309290bd9fb5305b95",
        "size": 40684120,
    },
}


def model_filename(name: str, expected: dict) -> str:
    return expected.get("filename", f"{name}.pt")


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def verify(path: Path, expected: dict) -> bool:
    return path.is_file() and path.stat().st_size == expected["size"] and sha256(path) == expected["sha256"]


def _is_retryable_error(exc: BaseException) -> bool:
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code in RETRYABLE_HTTP_CODES
    return isinstance(exc, (urllib.error.URLError, TimeoutError, ConnectionError))


def _download_to_part(name: str, expected: dict, target_dir: Path, timeout: float) -> Path:
    temp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=target_dir,
            prefix=f".{name}-",
            suffix=".part",
            delete=False,
        ) as temp:
            temp_path = Path(temp.name)
            with urllib.request.urlopen(expected["url"], timeout=timeout) as response:
                total = int(response.headers.get("Content-Length") or expected["size"])
                read = 0
                while True:
                    chunk = response.read(1024 * 1024)
                    if not chunk:
                        break
                    temp.write(chunk)
                    read += len(chunk)
                    percent = read * 100 // max(total, 1)
                    print(f"\r  {read / 1_048_576:5.1f} / {total / 1_048_576:5.1f} MB ({percent:3d}%)", end="")
        print()
        return temp_path
    except BaseException:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)
        raise


def download(
    name: str,
    expected: dict,
    target_dir: Path,
    *,
    retries: int = DEFAULT_RETRIES,
    timeout: float = DEFAULT_TIMEOUT,
    backoff_base: float = DEFAULT_BACKOFF_BASE,
) -> Path:
    destination = target_dir / model_filename(name, expected)
    if verify(destination, expected):
        print(f"{name}: already present and verified")
        return destination

    target_dir.mkdir(parents=True, exist_ok=True)
    max_attempts = retries + 1
    temp_path: Path | None = None

    for attempt in range(1, max_attempts + 1):
        if attempt == 1:
            print(f"{name}: downloading {expected['url']}")
        else:
            print(f"{name}: retry {attempt - 1}/{retries} downloading {expected['url']}")
        try:
            temp_path = _download_to_part(name, expected, target_dir, timeout)
            break
        except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
            if not _is_retryable_error(exc) or attempt >= max_attempts:
                raise SystemExit(
                    f"{name}: failed to download after {attempt} attempt(s): {exc}"
                ) from exc
            delay = backoff_base * (2 ** (attempt - 1))
            print(
                f"{name}: transient download error ({exc}); retrying in {delay:.1f}s...",
                file=sys.stderr,
            )
            time.sleep(delay)

    assert temp_path is not None
    try:
        if not verify(temp_path, expected):
            temp_path.unlink(missing_ok=True)
            raise SystemExit(f"{name}: checksum/size mismatch; refusing to install the file")
        os.replace(temp_path, destination)
    except BaseException:
        temp_path.unlink(missing_ok=True)
        raise

    print(f"{name}: installed {destination}")
    return destination


def list_models(as_json: bool = False) -> int:
    entries = [
        {
            "model": name,
            "filename": model_filename(name, meta),
            "sha256": meta["sha256"],
            "size": meta["size"],
            "url": meta["url"],
        }
        for name, meta in MODELS.items()
    ]
    if as_json:
        print(json.dumps(entries, indent=2))
    else:
        for entry in entries:
            print(
                f"{entry['model']}  {entry['filename']}  "
                f"{entry['size']} bytes  sha256:{entry['sha256']}"
            )
    return 0


def verify_models(names: Sequence[str], target_dir: Path, as_json: bool = False) -> int:
    results = []
    all_ok = True
    for name in names:
        expected = MODELS[name]
        filename = model_filename(name, expected)
        destination = target_dir / filename
        if not destination.is_file():
            status = "missing"
            actual_sha256 = None
            all_ok = False
        elif verify(destination, expected):
            status = "ok"
            actual_sha256 = expected["sha256"]
        else:
            status = "corrupt"
            actual_sha256 = sha256(destination)
            all_ok = False

        results.append(
            {
                "model": name,
                "filename": filename,
                "path": str(destination),
                "status": status,
                "expected_sha256": expected["sha256"],
                "actual_sha256": actual_sha256,
            }
        )

    if as_json:
        print(json.dumps(results, indent=2))
    else:
        for result in results:
            if result["status"] == "ok":
                print(f"{result['model']}: ok ({result['path']})")
            elif result["status"] == "missing":
                print(f"{result['model']}: missing ({result['path']})", file=sys.stderr)
            else:
                print(
                    f"{result['model']}: checksum/size mismatch ({result['path']})",
                    file=sys.stderr,
                )
    return 0 if all_ok else 1


def check() -> int:
    config = load_config()
    resolved = resolve_model_path(config)
    if resolved is None:
        print("no detector weights found.", file=sys.stderr)
        print("run: python scripts/download_models.py --model yolo11m", file=sys.stderr)
        return 1
    expected = MODELS.get(resolved.stem)
    if expected and not verify(resolved, expected):
        print(f"{resolved} does not match the pinned digest", file=sys.stderr)
        return 1
    print(f"detector ready: {resolved} ({resolved.stat().st_size / 1_048_576:.1f} MB)")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", choices=[*MODELS, "all"], default="all")
    parser.add_argument("--dir", default="models", help="destination directory")
    parser.add_argument(
        "--retries",
        type=int,
        default=DEFAULT_RETRIES,
        help=f"number of retries on transient network errors (default: {DEFAULT_RETRIES})",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_TIMEOUT,
        help=f"network timeout in seconds (default: {int(DEFAULT_TIMEOUT)})",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="output in JSON format (with --list or --verify-only)",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="verify installed weights and exit")
    mode.add_argument(
        "--list",
        action="store_true",
        help="list supported models, filenames, and pinned SHA-256 digests",
    )
    mode.add_argument(
        "--verify-only",
        action="store_true",
        help="verify local model files against pinned SHA-256 digests without downloading",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.retries < 0:
        parser.error("--retries must be >= 0")
    if args.timeout <= 0:
        parser.error("--timeout must be > 0")

    if args.list:
        return list_models(as_json=args.as_json)

    if args.check:
        return check()

    target_dir = project_path(args.dir)
    names = list(MODELS) if args.model == "all" else [args.model]

    if args.verify_only:
        return verify_models(names, target_dir, as_json=args.as_json)

    for name in names:
        download(name, MODELS[name], target_dir, retries=args.retries, timeout=args.timeout)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
