"""Compressed directory archives and disk-bounded split staging."""

from __future__ import annotations

import logging
import shutil
import subprocess
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from symx.fs import rmdir_if_exists

logger = logging.getLogger(__name__)


class DirectoryArchiveError(Exception):
    """Raised when a directory cannot be compressed, restored, or cleaned up."""


def compress_directory(directory: Path) -> Path:
    """Compress ``directory`` beside itself and remove it after success."""
    archive_path = directory.parent / f"{directory.name}.tar.zst"

    with subprocess.Popen(
        ["tar", "-cf", "-", "-C", str(directory.parent), directory.name],
        stdout=subprocess.PIPE,
    ) as tar_proc:
        with subprocess.Popen(
            ["zstd", "-", "-o", str(archive_path)],
            stdin=tar_proc.stdout,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        ) as zstd_proc:
            if tar_proc.stdout:
                tar_proc.stdout.close()
            _, stderr = zstd_proc.communicate()

            if zstd_proc.returncode != 0:
                error_msg = stderr.decode("utf-8") if stderr else "Unknown error"
                raise DirectoryArchiveError(f"zstd compression failed: {error_msg}")

    if tar_proc.returncode != 0:
        raise DirectoryArchiveError(f"tar archiving failed with return code {tar_proc.returncode}")

    shutil.rmtree(directory)
    return archive_path


def decompress_archive(archive_path: Path, target_dir: Path) -> None:
    """Restore an archive created by :func:`compress_directory`."""
    target_dir.parent.mkdir(parents=True, exist_ok=True)

    with subprocess.Popen(["zstd", "-d", str(archive_path), "-c"], stdout=subprocess.PIPE) as zstd_proc:
        with subprocess.Popen(
            ["tar", "-xf", "-", "-C", str(target_dir.parent)],
            stdin=zstd_proc.stdout,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        ) as tar_proc:
            if zstd_proc.stdout:
                zstd_proc.stdout.close()
            _, stderr = tar_proc.communicate()

            if tar_proc.returncode != 0:
                error_msg = stderr.decode("utf-8") if stderr else "Unknown error"
                raise DirectoryArchiveError(f"tar extraction failed: {error_msg}")

    if zstd_proc.returncode != 0:
        raise DirectoryArchiveError(f"zstd decompression failed with return code {zstd_proc.returncode}")


class DirectoryArchiver(Protocol):
    """Compression and restoration backend for :class:`SplitArchiveStaging`."""

    def compress(self, directory: Path) -> Path: ...

    def decompress(self, archive_path: Path, target_dir: Path) -> None: ...


class ZstdTarArchiver:
    """Default production archiver backed by ``tar`` piped through ``zstd``."""

    def compress(self, directory: Path) -> Path:
        return compress_directory(directory)

    def decompress(self, archive_path: Path, target_dir: Path) -> None:
        decompress_archive(archive_path, target_dir)


@dataclass(frozen=True)
class StagedSplitArchive:
    """One compressed split directory tracked by :class:`SplitArchiveStaging`."""

    archive_path: Path
    split_dir: Path


class SplitArchiveStaging:
    """Disk-bounded staging lifecycle for compressed DSC split directories.

    Tracks split directories registered via :meth:`track_dir` or :meth:`stage`
    alongside their compressed ``.tar.zst`` archives. Supports both one-at-a-time
    restoration (:meth:`iter_restored`, bounding peak disk usage to one restored
    split at a time) and batch restoration (:meth:`restore_all`, for consumers
    that process all split directories in a single pass).

    On context exit, removes any remaining tracked archives and split directories
    unless an active exception matches ``retain_on``. Cleanup failures never mask
    a preceding exception.
    """

    def __init__(
        self,
        *,
        archiver: DirectoryArchiver | None = None,
        retain_on: tuple[type[BaseException], ...] = (),
        on_cleanup_error: Callable[[DirectoryArchiveError], None] | None = None,
    ) -> None:
        self._archiver: DirectoryArchiver = archiver if archiver is not None else ZstdTarArchiver()
        self._retain_on = retain_on
        self._on_cleanup_error = on_cleanup_error
        self._staged: list[StagedSplitArchive] = []
        self._tracked_archives: list[Path] = []
        self._tracked_dirs: list[Path] = []

    @property
    def staged(self) -> tuple[StagedSplitArchive, ...]:
        return tuple(self._staged)

    def __len__(self) -> int:
        return len(self._staged)

    def __bool__(self) -> bool:
        return bool(self._staged)

    def __enter__(self) -> SplitArchiveStaging:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: object,
    ) -> None:
        if exc is not None and self._retain_on and isinstance(exc, self._retain_on):
            return

        self.cleanup(suppress_errors=exc is not None)

    def track_dir(self, directory: Path) -> None:
        """Register ``directory`` for cleanup even if splitting or archiving fails."""
        if directory not in self._tracked_dirs:
            self._tracked_dirs.append(directory)

    def stage(self, split_dir: Path) -> StagedSplitArchive:
        """Compress ``split_dir`` into a sibling ``.tar.zst`` archive."""
        self.track_dir(split_dir)
        expected_archive = split_dir.parent / f"{split_dir.name}.tar.zst"
        self._track_archive(expected_archive)

        try:
            archive_path = self._archiver.compress(split_dir)
        except OSError as error:
            raise DirectoryArchiveError(f"Could not compress split directory {split_dir}: {error}") from error

        if archive_path != expected_archive:
            self._track_archive(archive_path)
            raise DirectoryArchiveError(f"Unexpected split archive path {archive_path}; expected {expected_archive}")

        entry = StagedSplitArchive(archive_path=archive_path, split_dir=split_dir)
        self._staged.append(entry)

        return entry

    def iter_restored(self) -> Iterator[Path]:
        """Restore, yield, and remove one staged split directory at a time."""
        for entry in self._staged:
            self._restore_entry(entry)
            yield entry.split_dir

            try:
                rmdir_if_exists(entry.split_dir)
            except OSError as error:
                raise DirectoryArchiveError(
                    f"Could not remove restored split directory {entry.split_dir}: {error}"
                ) from error

    def restore_all(self) -> list[Path]:
        """Restore every staged archive before a single combined consumer runs."""
        restored: list[Path] = []

        for entry in self._staged:
            self._restore_entry(entry)
            restored.append(entry.split_dir)

        return restored

    def cleanup(self, *, suppress_errors: bool = False) -> None:
        """Remove any remaining tracked archives and split directories."""
        cleanup_errors: list[OSError] = []

        for archive_path in self._tracked_archives:
            try:
                archive_path.unlink(missing_ok=True)
            except OSError as error:
                cleanup_errors.append(error)

        for directory in self._tracked_dirs:
            try:
                rmdir_if_exists(directory)
            except OSError as error:
                cleanup_errors.append(error)

        if cleanup_errors:
            cleanup_error = DirectoryArchiveError(
                "Could not clean split intermediates: " + "; ".join(str(error) for error in cleanup_errors)
            )
            if suppress_errors:
                if self._on_cleanup_error is not None:
                    self._on_cleanup_error(cleanup_error)
                else:
                    logger.error("%s", cleanup_error)
            else:
                raise cleanup_error

    def _track_archive(self, archive_path: Path) -> None:
        if archive_path not in self._tracked_archives:
            self._tracked_archives.append(archive_path)

    def _restore_entry(self, entry: StagedSplitArchive) -> None:
        try:
            self._archiver.decompress(entry.archive_path, entry.split_dir)
            entry.archive_path.unlink()
        except OSError as error:
            raise DirectoryArchiveError(f"Could not restore split archive {entry.archive_path}: {error}") from error
