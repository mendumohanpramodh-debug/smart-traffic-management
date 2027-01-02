"""Download the YOLO weights used by the detector, with integrity checks.

    python scripts/download_models.py --model yolo11m
    python scripts/download_models.py --model all
    python scripts/download_models.py --check

Weights are intentionally *not* committed to git.  Every file is verified
against a pinned SHA-256 digest, so a government deployment can mirror the
artifacts internally and prove that the deployed file is the reviewed one.
"""

from __future__ import annotations

import argparse
import hashlib
import sys
import tempfile
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core.config import load_config, project_path, resolve_model_path  # noqa: E402

MODELS = {
    "yolo11n": {
        "url": "https://github.com/ultralytics/assets/releases/download/v8.3.0/yolo11n.pt",
        "sha256": "0ebbc80d4a7680d14987a577cd21342b65ecfd94632bd9a8da63ae6417644ee1",
        "size": 5613764,
    },
    "yolo11m": {
        "url": "https://github.com/ultralytics/assets/releases/download/v8.3.0/yolo11m.pt",
        "sha256": "d5ffc1a674953a08e11a8d21e022781b1b23a19b730afc309290bd9fb5305b95",
        "size": 40684120,
    },
}


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def verify(path: Path, expected: dict) -> bool:
    return (
        path.exists()
        and path.stat().st_size == expected["size"]
        and sha256(path) == expected["sha256"]
    )


def download(name: str, expected: dict, target_dir: Path) -> Path:
    destination = target_dir / f"{name}.pt"
    if verify(destination, expected):
        print(f"{name}: already present and verified")
        return destination

    target_dir.mkdir(parents=True, exist_ok=True)
    print(f"{name}: downloading {expected['url']}")
    with tempfile.NamedTemporaryFile(
        dir=target_dir, suffix=".part", delete=False
    ) as temp:
        temp_path = Path(temp.name)
        with urllib.request.urlopen(expected["url"], timeout=60) as response:
            total = int(response.headers.get("Content-Length") or expected["size"])
            read = 0
            while True:
                chunk = response.read(1024 * 1024)
                if not chunk:
                    break
                temp.write(chunk)
                read += len(chunk)
                percent = read * 100 // max(total, 1)
                print(
                    f"\r  {read / 1_048_576:5.1f} / {total / 1_048_576:5.1f} MB ({percent:3d}%)",
                    end="",
                )
    print()

    if not verify(temp_path, expected):
        temp_path.unlink(missing_ok=True)
        raise SystemExit(
            f"{name}: checksum/size mismatch; refusing to install the file"
        )
    temp_path.replace(destination)
    print(f"{name}: installed {destination}")
    return destination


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


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", choices=[*MODELS, "all"], default="all")
    parser.add_argument(
        "--check", action="store_true", help="verify installed weights and exit"
    )
    parser.add_argument("--dir", default="models", help="destination directory")
    args = parser.parse_args()

    if args.check:
        raise SystemExit(check())

    target_dir = project_path(args.dir)
    names = list(MODELS) if args.model == "all" else [args.model]
    for name in names:
        download(name, MODELS[name], target_dir)


if __name__ == "__main__":
    main()
