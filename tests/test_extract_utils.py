"""
Tests for IPSW extraction utility functions.

These are pure functions or functions with minimal I/O that support
the IPSW extraction workflow.
"""

import json
import plistlib
import subprocess
import zipfile
from collections.abc import Callable
from pathlib import Path
from subprocess import CompletedProcess

import pytest

from symx.diagnostics import (
    filter_ipsw_usage,
    ipsw_command_data,
)
from symx.directory_archive import SplitArchiveStaging
from symx.ipsw import extract as ipsw_extract
from symx.ipsw.extract import (
    IpswExtractError,
    IpswExtractionRequest,
    IpswExtractTimeoutError,
    _IpswExtractionRun,
    _directory_tree_delta,
    _directory_tree_stats,
    _parse_symsorter_summary,
    generate_bundle_id,
    inspect_ipsw_product_metadata,
    map_platform_to_prefix,
)
from symx.ipsw.image_plan import (
    ImageKind,
    IpswDscAttemptRequest,
    IpswImageTarget,
    build_extraction_plan,
    macos_dsc_architectures,
)
from symx.ipsw.materialization import (
    IpswDscMaterialized,
    IpswDscNotPresent,
    IpswDscUnavailable,
    IpswDscUnavailableReason,
)
from symx.ipsw.model import IpswPlatform
from symx.model import Arch
from tests.test_ipsw_systemos_images import COMMON, ToolHarness, identity, make_request


# --- _map_platform_to_prefix tests ---


def test_map_platform_ipados_to_ios() -> None:
    """iPadOS and iOS share the same symbol prefix."""
    assert map_platform_to_prefix(IpswPlatform.IPADOS) == "ios"


def test_map_platform_all_lowercase() -> None:
    """All platform prefixes should be lowercase."""
    for platform in IpswPlatform:
        prefix = map_platform_to_prefix(platform)
        assert prefix == prefix.lower()


# --- generate_bundle_id tests ---


def test_generate_bundle_id_standard() -> None:
    assert generate_bundle_id("iPhone14,7_18.2_22C152_Restore.ipsw") == "ipsw_iPhone14_7_18.2_22C152_Restore"


def test_generate_bundle_id_no_commas() -> None:
    assert generate_bundle_id("UniversalMac_15.0_24A5279h_Restore.ipsw") == "ipsw_UniversalMac_15.0_24A5279h_Restore"


# --- macOS DSC architecture policy tests ---


def test_macos_dsc_architectures_include_all_supported_architectures_for_macos_27_metadata() -> None:
    assert list(macos_dsc_architectures("27.0")) == [
        Arch.ARM64E,
        Arch.ARM64E_X1,
        Arch.X86_64,
        Arch.X86_64H,
    ]


def test_macos_dsc_architectures_are_not_version_gated_before_macos_27_metadata() -> None:
    assert list(macos_dsc_architectures("26.5.1")) == [
        Arch.ARM64E,
        Arch.ARM64E_X1,
        Arch.X86_64,
        Arch.X86_64H,
    ]


def test_macos_dsc_architectures_raise_for_missing_version() -> None:
    with pytest.raises(IpswExtractError, match="missing or unparseable macOS version <missing>"):
        macos_dsc_architectures(None)


def test_macos_dsc_architectures_raise_for_unparseable_version() -> None:
    with pytest.raises(IpswExtractError, match="missing or unparseable macOS version 'Sequoia'"):
        macos_dsc_architectures("Sequoia")


def test_macos_extraction_requires_version_before_running_side_effects(tmp_path: Path) -> None:
    processing_dir = tmp_path / "processing"
    processing_dir.mkdir()
    ipsw_path = tmp_path / "UniversalMac_27.0_26A5353q_Restore.ipsw"
    ipsw_path.touch()
    request = IpswExtractionRequest(IpswPlatform.MACOS, ipsw_path, processing_dir)

    with pytest.raises(IpswExtractError, match="missing or unparseable macOS version <missing>"):
        _IpswExtractionRun(request)


# Shared-directory first-match discovery has been removed. Attempt-private
# discovery (including stale-directory traps) is covered in test_ipsw_systemos_images.


# --- IPSW diagnostics tests ---


