"""Self-contained tests for core.disk_guard."""

from __future__ import annotations

from collections import namedtuple
import os
from pathlib import Path

import pytest

from core.disk_guard import DiskGuard, DiskGuardConfig, DiskUsageReport

_Usage = namedtuple("_Usage", ["total", "used", "free"])


def _write_sized_file(path: Path, size: int, mtime: float) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)
    os.utime(path, (mtime, mtime))
    return path


class TestDiskGuardConfig:
    def test_defaults_are_valid(self) -> None:
        cfg = DiskGuardConfig()
        assert cfg.warn_percent == 80.0
        assert cfg.critical_percent == 90.0
        assert cfg.target_percent == 75.0
        assert cfg.min_age_seconds == 300.0
        assert cfg.protected_names == (".gitkeep", "README.md")

    def test_custom_valid_config_and_sequence_normalization(self) -> None:
        cfg = DiskGuardConfig(
            warn_percent=70.0,
            critical_percent=85.0,
            target_percent=70.0,
            min_age_seconds=0.0,
            protected_names=["keep.bin", "manifest.json"],
        )
        assert cfg.protected_names == ("keep.bin", "manifest.json")

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"target_percent": 0.0, "warn_percent": 80.0, "critical_percent": 90.0},
            {"target_percent": -5.0, "warn_percent": 80.0, "critical_percent": 90.0},
            {"target_percent": 85.0, "warn_percent": 80.0, "critical_percent": 90.0},
            {"target_percent": 75.0, "warn_percent": 90.0, "critical_percent": 90.0},
            {"target_percent": 75.0, "warn_percent": 95.0, "critical_percent": 90.0},
            {"target_percent": 75.0, "warn_percent": 80.0, "critical_percent": 100.1},
            {"target_percent": float("nan"), "warn_percent": 80.0, "critical_percent": 90.0},
            {"min_age_seconds": -1.0},
            {"min_age_seconds": float("inf")},
            {"min_age_seconds": float("nan")},
        ],
    )
    def test_invalid_thresholds_or_age_raise_value_error(self, kwargs: dict) -> None:
        with pytest.raises(ValueError):
            DiskGuardConfig(**kwargs)

    def test_string_protected_names_raises_type_error(self) -> None:
        with pytest.raises(TypeError):
            DiskGuardConfig(protected_names=".gitkeep")  # type: ignore[arg-type]


class TestCheckUsage:
    @pytest.mark.parametrize(
        ("used", "expected_status"),
        [
            (0, "ok"),
            (799, "ok"),
            (800, "warning"),
            (899, "warning"),
            (900, "critical"),
            (1000, "critical"),
        ],
    )
    def test_status_classification_with_injected_usage_fn(
        self, tmp_path: Path, used: int, expected_status: str
    ) -> None:
        total = 1000
        free = total - used
        guard = DiskGuard(
            tmp_path,
            usage_fn=lambda _p: _Usage(total=total, used=used, free=free),
        )
        report = guard.check_usage()
        assert isinstance(report, DiskUsageReport)
        assert report.path == str(tmp_path)
        assert report.total_bytes == total
        assert report.used_bytes == used
        assert report.free_bytes == free
        assert report.used_percent == pytest.approx((used / total) * 100.0)
        assert report.status == expected_status
        assert report.to_dict() == {
            "path": str(tmp_path),
            "total_bytes": total,
            "used_bytes": used,
            "free_bytes": free,
            "used_percent": report.used_percent,
            "status": expected_status,
        }

    def test_accepts_plain_tuple_and_handles_zero_total(self, tmp_path: Path) -> None:
        guard = DiskGuard(tmp_path, usage_fn=lambda _p: (0, 0, 0))
        report = guard.check_usage()
        assert report.used_percent == 0.0
        assert report.status == "ok"


