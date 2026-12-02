"""Unit tests for SplitArchiveStaging disk-bounded lifecycle and cleanup guarantees."""

from __future__ import annotations

import shutil
import zipfile
from pathlib import Path

import pytest

from symx.directory_archive import (
    DirectoryArchiveError,
    SplitArchiveStaging,
)


class _ZipArchiver:
    """Fast in-process archiver matching ZstdTarArchiver's path & removal contract."""

    def __init__(
        self,
        *,
        fail_compress_on: str | None = None,
        leave_partial_archive_on_fail: bool = False,
        wrong_archive_path_on: str | None = None,
        fail_decompress_on: str | None = None,
    ) -> None:
        self.fail_compress_on = fail_compress_on
        self.leave_partial_archive_on_fail = leave_partial_archive_on_fail
        self.wrong_archive_path_on = wrong_archive_path_on
        self.fail_decompress_on = fail_decompress_on
        self.events: list[tuple[str, Path]] = []

    def compress(self, directory: Path) -> Path:
        self.events.append(("compress", directory))
        archive = directory.parent / f"{directory.name}.tar.zst"

        if directory.name == self.fail_compress_on:
            if self.leave_partial_archive_on_fail:
                archive.write_bytes(b"partial")

            raise DirectoryArchiveError(f"compress failed for {directory.name}")

        if directory.name == self.wrong_archive_path_on:
            wrong = directory.parent / f"{directory.name}.unexpected.tar.zst"
            wrong.write_bytes(b"wrong")
            shutil.rmtree(directory)

            return wrong

        with zipfile.ZipFile(archive, "w") as zipped:
            for item in directory.rglob("*"):
                if item.is_file():
                    zipped.write(item, item.relative_to(directory))

        shutil.rmtree(directory)

        return archive

    def decompress(self, archive_path: Path, target_dir: Path) -> None:
        self.events.append(("decompress", archive_path))
        if target_dir.name == self.fail_decompress_on:
            raise DirectoryArchiveError(f"decompress failed for {target_dir.name}")

        target_dir.mkdir(parents=True, exist_ok=True)

        with zipfile.ZipFile(archive_path) as zipped:
            zipped.extractall(target_dir)


def _make_split_dir(root: Path, name: str, payload: str) -> Path:
    split_dir = root / name
    split_dir.mkdir(parents=True)
    (split_dir / "lib.dylib").write_text(payload)

    return split_dir


def test_iter_restored_processes_and_deletes_one_split_at_a_time(tmp_path: Path) -> None:
    archiver = _ZipArchiver()
    first = _make_split_dir(tmp_path, "arm64e", "first")
    second = _make_split_dir(tmp_path, "x86_64", "second")

    seen: list[tuple[str, bool, bool]] = []
    with SplitArchiveStaging(archiver=archiver) as staging:
        entry1 = staging.stage(first)
        entry2 = staging.stage(second)

        assert len(staging) == 2
        assert not first.exists()
        assert not second.exists()
        assert entry1.archive_path.is_file()
        assert entry2.archive_path.is_file()

        for restored in staging.iter_restored():
            seen.append((restored.name, first.exists(), second.exists()))
            assert (restored / "lib.dylib").is_file()

    # Only one restored directory exists on disk at any point in the loop.
    assert seen == [
        ("arm64e", True, False),
        ("x86_64", False, True),
    ]
    assert not first.exists()
    assert not second.exists()
    assert not entry1.archive_path.exists()
    assert not entry2.archive_path.exists()


def test_restore_all_restores_every_archive_and_cleans_up_on_exit(tmp_path: Path) -> None:
    archiver = _ZipArchiver()
    first = _make_split_dir(tmp_path, "arm64e", "first")
    second = _make_split_dir(tmp_path, "x86_64h", "second")

    with SplitArchiveStaging(archiver=archiver) as staging:
        entry1 = staging.stage(first)
        entry2 = staging.stage(second)
        restored = staging.restore_all()

        assert restored == [first, second]
        assert (first / "lib.dylib").read_text() == "first"
        assert (second / "lib.dylib").read_text() == "second"
        assert not entry1.archive_path.exists()
        assert not entry2.archive_path.exists()

    assert not first.exists()
    assert not second.exists()


