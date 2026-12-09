"""Unit tests for the external ipsw IPSW DSC materializer."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from symx.ipsw.aea import vendored_ipsw_pem_db_path
from symx.ipsw.errors import IpswExtractError, IpswExtractTimeoutError
from symx.ipsw.image_plan import ImageKind, IpswDscAttemptRequest, IpswImageTarget
from symx.ipsw.materialization import (
    IpswDscMaterialized,
    IpswDscNotPresent,
    IpswDscUnavailable,
    IpswDscUnavailableReason,
)
from symx.ipsw.materialize import extract_ipsw_dsc
from symx.ipsw.mounts import ManagedProcess
from symx.model import Arch
from tests.test_ipsw_systemos_images import COMMON, FakeProcess


def _attempt(tmp_path: Path, arch: Arch | None = None) -> tuple[Path, IpswDscAttemptRequest]:
    ipsw_path = tmp_path / "UniversalMac_27.0_26A428_Restore.ipsw"
    ipsw_path.touch()
    work_dir = tmp_path / "attempt"
    work_dir.mkdir()
    return ipsw_path, IpswDscAttemptRequest(IpswImageTarget(ImageKind.SYSTEM, COMMON), arch, work_dir)


def _kill_fake(process: ManagedProcess) -> None:
    assert isinstance(process, FakeProcess)
    process.kill()


def test_ipsw_extract_dsc_timeout_preserves_timeout_contract_and_diagnostics(tmp_path: Path) -> None:
    ipsw_path, attempt = _attempt(tmp_path)

    class TimeoutProcess(FakeProcess):
        def communicate(self, timeout: float | None = None) -> tuple[bytes, bytes]:
            if self.returncode is None:
                raise subprocess.TimeoutExpired("ipsw extract", timeout or 0)
            return b"timeout stdout", b"timeout stderr"

    process = TimeoutProcess(returncode=None)

    with pytest.raises(TimeoutError, match="ipsw extract timed out") as exc_info:
        extract_ipsw_dsc(ipsw_path, attempt, popen=lambda *args, **kwargs: process, kill_group=_kill_fake)

    assert isinstance(exc_info.value, IpswExtractTimeoutError)
    assert isinstance(exc_info.value, IpswExtractError)
    assert str(exc_info.value) == f"ipsw extract timed out for {ipsw_path} (default)"
    assert process.returncode == -9


def test_ipsw_extract_dsc_returns_requested_arch_absence(tmp_path: Path) -> None:
    ipsw_path, attempt = _attempt(tmp_path, Arch.ARM64E_X1)
    process = FakeProcess(
        error=(
            b"Extracting dyld_shared_cache\n"
            b"Usage:\n  ipsw extract <IPSW/OTA | URL> [flags]\nFlags:\n  -h, --help\n"
            b"   \xe2\xa8\xaf no dyld_shared_cache files found matching the specified archs: [arm64e_x1]\n"
        ),
        returncode=1,
    )

    result = extract_ipsw_dsc(ipsw_path, attempt, popen=lambda *args, **kwargs: process, kill_group=_kill_fake)

    assert result == IpswDscNotPresent(
        arch=Arch.ARM64E_X1,
        message=(
            "Extracting dyld_shared_cache\n"
            "   ⨯ no dyld_shared_cache files found matching the specified archs: [arm64e_x1]"
        ),
    )


def test_ipsw_extract_dsc_returns_detailed_unavailable_when_extract_fails(tmp_path: Path) -> None:
    ipsw_path, attempt = _attempt(tmp_path)
    process = FakeProcess(error=b"extract stderr", returncode=1)

    result = extract_ipsw_dsc(ipsw_path, attempt, popen=lambda *args, **kwargs: process, kill_group=_kill_fake)

    assert result == IpswDscUnavailable(
        arch=None,
        reason=IpswDscUnavailableReason.INVOCATION_FAILED,
        message=f"ipsw extract failed for {ipsw_path} (default) with exit code 1",
    )


def test_ipsw_extract_dsc_passes_vendored_pem_db_when_available(tmp_path: Path) -> None:
    ipsw_path, attempt = _attempt(tmp_path)
    pem_db = vendored_ipsw_pem_db_path()
    assert pem_db is not None
    commands: list[list[str]] = []

    def fake_popen(command: list[str], **kwargs: object) -> FakeProcess:
        commands.append(command)
        output_dir = Path(command[command.index("-o") + 1])
        cache = output_dir / "26A428__MacOS" / "dyld_shared_cache_arm64e"
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.touch()
        return FakeProcess()

    result = extract_ipsw_dsc(ipsw_path, attempt, popen=fake_popen, kill_group=_kill_fake)

    assert result == IpswDscMaterialized(arch=None, extract_dir=attempt.output_dir)
    assert commands == [
        [
            "ipsw",
            "extract",
            str(ipsw_path),
            "-d",
            "-o",
            str(attempt.output_dir),
            "-V",
            "--pem-db",
            str(pem_db),
        ]
    ]


def test_ipsw_extract_dsc_unavailable_includes_stderr_summary_when_available(tmp_path: Path) -> None:
    ipsw_path, attempt = _attempt(tmp_path)
    process = FakeProcess(
        error=b"Usage:\n  ipsw extract <IPSW/OTA | URL> [flags]\n\nError: failed to mount DMG /tmp/test.dmg",
        returncode=1,
    )

    result = extract_ipsw_dsc(ipsw_path, attempt, popen=lambda *args, **kwargs: process, kill_group=_kill_fake)

    assert result == IpswDscUnavailable(
        arch=None,
        reason=IpswDscUnavailableReason.INVOCATION_FAILED,
        message=(
            f"ipsw extract failed for {ipsw_path} (default) with exit code 1: Error: failed to mount DMG /tmp/test.dmg"
        ),
    )
