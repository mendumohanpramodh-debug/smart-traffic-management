"""Stdlib-only disk-space guard and auto-cleanup policy engine for edge nodes."""

from __future__ import annotations

from dataclasses import asdict, dataclass
import os
from pathlib import Path
import shutil
import stat
import threading
import time
from typing import Any, Callable, Iterable


@dataclass(frozen=True)
class DiskUsageReport:
    """Snapshot of filesystem usage and threshold classification."""

    path: str
    total_bytes: int
    used_bytes: int
    free_bytes: int
    used_percent: float
    status: str  # "ok" | "warning" | "critical"

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation."""
        return asdict(self)


@dataclass(frozen=True)
class DiskGuardConfig:
    """Policy thresholds and safety rules for disk-space reclamation."""

    warn_percent: float = 80.0
    critical_percent: float = 90.0
    target_percent: float = 75.0
    min_age_seconds: float = 300.0
    protected_names: tuple[str, ...] = (".gitkeep", "README.md")

    def __post_init__(self) -> None:
        if not (
            0.0 < self.target_percent <= self.warn_percent < self.critical_percent <= 100.0
        ):
            raise ValueError(
                "Thresholds must satisfy "
                "0 < target_percent <= warn_percent < critical_percent <= 100 "
                f"(got target={self.target_percent}, warn={self.warn_percent}, "
                f"critical={self.critical_percent})"
            )

        if not (0.0 <= self.min_age_seconds < float("inf")):
            raise ValueError(
                f"min_age_seconds must be a finite number >= 0 (got {self.min_age_seconds})"
            )

        if isinstance(self.protected_names, (str, bytes)):
            raise TypeError("protected_names must be a sequence of filenames, not a string")

        if not isinstance(self.protected_names, tuple):
            object.__setattr__(
                self,
                "protected_names",
                tuple(str(name) for name in self.protected_names),
            )


class DiskGuard:
    """Monitors disk utilization on a watched path and reclaims space safely."""

    def __init__(
        self,
        watch_path: str | os.PathLike[str],
        cleanup_dirs: Iterable[str | os.PathLike[str]] = (),
        config: DiskGuardConfig | None = None,
        *,
        usage_fn: Callable[[str | os.PathLike[str]], Any] = shutil.disk_usage,
        now_fn: Callable[[], float] = time.time,
    ) -> None:
        self._watch_path = Path(watch_path)
        self._cleanup_dirs: tuple[Path, ...] = tuple(Path(d) for d in cleanup_dirs)
        self._config = config if config is not None else DiskGuardConfig()
        self._usage_fn = usage_fn
        self._now_fn = now_fn
        self._lock = threading.RLock()

    @property
    def watch_path(self) -> Path:
        """Filesystem path monitored for disk usage."""
        return self._watch_path

    @property
    def cleanup_dirs(self) -> tuple[Path, ...]:
        """Directories eligible for automated space reclamation."""
        return self._cleanup_dirs

    @property
    def config(self) -> DiskGuardConfig:
        """Active disk-guard policy configuration."""
        return self._config

    def check_usage(self) -> DiskUsageReport:
        """Inspect current disk usage on ``watch_path`` and classify status."""
        with self._lock:
            usage = self._usage_fn(str(self._watch_path))
            if hasattr(usage, "total") and hasattr(usage, "used") and hasattr(usage, "free"):
                total_bytes = int(usage.total)
                used_bytes = int(usage.used)
                free_bytes = int(usage.free)
            else:
                total_raw, used_raw, free_raw = usage
                total_bytes = int(total_raw)
                used_bytes = int(used_raw)
                free_bytes = int(free_raw)

            if total_bytes <= 0:
                used_percent = 0.0
            else:
                used_percent = (used_bytes / total_bytes) * 100.0

            if used_percent >= self._config.critical_percent:
                status = "critical"
            elif used_percent >= self._config.warn_percent:
                status = "warning"
            else:
                status = "ok"

            return DiskUsageReport(
                path=str(self._watch_path),
                total_bytes=total_bytes,
                used_bytes=used_bytes,
                free_bytes=free_bytes,
                used_percent=used_percent,
                status=status,
            )

    def _bytes_needed_for_target(self, report: DiskUsageReport) -> int:
        if report.total_bytes <= 0:
            return 0
        target_used = int(report.total_bytes * (self._config.target_percent / 100.0))
        return max(0, report.used_bytes - target_used)

    def reclaim_space(
        self,
        *,
        bytes_needed: int | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Reclaim disk space by deleting oldest eligible regular files first.

        Symlinks, non-regular files, files listed in ``config.protected_names``,
        and files newer than ``config.min_age_seconds`` are never deleted.
        """
        with self._lock:
            if bytes_needed is None:
                bytes_needed = self._bytes_needed_for_target(self.check_usage())

            if bytes_needed <= 0:
                return {
                    "dry_run": bool(dry_run),
                    "deleted_files": [],
                    "bytes_reclaimed": 0,
                    "skipped_count": 0,
                }

            now = float(self._now_fn())
            protected = set(self._config.protected_names)
            candidates: list[tuple[float, str, int]] = []
            seen_paths: set[str] = set()
            skipped_count = 0

            for directory in self._cleanup_dirs:
                dir_str = str(directory)
                try:
                    dir_stat = os.lstat(dir_str)
                except OSError:
                    continue

                if stat.S_ISLNK(dir_stat.st_mode) or not stat.S_ISDIR(dir_stat.st_mode):
                    skipped_count += 1
                    continue

                for root, dirnames, filenames in os.walk(dir_str, followlinks=False):
                    # Count symlinked subdirectories as skipped; os.walk will not descend into them.
                    for dirname in dirnames:
                        sub_path = os.path.join(root, dirname)
                        if os.path.islink(sub_path):
                            skipped_count += 1

                    for filename in filenames:
                        full_path = os.path.join(root, filename)
                        norm_path = os.path.abspath(full_path)
                        if norm_path in seen_paths:
                            continue
                        seen_paths.add(norm_path)

                        try:
                            st = os.lstat(full_path)
                        except OSError:
                            skipped_count += 1
                            continue

                        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                            skipped_count += 1
                            continue

                        if filename in protected:
                            skipped_count += 1
                            continue

                        age_seconds = now - st.st_mtime
                        if age_seconds < self._config.min_age_seconds:
                            skipped_count += 1
                            continue

                        candidates.append((st.st_mtime, full_path, st.st_size))

            candidates.sort(key=lambda item: (item[0], item[1]))

            deleted_files: list[str] = []
            bytes_reclaimed = 0

            for _mtime, full_path, size in candidates:
                if bytes_reclaimed >= bytes_needed:
                    break

                if dry_run:
                    deleted_files.append(full_path)
                    bytes_reclaimed += size
                    continue

                try:
                    os.unlink(full_path)
                except OSError:
                    skipped_count += 1
                    continue

                deleted_files.append(full_path)
                bytes_reclaimed += size

            return {
                "dry_run": bool(dry_run),
                "deleted_files": deleted_files,
                "bytes_reclaimed": bytes_reclaimed,
                "skipped_count": skipped_count,
            }

    def enforce(self, dry_run: bool = False) -> dict[str, Any]:
        """Check disk usage and reclaim space when usage reaches or exceeds ``warn_percent``."""
        with self._lock:
            before = self.check_usage()
            if before.used_percent >= self._config.warn_percent:
                bytes_needed = self._bytes_needed_for_target(before)
                reclaim = self.reclaim_space(bytes_needed=bytes_needed, dry_run=dry_run)
                after = self.check_usage()
                triggered = True
            else:
                reclaim = {
                    "dry_run": bool(dry_run),
                    "deleted_files": [],
                    "bytes_reclaimed": 0,
                    "skipped_count": 0,
                }
                after = before
                triggered = False

            return {
                "triggered": triggered,
                "dry_run": bool(dry_run),
                "before": before.to_dict(),
                "after": after.to_dict(),
                "reclaim": reclaim,
            }