class TestReclaimSpace:
    def test_deletes_oldest_first_until_bytes_needed_met(self, tmp_path: Path) -> None:
        now = 10_000.0
        cleanup = tmp_path / "clips"
        oldest = _write_sized_file(cleanup / "a_old.mp4", 400, now - 3000)
        middle = _write_sized_file(cleanup / "b_mid.mp4", 400, now - 2000)
        newest = _write_sized_file(cleanup / "c_new.mp4", 400, now - 1000)

        guard = DiskGuard(
            tmp_path,
            cleanup_dirs=[cleanup],
            config=DiskGuardConfig(min_age_seconds=300.0),
            now_fn=lambda: now,
        )

        result = guard.reclaim_space(bytes_needed=600, dry_run=False)
        assert result == {
            "dry_run": False,
            "deleted_files": [str(oldest), str(middle)],
            "bytes_reclaimed": 800,
            "skipped_count": 0,
        }
        assert not oldest.exists()
        assert not middle.exists()
        assert newest.exists()

    def test_dry_run_is_non_destructive(self, tmp_path: Path) -> None:
        now = 10_000.0
        cleanup = tmp_path / "clips"
        f1 = _write_sized_file(cleanup / "old1.mp4", 500, now - 2000)
        f2 = _write_sized_file(cleanup / "old2.mp4", 500, now - 1000)

        guard = DiskGuard(tmp_path, cleanup_dirs=[cleanup], now_fn=lambda: now)
        result = guard.reclaim_space(bytes_needed=400, dry_run=True)

        assert result["dry_run"] is True
        assert result["deleted_files"] == [str(f1)]
        assert result["bytes_reclaimed"] == 500
        assert result["skipped_count"] == 0
        assert f1.exists()
        assert f2.exists()

    def test_min_age_seconds_protects_recent_files(self, tmp_path: Path) -> None:
        now = 10_000.0
        cleanup = tmp_path / "snapshots"
        old_file = _write_sized_file(cleanup / "old.jpg", 300, now - 301)
        young_file = _write_sized_file(cleanup / "young.jpg", 300, now - 120)

        guard = DiskGuard(
            tmp_path,
            cleanup_dirs=[cleanup],
            config=DiskGuardConfig(min_age_seconds=300.0),
            now_fn=lambda: now,
        )
        result = guard.reclaim_space(bytes_needed=1000)

        assert result["deleted_files"] == [str(old_file)]
        assert result["bytes_reclaimed"] == 300
        assert result["skipped_count"] == 1
        assert not old_file.exists()
        assert young_file.exists()

    def test_protected_names_and_symlinks_are_never_deleted(self, tmp_path: Path) -> None:
        now = 10_000.0
        cleanup = tmp_path / "output"
        outside_dir = tmp_path / "outside"
        outside_file = _write_sized_file(outside_dir / "important.dat", 500, now - 5000)
        outside_sub_file = _write_sized_file(
            outside_dir / "nested" / "secret.dat", 500, now - 5000
        )

        gitkeep = _write_sized_file(cleanup / ".gitkeep", 10, now - 5000)
        readme = _write_sized_file(cleanup / "README.md", 100, now - 5000)
        deletable = _write_sized_file(cleanup / "nested" / "old.log", 250, now - 4000)

        file_link = cleanup / "link_to_outside.dat"
        os.symlink(outside_file, file_link)

        dir_link = cleanup / "link_to_outside_dir"
        os.symlink(outside_dir / "nested", dir_link)

        guard = DiskGuard(
            tmp_path,
            cleanup_dirs=[cleanup, tmp_path / "does_not_exist"],
            config=DiskGuardConfig(min_age_seconds=60.0),
            now_fn=lambda: now,
        )
        result = guard.reclaim_space(bytes_needed=5000)

        assert result["deleted_files"] == [str(deletable)]
        assert result["bytes_reclaimed"] == 250
        # .gitkeep, README.md, file_link, dir_link -> 4 skipped
        assert result["skipped_count"] == 4
        assert gitkeep.exists()
        assert readme.exists()
        assert file_link.is_symlink()
        assert dir_link.is_symlink()
        assert outside_file.exists()
        assert outside_sub_file.exists()
        assert not deletable.exists()

    def test_default_bytes_needed_targets_target_percent(self, tmp_path: Path) -> None:
        now = 10_000.0
        cleanup = tmp_path / "logs"
        f1 = _write_sized_file(cleanup / "1.log", 60, now - 3000)
        f2 = _write_sized_file(cleanup / "2.log", 60, now - 2000)
        f3 = _write_sized_file(cleanup / "3.log", 60, now - 1000)

        # total=1000, used=850 (85%), target=75% (750) -> bytes_needed=100
        guard = DiskGuard(
            tmp_path,
            cleanup_dirs=[cleanup],
            usage_fn=lambda _p: _Usage(total=1000, used=850, free=150),
            now_fn=lambda: now,
        )
        result = guard.reclaim_space()
        assert result["deleted_files"] == [str(f1), str(f2)]
        assert result["bytes_reclaimed"] == 120
        assert f3.exists()