def test_inspect_ipsw_product_metadata_reads_build_manifest(tmp_path: Path) -> None:
    ipsw_path = tmp_path / "test.ipsw"
    build_manifest = {
        "ProductVersion": "27.0",
        "ProductBuildVersion": "26A5353q",
        "SupportedProductTypes": ["Mac17,1", "Mac17,2"],
        "BuildIdentities": [],
    }

    with zipfile.ZipFile(ipsw_path, "w") as archive:
        archive.writestr("BuildManifest.plist", plistlib.dumps(build_manifest))

    expected_metadata = ipsw_extract.IpswProductMetadata(
        version="27.0",
        build="26A5353q",
        devices=("Mac17,1", "Mac17,2"),
    )
    assert inspect_ipsw_product_metadata(ipsw_path) == expected_metadata
    processing_dir = tmp_path / "processing"
    processing_dir.mkdir()
    assert IpswExtractionRequest.from_local_ipsw(
        IpswPlatform.MACOS, ipsw_path, processing_dir
    ) == IpswExtractionRequest(
        platform=IpswPlatform.MACOS,
        ipsw_path=ipsw_path,
        processing_dir=processing_dir,
        version=expected_metadata.version,
        build=expected_metadata.build,
        devices=expected_metadata.devices,
    )


def test_inspect_ipsw_dmg_paths_prefers_systemos_and_skips_recovery_filesystem(tmp_path: Path) -> None:
    ipsw_path = tmp_path / "test.ipsw"
    build_manifest = {
        "BuildIdentities": [
            {
                "Manifest": {
                    "Cryptex1,SystemOS": {"Info": {"Path": "system.dmg.aea"}},
                    "Cryptex1,RosettaOS": {"Info": {"Path": "rosetta.dmg"}},
                    "OS": {"Info": {"Path": "filesystem.dmg.aea"}},
                },
                "Info": {"Variant": "Customer Erase Install (IPSW)"},
            },
            {
                "Manifest": {
                    "OS": {"Info": {"Path": "recovery.dmg"}},
                },
                "Info": {"Variant": "Recovery Customer Erase Install (IPSW)"},
            },
        ]
    }

    with zipfile.ZipFile(ipsw_path, "w") as archive:
        archive.writestr("BuildManifest.plist", plistlib.dumps(build_manifest))

    with zipfile.ZipFile(ipsw_path, "a") as archive:
        archive.writestr("system.dmg.aea", b"dummy")

    plan = build_extraction_plan(IpswExtractionRequest(IpswPlatform.IOS, ipsw_path, tmp_path))
    assert [image.member for image in plan.system_images] == ["system.dmg.aea"]


def _make_macos_run_with_manifest(tmp_path: Path, version: str, manifest: dict[str, object]) -> _IpswExtractionRun:
    ipsw_path = tmp_path / f"UniversalMac_{version}_Test_Restore.ipsw"
    build_manifest = {
        "ProductVersion": version,
        "ProductBuildVersion": "TestBuild",
        "BuildIdentities": [
            {
                "Manifest": manifest,
                "Info": {"Variant": "Customer Erase Install (IPSW)"},
            }
        ],
    }
    with zipfile.ZipFile(ipsw_path, "w") as archive:
        archive.writestr("BuildManifest.plist", plistlib.dumps(build_manifest))
        archive.writestr("system.dmg.aea", b"dummy")
        archive.writestr("rosetta.dmg.aea", b"dummy")
        archive.writestr("rosetta.dmg", b"dummy")

    processing_dir = tmp_path / "processing"
    processing_dir.mkdir()
    return _IpswExtractionRun(
        IpswExtractionRequest(IpswPlatform.MACOS, ipsw_path, processing_dir, version=version, build="TestBuild")
    )


def test_rosetta_dmg_path_for_x86_64_dsc_allows_legacy_systemos_fallback_before_macos_27(tmp_path: Path) -> None:
    run = _make_macos_run_with_manifest(
        tmp_path,
        "26.5",
        {"Cryptex1,SystemOS": {"Info": {"Path": "system.dmg.aea"}}},
    )

    assert not build_extraction_plan(run.request).rosetta_images