def test_exit_cleans_staged_archives_and_partial_dirs_after_failure(tmp_path: Path) -> None:
    archiver = _ZipArchiver(fail_compress_on="second", leave_partial_archive_on_fail=True)
    first = _make_split_dir(tmp_path, "first", "one")
    second = _make_split_dir(tmp_path, "second", "two")

    with pytest.raises(DirectoryArchiveError, match="compress failed for second"):
        with SplitArchiveStaging(archiver=archiver) as staging:
            staging.stage(first)
            staging.stage(second)

    assert list(tmp_path.iterdir()) == []


def test_exit_cleans_tracked_dir_even_if_split_fails_before_stage(tmp_path: Path) -> None:
    partial = _make_split_dir(tmp_path, "partial", "incomplete")

    with pytest.raises(RuntimeError, match="split crashed"):
        with SplitArchiveStaging(archiver=_ZipArchiver()) as staging:
            staging.track_dir(partial)
            raise RuntimeError("split crashed")

    assert not partial.exists()


def test_unexpected_archive_path_raises_and_cleans_up_both_paths(tmp_path: Path) -> None:
    archiver = _ZipArchiver(wrong_archive_path_on="first")
    first = _make_split_dir(tmp_path, "first", "one")

    with pytest.raises(DirectoryArchiveError, match="Unexpected split archive path"):
        with SplitArchiveStaging(archiver=archiver) as staging:
            staging.stage(first)

    assert list(tmp_path.iterdir()) == []


def test_iter_restored_failure_cleans_current_split_and_remaining_archives(tmp_path: Path) -> None:
    archiver = _ZipArchiver()
    first = _make_split_dir(tmp_path, "first", "one")
    second = _make_split_dir(tmp_path, "second", "two")

    with pytest.raises(RuntimeError, match="symsort failed"):
        with SplitArchiveStaging(archiver=archiver) as staging:
            staging.stage(first)
            staging.stage(second)
            for _ in staging.iter_restored():
                raise RuntimeError("symsort failed")

    assert list(tmp_path.iterdir()) == []


def test_retain_on_preserves_staged_files_for_matching_exception(tmp_path: Path) -> None:
    class _RetainError(Exception):
        pass

    archiver = _ZipArchiver()
    first = _make_split_dir(tmp_path, "first", "one")
    unarchived = _make_split_dir(tmp_path, "second", "two")

    with pytest.raises(_RetainError):
        with SplitArchiveStaging(archiver=archiver, retain_on=(_RetainError,)) as staging:
            entry = staging.stage(first)
            staging.track_dir(unarchived)
            raise _RetainError("mount cleanup unresolved")

    assert entry.archive_path.is_file()
    assert unarchived.is_dir()


def test_cleanup_error_raises_on_normal_exit_but_does_not_mask_primary_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    archiver = _ZipArchiver()
    first = _make_split_dir(tmp_path, "first", "one")
    reported: list[DirectoryArchiveError] = []

    def fail_rmdir(path: Path) -> None:
        raise OSError("busy")

    monkeypatch.setattr("symx.directory_archive.rmdir_if_exists", fail_rmdir)

    with pytest.raises(DirectoryArchiveError, match="Could not clean split intermediates: busy"):
        with SplitArchiveStaging(archiver=archiver) as staging:
            staging.track_dir(first)

    with pytest.raises(ValueError, match="primary failure"):
        with SplitArchiveStaging(archiver=archiver, on_cleanup_error=reported.append) as staging:
            staging.track_dir(first)
            raise ValueError("primary failure")

    assert len(reported) == 1
    assert "busy" in str(reported[0])