class TestEnforce:
    def test_enforce_no_op_when_usage_ok(self, tmp_path: Path) -> None:
        now = 10_000.0
        cleanup = tmp_path / "clips"
        old_file = _write_sized_file(cleanup / "old.mp4", 500, now - 5000)

        guard = DiskGuard(
            tmp_path,
            cleanup_dirs=[cleanup],
            usage_fn=lambda _p: _Usage(total=1000, used=700, free=300),
            now_fn=lambda: now,
        )
        outcome = guard.enforce()

        assert outcome["triggered"] is False
        assert outcome["dry_run"] is False
        assert outcome["before"]["status"] == "ok"
        assert outcome["after"]["status"] == "ok"
        assert outcome["reclaim"]["deleted_files"] == []
        assert outcome["reclaim"]["bytes_reclaimed"] == 0
        assert old_file.exists()

    def test_enforce_reclaims_when_warning_or_critical(self, tmp_path: Path) -> None:
        now = 10_000.0
        cleanup = tmp_path / "clips"
        f1 = _write_sized_file(cleanup / "1.mp4", 100, now - 4000)
        f2 = _write_sized_file(cleanup / "2.mp4", 100, now - 3000)
        f3 = _write_sized_file(cleanup / "3.mp4", 100, now - 2000)

        # Dynamic usage_fn reflecting current file bytes plus 680 base bytes on a 1000-byte disk:
        # Initially 680 + 300 = 980 (98% -> critical); target 75% = 750 -> needs 230 bytes -> deletes all 3 (300 bytes)
        def dynamic_usage(_path: str | os.PathLike[str]) -> _Usage:
            file_bytes = sum(p.stat().st_size for p in cleanup.glob("*.mp4"))
            used = 680 + file_bytes
            return _Usage(total=1000, used=used, free=1000 - used)

        guard = DiskGuard(
            tmp_path,
            cleanup_dirs=[cleanup],
            usage_fn=dynamic_usage,
            now_fn=lambda: now,
        )
        outcome = guard.enforce(dry_run=False)

        assert outcome["triggered"] is True
        assert outcome["dry_run"] is False
        assert outcome["before"]["status"] == "critical"
        assert outcome["before"]["used_bytes"] == 980
        assert outcome["reclaim"]["deleted_files"] == [str(f1), str(f2), str(f3)]
        assert outcome["reclaim"]["bytes_reclaimed"] == 300
        assert outcome["after"]["status"] == "ok"
        assert outcome["after"]["used_bytes"] == 680

    def test_enforce_dry_run_triggers_without_deleting(self, tmp_path: Path) -> None:
        now = 10_000.0
        cleanup = tmp_path / "clips"
        f1 = _write_sized_file(cleanup / "1.mp4", 100, now - 4000)

        guard = DiskGuard(
            tmp_path,
            cleanup_dirs=[cleanup],
            usage_fn=lambda _p: _Usage(total=1000, used=820, free=180),
            now_fn=lambda: now,
        )
        outcome = guard.enforce(dry_run=True)

        assert outcome["triggered"] is True
        assert outcome["dry_run"] is True
        assert outcome["before"]["status"] == "warning"
        assert outcome["reclaim"]["dry_run"] is True
        assert outcome["reclaim"]["deleted_files"] == [str(f1)]
        assert outcome["reclaim"]["bytes_reclaimed"] == 100
        assert f1.exists()