def test_rosetta_dmg_path_for_x86_64_dsc_ignores_rosetta_before_macos_27(tmp_path: Path) -> None:
    run = _make_macos_run_with_manifest(
        tmp_path,
        "26.5",
        {
            "Cryptex1,SystemOS": {"Info": {"Path": "system.dmg.aea"}},
            "Cryptex1,RosettaOS": {"Info": {"Path": "rosetta.dmg"}},
        },
    )

    assert not build_extraction_plan(run.request).rosetta_images


def test_rosetta_dmg_path_for_x86_64_dsc_requires_rosetta_for_macos_27(tmp_path: Path) -> None:
    run = _make_macos_run_with_manifest(
        tmp_path,
        "27.0",
        {"Cryptex1,SystemOS": {"Info": {"Path": "system.dmg.aea"}}},
    )

    with pytest.raises(IpswExtractError, match="macOS 27.0 x86_64 DSC requires Cryptex1,RosettaOS"):
        build_extraction_plan(run.request)


def test_rosetta_dmg_path_for_x86_64_dsc_rejects_encrypted_rosetta_for_macos_27(tmp_path: Path) -> None:
    run = _make_macos_run_with_manifest(
        tmp_path,
        "27.0",
        {
            "Cryptex1,SystemOS": {"Info": {"Path": "system.dmg.aea"}},
            "Cryptex1,RosettaOS": {"Info": {"Path": "rosetta.dmg.aea"}},
        },
    )

    with pytest.raises(IpswExtractError, match="RosettaOS DMG is AEA encrypted"):
        build_extraction_plan(run.request)


def test_find_rosetta_dsc_sources_finds_full_and_x86support_caches(tmp_path: Path) -> None:
    full_dsc = tmp_path / "System/Library/dyld/dyld_shared_cache_x86_64"
    full_dsc.parent.mkdir(parents=True)
    full_dsc.touch()
    x86support_dsc = tmp_path / "System/x86Support/System/Library/dyld/dyld_shared_cache_x86_64"
    x86support_dsc.parent.mkdir(parents=True)
    x86support_dsc.touch()

    assert ipsw_extract._find_rosetta_dsc_sources(tmp_path) == [
        ipsw_extract.DscSplitSource(label="x86_64", artifact=full_dsc),
        ipsw_extract.DscSplitSource(label="x86_64_x86Support", artifact=x86support_dsc),
    ]


def test_split_rosetta_dscs_splits_full_and_x86support_caches(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    request = make_request(tmp_path)
    tools = ToolHarness(request, monkeypatch)
    plan = build_extraction_plan(request)
    attempt = next(a for a in plan.attempts if a.arch == Arch.X86_64)
    staging = SplitArchiveStaging()

    _IpswExtractionRun(request)._split_rosetta_dscs(attempt, staging)

    assert [debug_id for debug_id, _ in tools.split_outputs] == ["rosetta.full", "rosetta.x86Support"]
    assert len(staging) == 2
    assert len({entry.split_dir for entry in staging.staged}) == 2
    assert not tools.live_mounts
    assert not attempt.work_dir.exists()


def _make_ipsw_extractor(tmp_path: Path) -> _IpswExtractionRun:
    processing_dir = tmp_path / "processing"
    processing_dir.mkdir()
    ipsw_path = tmp_path / "iPad15,7_26.4.2_23E261_Restore.ipsw"
    ipsw_path.touch()
    request = IpswExtractionRequest(IpswPlatform.IPADOS, ipsw_path, processing_dir)
    return _IpswExtractionRun(request)


def test_directory_tree_stats_counts_unique_files_without_following_links(tmp_path: Path) -> None:
    file_path = tmp_path / "file"
    file_path.write_bytes(b"abc")
    nested = tmp_path / "nested"
    nested.mkdir()
    (nested / "other").write_bytes(b"data")
    (tmp_path / "hardlink").hardlink_to(file_path)
    (tmp_path / "symlink").symlink_to(file_path)

    stats = _directory_tree_stats(tmp_path)

    assert stats.file_count == 2
    assert stats.total_file_size_bytes == 7
    assert stats.directory_count == 1
    assert stats.symlink_count == 1


def test_directory_tree_delta_uses_zero_for_missing_before_counts(tmp_path: Path) -> None:
    before = _directory_tree_stats(tmp_path / "missing")
    (tmp_path / "created").write_bytes(b"abc")
    after = _directory_tree_stats(tmp_path)

    delta = _directory_tree_delta(before, after)
    assert delta.file_count_delta == 1
    assert delta.total_file_size_bytes_delta == 3


def test_parse_symsorter_summary_extracts_counts() -> None:
    assert _parse_symsorter_summary(
        b"Done.\nSorted 42 debug files\nCreated 2 source bundles\n",
        b"WARNING: File foo already exists, you seem to have duplicate debug files\n",
    ) == {
        "sorted_debug_files": 42,
        "created_source_bundles": 2,
        "duplicate_debug_file_warnings": 1,
    }


def _direct_attempt(run: _IpswExtractionRun, arch: Arch | None = None) -> IpswDscAttemptRequest:
    attempt = IpswDscAttemptRequest(IpswImageTarget(ImageKind.SYSTEM, COMMON), arch, run.processing_dir / "attempt")
    attempt.work_dir.mkdir()
    return attempt


@pytest.mark.parametrize(
    ("stderr", "expected"),
    [
        (
            "• Extracting dyld_shared_cache\nUsage:\n  ipsw extract [flags]\nFlags:\n  -h, --help\n"
            "   ⨯ no dyld_shared_cache files found\ncleanup detail\n",
            "• Extracting dyld_shared_cache\n   ⨯ no dyld_shared_cache files found\ncleanup detail\n",
        ),
        (
            "\x1b[1mUsage:\x1b[0m\n  ipsw extract [flags]\n\x1b[31m  ⨯ failed to mount DMG\x1b[0m\n",
            "\x1b[31m  ⨯ failed to mount DMG\x1b[0m\n",
        ),
        ("Usage:\n  ipsw extract [flags]\nError: failed to mount DMG\n", "Error: failed to mount DMG\n"),
        ("Error: invalid input\nUsage:\n  ipsw extract [flags]\n", "Error: invalid input\n"),
        ("ordinary diagnostic\n", "ordinary diagnostic\n"),
    ],
)
def test_filter_ipsw_usage_preserves_diagnostics(stderr: str, expected: str) -> None:
    assert filter_ipsw_usage(stderr) == expected


def test_filter_ipsw_usage_removes_real_arch_probe_usage_block() -> None:
    stderr = """• Extracting dyld_shared_cache
      • Preparing caches: SystemOS
      • Extracted /tmp/044-44677-110.dmg.aea from UniversalMac_26.0_25A5316i_Restore.ipsw
      • Mounting DMG /tmp/044-44677-110.dmg
      • Unmounting /tmp/044-44677-110.dmg.aea
Usage:
  ipsw extract <IPSW/OTA | URL> [flags]
Aliases:
  extract, e, ex
Examples:
# Extract dyld_shared_cache for specific architecture
$ ipsw extract --dyld --dyld-arch arm64e iPhone.ipsw
Flags:
  -d, --dyld                    Extract dyld_shared_cache
  -a, --dyld-arch stringArray   dyld_shared_cache architecture to extract
  -h, --help                    help for extract
Global Flags:
      --color           colorize output
  -V, --verbose         verbose output
   ⨯ no dyld_shared_cache files found matching the specified archs: [arm64e_x1]
"""

    assert (
        filter_ipsw_usage(stderr)
        == """• Extracting dyld_shared_cache
      • Preparing caches: SystemOS
      • Extracted /tmp/044-44677-110.dmg.aea from UniversalMac_26.0_25A5316i_Restore.ipsw
      • Mounting DMG /tmp/044-44677-110.dmg
      • Unmounting /tmp/044-44677-110.dmg.aea
   ⨯ no dyld_shared_cache files found matching the specified archs: [arm64e_x1]
"""
    )


def test_ipsw_command_data_excludes_usage_from_span_diagnostics() -> None:
    data = ipsw_command_data(
        ["ipsw", "extract"],
        None,
        "progress\nUsage:\n  ipsw extract [flags]\n   ⨯ extraction failed\n",
        [],
    )

    assert data["stderr"] == "progress\n   ⨯ extraction failed"
    assert data["stderr_summary"] == "extraction failed"


def test_ipsw_extract_dsc_timeout_preserves_timeout_contract_and_diagnostics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.test_ipsw_systemos_images import FakeProcess

    request = make_request(tmp_path)
    ToolHarness(request, monkeypatch)
    extractor = _IpswExtractionRun(request)
    attempt = _direct_attempt(extractor)

    class TimeoutProcess(FakeProcess):
        def communicate(self, timeout: int | None = None) -> tuple[bytes, bytes]:
            if self.returncode is None:
                raise subprocess.TimeoutExpired("ipsw extract", timeout or 0)
            return b"timeout stdout", b"timeout stderr"

    process = TimeoutProcess(returncode=None)
    monkeypatch.setattr(ipsw_extract.subprocess, "Popen", lambda *args, **kwargs: process)
    with pytest.raises(TimeoutError, match="ipsw extract timed out") as exc_info:
        extractor._ipsw_extract_dsc(attempt)
    assert isinstance(exc_info.value, IpswExtractTimeoutError)
    assert isinstance(exc_info.value, IpswExtractError)
    assert str(exc_info.value) == f"ipsw extract timed out for {extractor.ipsw_path} (default)"
    assert process.returncode == -9


def test_ipsw_extract_dsc_returns_requested_arch_absence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.test_ipsw_systemos_images import FakeProcess

    request = make_request(tmp_path, [identity()])
    tools = ToolHarness(request, monkeypatch)
    tools.single_image = True
    extractor = _IpswExtractionRun(request)
    monkeypatch.setattr(
        ipsw_extract.subprocess,
        "Popen",
        lambda *args, **kwargs: FakeProcess(
            error=(
                b"Extracting dyld_shared_cache\n"
                b"Usage:\n  ipsw extract <IPSW/OTA | URL> [flags]\nFlags:\n  -h, --help\n"
                b"   \xe2\xa8\xaf no dyld_shared_cache files found matching the specified archs: [arm64e_x1]\n"
            ),
            returncode=1,
        ),
    )

    result = extractor._ipsw_extract_dsc(_direct_attempt(extractor, Arch.ARM64E_X1))

    assert result == IpswDscNotPresent(
        arch=Arch.ARM64E_X1,
        message=(
            "Extracting dyld_shared_cache\n"
            "   ⨯ no dyld_shared_cache files found matching the specified archs: [arm64e_x1]"
        ),
    )


def test_ipsw_symsort_dsc_skips_absent_architecture_after_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    request = make_request(tmp_path, [identity()])
    tools = ToolHarness(request, monkeypatch)
    tools.single_image = True
    result = _IpswExtractionRun(request).run()
    assert (result / f"{COMMON}.arm64e.sym").exists()
    assert not (result / f"{COMMON}.arm64e_x1.sym").exists()
    assert [(member, arch) for member, arch, _ in tools.dsc_attempts][:2] == [(COMMON, "arm64e"), (COMMON, "arm64e_x1")]
    assert not request.ipsw_path.exists()


def test_ipsw_symsort_dsc_fails_when_all_architectures_are_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    request = make_request(tmp_path, [identity()])
    tools = ToolHarness(request, monkeypatch)
    tools.single_image = True
    extractor = _IpswExtractionRun(request)
    monkeypatch.setattr(
        extractor, "_ipsw_extract_dsc", lambda attempt: IpswDscNotPresent(arch=attempt.arch, message="not present")
    )
    with pytest.raises(IpswExtractError, match="none of the requested architectures"):
        extractor.run()
    assert "symsort" not in tools.events  # No final DSC symsort.
    assert request.ipsw_path.exists()


def test_ipsw_symsort_dsc_does_not_mask_unavailable_architecture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    request = make_request(tmp_path, [identity()])
    tools = ToolHarness(request, monkeypatch)
    tools.single_image = True
    extractor = _IpswExtractionRun(request)
    original = extractor._ipsw_extract_dsc

    def materialize(attempt: IpswDscAttemptRequest):
        if attempt.arch == Arch.ARM64E_X1:
            return IpswDscUnavailable(
                arch=attempt.arch, reason=IpswDscUnavailableReason.INVOCATION_FAILED, message="arm64e_x1 mount failed"
            )
        return original(attempt)

    monkeypatch.setattr(extractor, "_ipsw_extract_dsc", materialize)
    with pytest.raises(IpswExtractError, match="arm64e_x1 mount failed"):
        extractor.run()

    assert "symsort" not in tools.events
    assert request.ipsw_path.exists()


def test_ipsw_extract_dsc_returns_detailed_unavailable_when_extract_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.test_ipsw_systemos_images import FakeProcess

    request = make_request(tmp_path)
    ToolHarness(request, monkeypatch)
    extractor = _IpswExtractionRun(request)
    monkeypatch.setattr(
        ipsw_extract.subprocess, "Popen", lambda *args, **kwargs: FakeProcess(error=b"extract stderr", returncode=1)
    )
    result = extractor._ipsw_extract_dsc(_direct_attempt(extractor))
    assert result == IpswDscUnavailable(
        arch=None,
        reason=IpswDscUnavailableReason.INVOCATION_FAILED,
        message=f"ipsw extract failed for {extractor.ipsw_path} (default) with exit code 1",
    )


def test_ipsw_extract_dsc_passes_vendored_pem_db_when_available(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    request = make_request(tmp_path, [identity()])
    tools = ToolHarness(request, monkeypatch)
    tools.single_image = True
    extractor = _IpswExtractionRun(request)
    attempt = _direct_attempt(extractor)
    assert extractor._ipsw_extract_dsc(attempt) == IpswDscMaterialized(arch=None, extract_dir=attempt.output_dir)
    assert tools.commands == [
        [
            "ipsw",
            "extract",
            str(request.ipsw_path),
            "-d",
            "-o",
            str(attempt.output_dir),
            "-V",
            "--pem-db",
            str(tools.pem_db),
        ]
    ]


def test_ipsw_symsort_sys_image_passes_vendored_pem_db_when_available(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    request = make_request(tmp_path)
    tools = ToolHarness(request, monkeypatch)
    image = build_extraction_plan(request).system_images[0]
    _IpswExtractionRun(request)._symsort_sys_image(image)
    command = tools.commands[0]
    assert command[-2:] == ["--pem-db", str(tools.pem_db)]
    assert tools.events == ["ordinary"]  # ignore_errors applies to filesystem scan only.
    assert not tools.live_mounts


def test_ipsw_symsort_sys_image_kills_mount_process_after_cleanup_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from symx.ipsw.errors import IpswMountCleanupError

    request = make_request(tmp_path)
    tools = ToolHarness(request, monkeypatch)
    tools.stuck_mount = True
    killed = []

    def kill(process):
        killed.append(process)
        process.kill()

    monkeypatch.setattr(ipsw_extract, "_kill_process_group", kill)
    image = build_extraction_plan(request).system_images[0]
    with pytest.raises(IpswMountCleanupError):
        _IpswExtractionRun(request)._symsort_sys_image(image)
    assert killed
    assert tools.live_mounts
    assert tools.mounts[0].backing.exists()  # Killing is NOT evidence of detach.


@pytest.mark.parametrize("failure", [IpswExtractError("boom"), KeyboardInterrupt()])
def test_ipsw_symsort_sys_image_cleans_extracted_aea_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: BaseException
) -> None:
    request = make_request(tmp_path)
    tools = ToolHarness(request, monkeypatch)
    run = _IpswExtractionRun(request)

    def fail(*args: object, **kwargs: object):
        raise failure

    monkeypatch.setattr(run, "_symsort", fail)
    with pytest.raises(type(failure)):
        run._symsort_sys_image(build_extraction_plan(request).system_images[0])

    assert not tools.live_mounts
    mount = tools.mounts[0]
    assert not mount.point.exists()
    assert not mount.backing.exists()
    assert not mount.backing.with_suffix("").exists()


def test_ipsw_symsort_sys_image_raises_on_mount_failure_and_cleans_mount_artifacts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.test_ipsw_systemos_images import FakeProcess
    import io

    request = make_request(tmp_path)
    tools = ToolHarness(request, monkeypatch)
    original = tools.popen

    def fail_readiness(command: list[str], **kwargs: object):
        original(command, **kwargs)  # Materialize/mount, but never report readiness.
        log = kwargs["stdout"]
        assert isinstance(log, io.TextIOBase)
        log.seek(0)
        log.truncate()
        log.write("failed to mount sys DMG: Permission denied\n")
        log.flush()
        return FakeProcess(returncode=1)

    monkeypatch.setattr(ipsw_extract.subprocess, "Popen", fail_readiness)
    with pytest.raises(IpswExtractError, match="failed to mount sys DMG"):
        _IpswExtractionRun(request)._symsort_sys_image(build_extraction_plan(request).system_images[0])

    assert not tools.live_mounts  # Acquired volume was found by backing-file ownership.
    assert not tools.mounts[0].point.exists()
    assert not tools.mounts[0].backing.exists()
    assert not tools.mounts[0].backing.with_suffix("").exists()


def _make_ipsw_aea_preflight_extractor(tmp_path: Path) -> _IpswExtractionRun:
    processing_dir = tmp_path / "processing"
    processing_dir.mkdir()
    ipsw_path = tmp_path / "test.ipsw"
    build_manifest = {
        "BuildIdentities": [
            {
                "Manifest": {
                    "Cryptex1,SystemOS": {"Info": {"Path": "system.dmg.aea"}},
                    "OS": {"Info": {"Path": "filesystem.dmg.aea"}},
                },
                "Info": {"Variant": "Customer Erase Install (IPSW)"},
            }
        ]
    }

    with zipfile.ZipFile(ipsw_path, "w") as archive:
        archive.writestr("BuildManifest.plist", plistlib.dumps(build_manifest))
        archive.writestr("system.dmg.aea", b"dummy")

    request = IpswExtractionRequest(IpswPlatform.IPADOS, ipsw_path, processing_dir)
    return _IpswExtractionRun(request)


def _install_fake_aea_preflight_run(
    monkeypatch: pytest.MonkeyPatch,
    key_attempt_results: list[tuple[int, bytes, bytes]],
) -> Callable[[], int]:
    key_attempts = 0

    def fake_run(command: list[str], capture_output: bool = False) -> CompletedProcess[bytes]:
        nonlocal key_attempts
        if "--info" in command:
            return CompletedProcess(
                args=command,
                returncode=0,
                stdout=(
                    "[com.apple.wkms.fcs-key-url]:\nhttps://wkms-public.apple.com/fcs-keys/missing-key=\n"
                ).encode(),
                stderr=b"",
            )

        key_attempts += 1
        returncode, stdout, stderr = key_attempt_results[key_attempts - 1]
        return CompletedProcess(args=command, returncode=returncode, stdout=stdout, stderr=stderr)

    monkeypatch.setattr("symx.ipsw.extract.subprocess.run", fake_run)
    return lambda: key_attempts


def test_ipsw_aea_preflight_classifies_missing_key_failures(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    extractor = _make_ipsw_aea_preflight_extractor(tmp_path)
    pem_db = tmp_path / "fcs-keys.json"
    pem_db.write_text(json.dumps({"known-key": "known-value"}))
    get_key_attempts = _install_fake_aea_preflight_run(
        monkeypatch,
        [
            (
                1,
                b"",
                b"\xe2\xa8\xaf failed to HPKE decrypt fcs-key: failed to connect to fcs-key URL: 403 Forbidden\n",
            )
        ],
    )

    monkeypatch.setattr("symx.ipsw.extract.vendored_ipsw_pem_db_path", lambda: pem_db)
    monkeypatch.setattr("symx.ipsw.extract._vendored_ipsw_pem_db_keys", lambda: frozenset({"known-key"}))

    with pytest.raises(IpswExtractError, match="IPSW AEA preflight failed") as exc_info:
        extractor._ipsw_aea_preflight(build_extraction_plan(extractor.request).system_images[0])

    message = str(exc_info.value)
    assert get_key_attempts() == 1
    assert "selected_dmg=system.dmg.aea" in message
    assert "fcs_key=missing-key=" in message
    assert "vendored_db_hit=False" in message
    assert "failed to HPKE decrypt fcs-key: failed to connect to fcs-key URL: 403 Forbidden" in message


def test_ipsw_aea_preflight_retries_transient_fcs_key_lookup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    extractor = _make_ipsw_aea_preflight_extractor(tmp_path)
    get_key_attempts = _install_fake_aea_preflight_run(
        monkeypatch,
        [
            (
                1,
                b"",
                (
                    b"\xe2\xa8\xaf failed to HPKE decrypt fcs-key: failed to connect to fcs-key URL: "
                    b'Get "https://wkms-public.apple.com/fcs-keys/missing-key=": '
                    b"dial tcp: lookup wkms-public.apple.com: no such host\n"
                ),
            ),
            (0, b"key", b""),
        ],
    )

    monkeypatch.setattr("symx.ipsw.extract.vendored_ipsw_pem_db_path", lambda: None)
    monkeypatch.setattr("symx.ipsw.extract._vendored_ipsw_pem_db_keys", lambda: frozenset())
    monkeypatch.setattr("symx.ipsw.extract.time.sleep", lambda seconds: None)

    extractor._ipsw_aea_preflight(build_extraction_plan(extractor.request).system_images[0])

    assert get_key_attempts() == 2


def test_ipsw_extract_dsc_unavailable_includes_stderr_summary_when_available(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.test_ipsw_systemos_images import FakeProcess

    request = make_request(tmp_path)
    ToolHarness(request, monkeypatch)
    extractor = _IpswExtractionRun(request)
    process = FakeProcess(
        error=b"Usage:\n  ipsw extract <IPSW/OTA | URL> [flags]\n\nError: failed to mount DMG /tmp/test.dmg",
        returncode=1,
    )
    monkeypatch.setattr(ipsw_extract.subprocess, "Popen", lambda *args, **kwargs: process)
    result = extractor._ipsw_extract_dsc(_direct_attempt(extractor))

    assert result == IpswDscUnavailable(
        arch=None,
        reason=IpswDscUnavailableReason.INVOCATION_FAILED,
        message=(
            f"ipsw extract failed for {extractor.ipsw_path} (default) with exit code 1: "
            "Error: failed to mount DMG /tmp/test.dmg"
        ),
    )


def test_ipsw_split_raises_detailed_error_when_split_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    extractor = _make_ipsw_extractor(tmp_path)
    extract_dir = extractor.processing_dir / "23E261__iPad15,7"
    extract_dir.mkdir()
    (extract_dir / "dyld_shared_cache_arm64e").touch()

    def fake_dyld_split(dsc: Path, output_dir: Path) -> CompletedProcess[bytes]:
        output_dir.mkdir(parents=True, exist_ok=True)
        (output_dir / "partial").touch()
        return CompletedProcess(args=[], returncode=1, stdout=b"split stdout", stderr=b"split stderr")

    monkeypatch.setattr("symx.ipsw.extract.dyld_split", fake_dyld_split)

    with pytest.raises(IpswExtractError, match="ipsw dyld split failed") as exc_info:
        extractor._ipsw_split(extract_dir, _direct_attempt(extractor), SplitArchiveStaging())

    message = str(exc_info.value)
    assert message == f"ipsw dyld split failed for {extract_dir / 'dyld_shared_cache_arm64e'}"


def test_ipsw_symsort_raises_detailed_error_when_symsorter_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    extractor = _make_ipsw_extractor(tmp_path)
    split_dir = extractor.processing_dir / "split_out"
    split_dir.mkdir()
    (split_dir / "binary").touch()

    def fake_symsort(
        output_dir: Path, prefix: str, bundle_id: str, split_dir: Path, ignore_errors: bool = False
    ) -> CompletedProcess[bytes]:
        return CompletedProcess(args=[], returncode=1, stdout=b"symsort stdout", stderr=b"symsort stderr")

    monkeypatch.setattr("symx.ipsw.extract.symsort", fake_symsort)

    with pytest.raises(IpswExtractError, match="Symsorter failed for bundle") as exc_info:
        extractor._symsort(split_dir)

    message = str(exc_info.value)
    assert message == f"Symsorter failed for bundle {extractor.bundle_id}"
