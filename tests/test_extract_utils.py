"""
Tests for extraction utility functions.

These are pure functions or functions with minimal I/O that support
the OTA and IPSW extraction workflows.
"""

import json
import plistlib
import signal
import subprocess
import zipfile
from collections.abc import Callable, Generator
from contextlib import contextmanager
from pathlib import Path
from subprocess import CompletedProcess

import pytest

from symx.diagnostics import (
    MAX_SUBPROCESS_OUTPUT_CHARS,
    filter_ipsw_usage,
    ipsw_command_data,
    truncate_text,
)
from symx.directory_archive import SplitArchiveStaging
from symx.model import MACOS_DSC_ARCHITECTURES, Arch
from tests.test_ipsw_systemos_images import ToolHarness, make_request, identity, COMMON
from symx.ipsw import extract as ipsw_extract
from symx.ipsw.materialization import (
    IpswDscMaterialized,
    IpswDscNotPresent,
    IpswDscUnavailable,
    IpswDscUnavailableReason,
)
from symx.ipsw.model import IpswPlatform
from symx.ipsw.image_plan import (
    ImageKind,
    IpswImageTarget,
    IpswDscAttemptRequest,
    build_extraction_plan,
    macos_dsc_architectures,
)
from symx.ipsw.extract import (
    IpswExtractionRequest,
    IpswExtractError,
    IpswExtractTimeoutError,
    _IpswExtractionRun,
    _directory_tree_delta,
    _directory_tree_stats,
    _parse_symsorter_summary,
    generate_bundle_id,
    inspect_ipsw_product_metadata,
    map_platform_to_prefix,
)
from symx.ota.model.ipsw_report import OtaDscReport
from symx.ota.model.materialization import (
    OtaDscMaterializationError,
    OtaDscMaterializationRequest,
    OtaDscMaterializationResult,
    OtaDscNotPresent,
    OtaDscProcessTerminatedError,
    OtaDscProtocolError,
    OtaDscSource,
    OtaDscUnavailable,
    OtaDscUnavailableReason,
)
from symx.ota.model import (
    DSCSearchResult,
    OtaClassification,
    OtaClassificationEvidence,
    OtaExtractError,
    OtaExtractionRequest,
    OtaExtractionSkipped,
    OtaExtractionSkipReason,
    OtaSymbolsExtracted,
)
from symx.tools import symsort as tool_symsort
from symx.ota.extract import (
    _classify_ota,
    _classify_ota_evidence,
    _collect_ota_classification_evidence,
    _dsc_entries_from_ipsw_listing,
    _probe_payload_dsc_inventory,
    _symsort_split_results,
    extract_ota,
    extract_symbols,
    split_dsc,
)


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


# --- split_dsc tests ---


def make_splitter(return_codes: list[int]):
    """Create a mock splitter that returns specified return codes in sequence."""
    codes = iter(return_codes)

    def splitter(dsc: Path, output_dir: Path) -> CompletedProcess[bytes]:
        return CompletedProcess(args=[], returncode=next(codes), stdout=b"", stderr=b"")

    return splitter


def test_split_dsc_all_succeed() -> None:
    search_results = [
        DSCSearchResult(arch=Arch.ARM64E, artifact=Path("/dsc1"), split_dir=Path("/out1")),
        DSCSearchResult(arch=Arch.ARM64, artifact=Path("/dsc2"), split_dir=Path("/out2")),
    ]

    result = split_dsc(search_results, splitter=make_splitter([0, 0]))

    assert result == [Path("/out1"), Path("/out2")]


def test_split_dsc_partial_failure() -> None:
    """If some splits fail, return only successful ones."""
    search_results = [
        DSCSearchResult(arch=Arch.ARM64E, artifact=Path("/dsc1"), split_dir=Path("/out1")),
        DSCSearchResult(arch=Arch.ARM64, artifact=Path("/dsc2"), split_dir=Path("/out2")),
    ]

    result = split_dsc(search_results, splitter=make_splitter([1, 0]))  # First fails

    assert result == [Path("/out2")]


def test_split_dsc_all_fail_raises() -> None:
    """If all splits fail, raise OtaExtractError."""
    search_results = [
        DSCSearchResult(arch=Arch.ARM64E, artifact=Path("/dsc1"), split_dir=Path("/out1")),
        DSCSearchResult(arch=Arch.ARM64, artifact=Path("/dsc2"), split_dir=Path("/out2")),
    ]

    with pytest.raises(OtaExtractError, match="Split failed for all"):
        split_dsc(search_results, splitter=make_splitter([1, 1]))


def test_split_dsc_empty_input_raises() -> None:
    """Empty input should raise since no splits succeed."""
    with pytest.raises(OtaExtractError):
        split_dsc([], splitter=make_splitter([]))


# --- OTA symsort tests ---


def test_tool_symsort_accepts_multiple_input_directories(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    split_dirs = [tmp_path / "split_arm64e", tmp_path / "split_x86_64"]
    calls: list[list[str | Path]] = []

    def fake_run(args: list[str | Path], capture_output: bool) -> CompletedProcess[bytes]:
        calls.append(args)
        return CompletedProcess(args=args, returncode=0, stdout=b"", stderr=b"")

    monkeypatch.setattr("symx.tools.subprocess.run", fake_run)

    output_dir = tmp_path / "symbols"
    result = tool_symsort(output_dir, "macos", "ota_test", split_dirs)

    assert result.returncode == 0
    assert calls == [
        [
            "./symsorter",
            "-zz",
            "-o",
            output_dir,
            "--prefix",
            "macos",
            "--bundle-id",
            "ota_test",
            *split_dirs,
        ]
    ]


def test_symsort_split_results_processes_all_architectures_together(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    split_dirs = [tmp_path / "split_arm64e", tmp_path / "split_x86_64"]
    common_symsort_inputs: list[Path | list[Path]] = []

    def fake_common_symsort(
        output_dir: Path,
        prefix: str,
        bundle_id: str,
        input_paths: Path | list[Path],
    ) -> CompletedProcess[bytes]:
        common_symsort_inputs.append(input_paths)
        return CompletedProcess(args=[], returncode=0, stdout=b"", stderr=b"")

    monkeypatch.setattr("symx.ota.extract.common_symsort", fake_common_symsort)

    symbol_dir = tmp_path / "symbols" / "ota_test"
    assert _symsort_split_results(split_dirs, "macos", "ota_test", tmp_path) == [symbol_dir]
    assert common_symsort_inputs == [split_dirs]


# --- extract_ota tests ---


def _ota_materialization_request(
    tmp_path: Path,
    requested_arch: Arch | None = None,
) -> OtaDscMaterializationRequest:
    artifact = tmp_path / "test.ota"
    artifact.touch()
    return OtaDscMaterializationRequest(
        local_ota=artifact,
        output_root=tmp_path / "materialized",
        platform="macos",
        version="15.7.7",
        build="24G720",
        bundle_id="ota_test",
        requested_arch=requested_arch,
    )


def _ota_dsc_report(
    *,
    complete: bool,
    files: list[dict[str, str]],
    errors: list[dict[str, str]] | None = None,
    schema_version: int = 1,
) -> bytes:
    return json.dumps(
        {
            "schema_version": schema_version,
            "complete": complete,
            "files": files,
            "errors": errors or [],
        }
    ).encode()


def _touch_reported_file(output_root: Path, relative_path: str) -> Path:
    path = output_root / relative_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch()
    return path


def test_ota_dsc_report_retains_additive_failure_phases() -> None:
    report = OtaDscReport.model_validate_json(
        _ota_dsc_report(
            complete=False,
            files=[],
            errors=[{"phase": "future-phase", "source": "payloadv2", "message": "diagnostic only"}],
        )
    )

    assert report.errors[0].phase == "future-phase"


def test_extract_ota_uses_one_structured_dyld_materialization(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    request = _ota_materialization_request(tmp_path)
    primary_path = "24G720__MacOS/System/Library/dyld/dyld_shared_cache_arm64e"
    subcache_path = f"{primary_path}.01"
    driverkit_path = "24G720__MacOS/System/DriverKit/System/Library/dyld/dyld_shared_cache_arm64e"
    for path in (primary_path, subcache_path, driverkit_path):
        _touch_reported_file(request.output_root, path)

    files = [
        {"path": primary_path, "arch": "arm64e", "source": "cryptex-system-arm64e"},
        {"path": subcache_path, "arch": "arm64e", "source": "cryptex-system-arm64e"},
        {"path": driverkit_path, "arch": "arm64e", "source": "cryptex-system-arm64e"},
    ]
    calls: list[list[str]] = []

    def fake_run(args: list[str], *, stdin: int, capture_output: bool) -> CompletedProcess[bytes]:
        calls.append(args)
        assert stdin == subprocess.DEVNULL
        assert capture_output is True
        return CompletedProcess(args=args, returncode=0, stdout=_ota_dsc_report(complete=True, files=files), stderr=b"")

    monkeypatch.setattr("symx.ota.extract.subprocess.run", fake_run)

    result = extract_ota(request)

    assert isinstance(result, OtaDscMaterializationResult)
    assert [(dsc.arch, dsc.artifact) for dsc in result.dscs] == [(Arch.ARM64E, request.output_root / primary_path)]
    assert calls == [
        [
            "ipsw",
            "--no-color",
            "ota",
            "extract",
            str(request.local_ota),
            "--dyld",
            "--json",
            "--output",
            str(request.output_root),
        ]
    ]


def test_extract_ota_requests_exactly_one_architecture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    request = _ota_materialization_request(tmp_path, Arch.X86_64)
    primary_path = "24G720__MacOS/System/Library/dyld/dyld_shared_cache_x86_64"
    _touch_reported_file(request.output_root, primary_path)
    calls: list[list[str]] = []

    def fake_run(args: list[str], *, stdin: int, capture_output: bool) -> CompletedProcess[bytes]:
        calls.append(args)
        return CompletedProcess(
            args=args,
            returncode=0,
            stdout=_ota_dsc_report(
                complete=True,
                files=[
                    {
                        "path": primary_path,
                        "arch": "x86_64",
                        "source": "cryptex-system-arm64e",
                    }
                ],
            ),
            stderr=b"",
        )

    monkeypatch.setattr("symx.ota.extract.subprocess.run", fake_run)

    result = extract_ota(request)

    assert isinstance(result, OtaDscMaterializationResult)
    assert result.dscs == (OtaDscSource(arch=Arch.X86_64, artifact=request.output_root / primary_path),)
    assert calls == [
        [
            "ipsw",
            "--no-color",
            "ota",
            "extract",
            str(request.local_ota),
            "--dyld",
            "--dyld-arch",
            "x86_64",
            "--json",
            "--output",
            str(request.output_root),
        ]
    ]


def test_extract_ota_returns_clean_requested_arch_absence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    request = _ota_materialization_request(tmp_path, Arch.X86_64H)
    report = _ota_dsc_report(
        complete=False,
        files=[],
        errors=[
            {
                "phase": "dsc-discovery",
                "source": "",
                "message": "free-form text is not used for classification",
            }
        ],
    )
    monkeypatch.setattr(
        "symx.ota.extract.subprocess.run",
        lambda args, *, stdin, capture_output: CompletedProcess(
            args=args,
            returncode=1,
            stdout=report,
            stderr=b"",
        ),
    )

    result = extract_ota(request)

    assert isinstance(result, OtaDscNotPresent)
    assert result.arch == Arch.X86_64H
    assert result.report.files == []


def test_extract_ota_returns_unavailable_for_source_attributed_requested_arch_absence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    request = _ota_materialization_request(tmp_path, Arch.X86_64H)
    report = _ota_dsc_report(
        complete=False,
        files=[],
        errors=[{"phase": "dsc-discovery", "source": "cryptex-system-x86_64", "message": "walk failed"}],
    )
    monkeypatch.setattr(
        "symx.ota.extract.subprocess.run",
        lambda args, *, stdin, capture_output: CompletedProcess(
            args=args,
            returncode=1,
            stdout=report,
            stderr=b"",
        ),
    )

    result = extract_ota(request)

    assert isinstance(result, OtaDscUnavailable)
    assert result.reason == OtaDscUnavailableReason.INCOMPLETE
    assert "incomplete" in result.message


def test_extract_ota_returns_incomplete_report_without_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    request = _ota_materialization_request(tmp_path)
    calls: list[list[str]] = []
    report = _ota_dsc_report(
        complete=False,
        files=[],
        errors=[{"phase": "dsc-discovery", "source": "", "message": "no caches"}],
    )

    def fake_run(args: list[str], *, stdin: int, capture_output: bool) -> CompletedProcess[bytes]:
        calls.append(args)
        return CompletedProcess(args=args, returncode=1, stdout=report, stderr=b"human diagnostic")

    monkeypatch.setattr("symx.ota.extract.subprocess.run", fake_run)

    result = extract_ota(request)

    assert isinstance(result, OtaDscUnavailable)
    assert result.reason == OtaDscUnavailableReason.INCOMPLETE
    assert "incomplete" in result.message and "exit code 1" in result.message
    assert result.report.errors[0].phase == "dsc-discovery"
    assert len(calls) == 1
    assert "--json" in calls[0]


def test_extract_ota_rejects_partial_report_before_split(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    request = _ota_materialization_request(tmp_path)
    primary_path = "24G720__MacOS/System/Library/dyld/dyld_shared_cache_arm64e"
    _touch_reported_file(request.output_root, primary_path)
    report = _ota_dsc_report(
        complete=False,
        files=[{"path": primary_path, "arch": "arm64e", "source": "payloadv2"}],
        errors=[{"phase": "payload-extract", "source": "payloadv2", "message": "one source failed"}],
    )

    monkeypatch.setattr(
        "symx.ota.extract.subprocess.run",
        lambda args, *, stdin, capture_output: CompletedProcess(args=args, returncode=1, stdout=report, stderr=b""),
    )

    result = extract_ota(request)

    assert isinstance(result, OtaDscUnavailable)
    assert result.reason == OtaDscUnavailableReason.INCOMPLETE
    assert "incomplete" in result.message


@pytest.mark.parametrize(
    ("report", "error_match"),
    [
        (_ota_dsc_report(complete=True, files=[], schema_version=2), "schema-1 JSON report"),
        (
            json.dumps({"schema_version": 1, "complete": True, "files": [], "errors": [], "unexpected": True}).encode(),
            "schema-1 JSON report",
        ),
        (b"not json", "schema-1 JSON report"),
        (b"", "schema-1 JSON report"),
    ],
)
@pytest.mark.parametrize("returncode", [0, 1, 137])
def test_extract_ota_rejects_invalid_report_schema(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    report: bytes,
    error_match: str,
    returncode: int,
) -> None:
    request = _ota_materialization_request(tmp_path)
    monkeypatch.setattr(
        "symx.ota.extract.subprocess.run",
        lambda args, *, stdin, capture_output: CompletedProcess(
            args=args, returncode=returncode, stdout=report, stderr=b"bad"
        ),
    )

    with pytest.raises(OtaDscProtocolError, match=error_match):
        extract_ota(request)


@pytest.mark.parametrize(
    "signal_number, signal_name", [(signal.SIGKILL, "SIGKILL"), (signal.SIGTERM, "SIGTERM"), (127, "SIG127")]
)
@pytest.mark.parametrize("stdout", [b"", b'{"partial":', _ota_dsc_report(complete=True, files=[])])
def test_extract_ota_rejects_terminated_process_before_parsing_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, signal_number: int, signal_name: str, stdout: bytes
) -> None:
    request = _ota_materialization_request(tmp_path)
    monkeypatch.setattr(
        "symx.ota.extract.subprocess.run",
        lambda args, *, stdin, capture_output: CompletedProcess(
            args=args,
            returncode=-signal_number,
            stdout=stdout,
            stderr=b"RawImagePatch returned -1",
        ),
    )

    def unexpected_parse(*args: object) -> OtaDscReport:
        raise AssertionError("JSON parsing must not run after subprocess signal termination")

    monkeypatch.setattr("symx.ota.extract._parse_ota_dsc_report", unexpected_parse)

    with pytest.raises(OtaDscProcessTerminatedError) as exc_info:
        extract_ota(request)

    error = exc_info.value
    assert error.signal_number == signal_number
    assert error.signal_name == signal_name
    assert signal_name in str(error)
    assert "RawImagePatch returned -1" in str(error)


@pytest.mark.parametrize("stderr", [None, b"", b"bad UTF-8: \xff", b"x" * 20_000])
def test_materializer_termination_retains_only_bounded_stderr(stderr: bytes | None) -> None:
    error = OtaDscProcessTerminatedError(signal.SIGKILL, stderr)

    assert error.stderr == truncate_text(stderr)
    assert (error.stderr or "<empty stderr>") in str(error)
    assert len(str(error)) < MAX_SUBPROCESS_OUTPUT_CHARS + 200
    assert not isinstance(error, OtaDscProtocolError)


@pytest.mark.parametrize("platform", ["macos", "ios"])
def test_extract_symbols_cleans_partial_materialization_after_termination(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, platform: str
) -> None:
    artifact = tmp_path / "test.ota"
    artifact.write_bytes(b"caller-owned OTA")
    request = OtaExtractionRequest(
        local_ota=artifact,
        work_dir=tmp_path / "work",
        platform=platform,
        version="27.2",
        build="26B5086k",
        bundle_id="ota_test",
    )
    output_roots: list[Path] = []

    def fake_run(args: list[str], *, stdin: int, capture_output: bool) -> CompletedProcess[bytes]:
        output_root = Path(args[args.index("--output") + 1])
        output_roots.append(output_root)
        (output_root / "partial-dsc").write_bytes(b"partial")
        return CompletedProcess(args=args, returncode=-signal.SIGKILL, stdout=b"", stderr=b"")

    monkeypatch.setattr("symx.ota.extract.subprocess.run", fake_run)
    monkeypatch.setattr("symx.ota.extract.split_dsc", lambda *args: pytest.fail("must not split after termination"))
    monkeypatch.setattr(
        "symx.ota.extract._classify_ota", lambda *args: pytest.fail("must not classify after termination")
    )

    with pytest.raises(OtaDscProcessTerminatedError):
        extract_symbols(request)

    assert len(output_roots) == 1
    assert not output_roots[0].exists()
    assert artifact.read_bytes() == b"caller-owned OTA"


def test_extract_ota_rejects_report_process_disagreement(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    request = _ota_materialization_request(tmp_path)
    primary_path = "24G720__MacOS/System/Library/dyld/dyld_shared_cache_arm64e"
    _touch_reported_file(request.output_root, primary_path)
    report = _ota_dsc_report(
        complete=True,
        files=[{"path": primary_path, "arch": "arm64e", "source": "ota-asset"}],
    )
    monkeypatch.setattr(
        "symx.ota.extract.subprocess.run",
        lambda args, *, stdin, capture_output: CompletedProcess(args=args, returncode=1, stdout=report, stderr=b""),
    )

    with pytest.raises(OtaDscProtocolError, match="completeness disagrees with exit code 1"):
        extract_ota(request)


@pytest.mark.parametrize("reported_path", ["../outside/dyld_shared_cache_arm64e", "/tmp/dyld_shared_cache_arm64e"])
def test_extract_ota_rejects_report_paths_outside_output_root(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    reported_path: str,
) -> None:
    request = _ota_materialization_request(tmp_path)
    report = _ota_dsc_report(
        complete=True,
        files=[{"path": reported_path, "arch": "arm64e", "source": "ota-asset"}],
    )
    monkeypatch.setattr(
        "symx.ota.extract.subprocess.run",
        lambda args, *, stdin, capture_output: CompletedProcess(args=args, returncode=0, stdout=report, stderr=b""),
    )

    with pytest.raises(OtaDscProtocolError, match="relative path beneath"):
        extract_ota(request)


def test_extract_ota_rejects_missing_reported_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    request = _ota_materialization_request(tmp_path)
    missing_path = "24G720__MacOS/System/Library/dyld/dyld_shared_cache_arm64e"
    report = _ota_dsc_report(
        complete=True,
        files=[{"path": missing_path, "arch": "arm64e", "source": "ota-asset"}],
    )
    monkeypatch.setattr(
        "symx.ota.extract.subprocess.run",
        lambda args, *, stdin, capture_output: CompletedProcess(args=args, returncode=0, stdout=report, stderr=b""),
    )

    with pytest.raises(OtaDscProtocolError, match="regular file"):
        extract_ota(request)


def test_extract_ota_rejects_reported_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    request = _ota_materialization_request(tmp_path)
    directory_path = "24G720__MacOS/System/Library/dyld/dyld_shared_cache_arm64e"
    (request.output_root / directory_path).mkdir(parents=True)
    report = _ota_dsc_report(
        complete=True,
        files=[{"path": directory_path, "arch": "arm64e", "source": "ota-asset"}],
    )
    monkeypatch.setattr(
        "symx.ota.extract.subprocess.run",
        lambda args, *, stdin, capture_output: CompletedProcess(args=args, returncode=0, stdout=report, stderr=b""),
    )

    with pytest.raises(OtaDscProtocolError, match="not a regular file"):
        extract_ota(request)


def test_extract_ota_rejects_reported_symlink(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    request = _ota_materialization_request(tmp_path)
    symlink_path = "24G720__MacOS/System/Library/dyld/dyld_shared_cache_arm64e"
    target = _touch_reported_file(request.output_root, f"{symlink_path}.target")
    (request.output_root / symlink_path).symlink_to(target.name)
    report = _ota_dsc_report(
        complete=True,
        files=[{"path": symlink_path, "arch": "arm64e", "source": "ota-asset"}],
    )
    monkeypatch.setattr(
        "symx.ota.extract.subprocess.run",
        lambda args, *, stdin, capture_output: CompletedProcess(args=args, returncode=0, stdout=report, stderr=b""),
    )

    with pytest.raises(OtaDscProtocolError, match="not a regular file"):
        extract_ota(request)


def test_extract_ota_rejects_duplicate_report_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    request = _ota_materialization_request(tmp_path)
    primary_path = "24G720__MacOS/System/Library/dyld/dyld_shared_cache_arm64e"
    _touch_reported_file(request.output_root, primary_path)
    entry = {"path": primary_path, "arch": "arm64e", "source": "ota-asset"}
    report = _ota_dsc_report(complete=True, files=[entry, entry])
    monkeypatch.setattr(
        "symx.ota.extract.subprocess.run",
        lambda args, *, stdin, capture_output: CompletedProcess(args=args, returncode=0, stdout=report, stderr=b""),
    )

    with pytest.raises(OtaDscProtocolError, match="duplicate path"):
        extract_ota(request)


def test_extract_ota_accepts_arm64e_x1_primary_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    request = _ota_materialization_request(tmp_path)
    arm64e_x1_path = "24R364__Watch8,3/System/Library/Caches/com.apple.dyld/dyld_shared_cache_arm64e_x1"
    _touch_reported_file(request.output_root, arm64e_x1_path)
    report = _ota_dsc_report(
        complete=True,
        files=[{"path": arm64e_x1_path, "arch": "arm64e_x1", "source": "ota-asset"}],
    )
    monkeypatch.setattr(
        "symx.ota.extract.subprocess.run",
        lambda args, *, stdin, capture_output: CompletedProcess(args=args, returncode=0, stdout=report, stderr=b""),
    )

    result = extract_ota(request)

    assert isinstance(result, OtaDscMaterializationResult)
    assert len(result.dscs) == 1
    assert result.dscs == (OtaDscSource(arch=Arch.ARM64E_X1, artifact=request.output_root / arm64e_x1_path),)


def test_extract_ota_accepts_x86_64h_primary_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    request = _ota_materialization_request(tmp_path, Arch.X86_64H)
    x86_64h_path = "24G720__MacOS/System/Library/dyld/dyld_shared_cache_x86_64h"
    _touch_reported_file(request.output_root, x86_64h_path)
    report = _ota_dsc_report(
        complete=True,
        files=[{"path": x86_64h_path, "arch": "x86_64h", "source": "cryptex-system-x86_64"}],
    )
    monkeypatch.setattr(
        "symx.ota.extract.subprocess.run",
        lambda args, *, stdin, capture_output: CompletedProcess(args=args, returncode=0, stdout=report, stderr=b""),
    )

    result = extract_ota(request)

    assert isinstance(result, OtaDscMaterializationResult)
    assert result.dscs == (OtaDscSource(arch=Arch.X86_64H, artifact=request.output_root / x86_64h_path),)


def test_extract_ota_rejects_architecture_mismatch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    request = _ota_materialization_request(tmp_path, Arch.X86_64)
    arm_path = "24G720__MacOS/System/Library/dyld/dyld_shared_cache_arm64e"
    _touch_reported_file(request.output_root, arm_path)
    report = _ota_dsc_report(
        complete=True,
        files=[{"path": arm_path, "arch": "arm64e", "source": "cryptex-system-arm64e"}],
    )
    monkeypatch.setattr(
        "symx.ota.extract.subprocess.run",
        lambda args, *, stdin, capture_output: CompletedProcess(args=args, returncode=0, stdout=report, stderr=b""),
    )

    with pytest.raises(OtaDscProtocolError, match="reported architecture.*arm64e.*requested architecture x86_64"):
        extract_ota(request)


def test_extract_symbols_non_macos_splits_only_validated_report_sources(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    request = OtaExtractionRequest(
        local_ota=tmp_path / "test.ota",
        work_dir=tmp_path / "work",
        platform="ios",
        version="15.7.7",
        build="24G720",
        bundle_id="ota_test",
    )
    request.local_ota.touch()
    captured_search_results: list[DSCSearchResult] = []

    def fake_run(args: list[str], *, stdin: int, capture_output: bool) -> CompletedProcess[bytes]:
        output_root = Path(args[args.index("--output") + 1])
        primary_path = "24G720__MacOS/System/Library/dyld/dyld_shared_cache_arm64e"
        _touch_reported_file(output_root, primary_path)
        report = _ota_dsc_report(
            complete=True,
            files=[{"path": primary_path, "arch": "arm64e", "source": "cryptex-system-arm64e"}],
        )
        return CompletedProcess(args=args, returncode=0, stdout=report, stderr=b"")

    def fake_split(search_results: list[DSCSearchResult]) -> list[Path]:
        captured_search_results.extend(search_results)
        return [tmp_path / "split"]

    monkeypatch.setattr("symx.ota.extract.subprocess.run", fake_run)
    monkeypatch.setattr("symx.ota.extract.split_dsc", fake_split)
    monkeypatch.setattr(
        "symx.ota.extract._symsort_split_results",
        lambda split_dirs, platform, bundle_id, output_dir: [tmp_path / "symbols"],
    )

    result = extract_symbols(request)

    assert isinstance(result, OtaSymbolsExtracted)
    assert result.symbol_dirs == (tmp_path / "symbols",)
    assert len(captured_search_results) == 1
    assert captured_search_results[0].arch == Arch.ARM64E
    assert captured_search_results[0].artifact.name == "dyld_shared_cache_arm64e"
    assert captured_search_results[0].split_dir == request.work_dir / "split_symbols/15.7.7_24G720_arm64e"


def _arch_not_present(arch: Arch) -> OtaDscNotPresent:
    report = OtaDscReport.model_validate_json(
        _ota_dsc_report(
            complete=False,
            files=[],
            errors=[{"phase": "dsc-discovery", "source": "", "message": "not found"}],
        )
    )
    return OtaDscNotPresent(arch=arch, report=report)


def test_extract_symbols_processes_macos_architectures_sequentially(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    artifact = tmp_path / "test.ota"
    artifact.touch()
    request = OtaExtractionRequest(
        local_ota=artifact,
        work_dir=tmp_path / "work",
        platform="macos",
        version="26.6.1",
        build="25G76",
        bundle_id="ota_test",
    )
    attempts: list[Arch] = []
    materialization_roots: list[Path] = []
    split_arches: list[Arch] = []
    symsort_inputs: list[list[Path]] = []

    def fake_extract(
        materialization_request: OtaDscMaterializationRequest,
    ) -> OtaDscMaterializationResult | OtaDscNotPresent:
        assert materialization_request.requested_arch is not None
        assert all(not root.exists() for root in materialization_roots)
        arch = materialization_request.requested_arch
        attempts.append(arch)
        materialization_roots.append(materialization_request.output_root)
        if arch == Arch.X86_64:
            return _arch_not_present(arch)
        dsc = materialization_request.output_root / f"dyld_shared_cache_{arch}"
        dsc.touch()
        return OtaDscMaterializationResult(dscs=(OtaDscSource(arch=arch, artifact=dsc),))

    def fake_split(search_results: list[DSCSearchResult]) -> list[Path]:
        assert len(search_results) == 1
        result = search_results[0]
        split_arches.append(result.arch)
        result.split_dir.mkdir(parents=True)
        return [result.split_dir]

    def fake_compress(directory: Path) -> Path:
        archive = directory.parent / f"{directory.name}.tar.zst"
        directory.rmdir()
        archive.write_bytes(b"archive")
        return archive

    def fake_decompress(archive: Path, target: Path) -> None:
        assert archive.is_file()
        target.mkdir(parents=True)

    def fake_symsort(split_dirs: list[Path], platform: str, bundle_id: str, output_dir: Path) -> list[Path]:
        assert platform == "macos"
        assert bundle_id == request.bundle_id
        assert all(split_dir.is_dir() for split_dir in split_dirs)
        symsort_inputs.append(split_dirs)
        return [output_dir / "symbols" / bundle_id]

    monkeypatch.setattr("symx.ota.extract.extract_ota", fake_extract)
    monkeypatch.setattr("symx.ota.extract.split_dsc", fake_split)
    monkeypatch.setattr("symx.directory_archive.compress_directory", fake_compress)
    monkeypatch.setattr("symx.directory_archive.decompress_archive", fake_decompress)
    monkeypatch.setattr("symx.ota.extract._symsort_split_results", fake_symsort)

    result = extract_symbols(request)

    assert isinstance(result, OtaSymbolsExtracted)
    assert result.symbol_dirs == (request.work_dir / "symbols" / request.bundle_id,)
    assert attempts == list(MACOS_DSC_ARCHITECTURES)
    assert split_arches == [Arch.ARM64E, Arch.ARM64E_X1, Arch.X86_64H]
    assert len(symsort_inputs) == 1
    assert [path.name for path in symsort_inputs[0]] == [
        "26.6.1_25G76_arm64e",
        "26.6.1_25G76_arm64e_x1",
        "26.6.1_25G76_x86_64h",
    ]
    assert all(not root.exists() for root in materialization_roots)
    assert all(not path.exists() for path in symsort_inputs[0])
    assert artifact.exists()


@pytest.mark.parametrize("terminated", [False, True])
def test_extract_symbols_macos_real_failure_after_success_is_not_masked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, terminated: bool
) -> None:
    artifact = tmp_path / "test.ota"
    artifact.touch()
    request = OtaExtractionRequest(
        local_ota=artifact,
        work_dir=tmp_path / "work",
        platform="macos",
        version="26.6.1",
        build="25G76",
        bundle_id="ota_test",
    )
    report = OtaDscReport.model_validate_json(
        _ota_dsc_report(
            complete=False,
            files=[],
            errors=[{"phase": "mount", "source": "cryptex-system-x86_64", "message": "failed"}],
        )
    )
    unavailable = OtaDscUnavailable(
        reason=OtaDscUnavailableReason.INCOMPLETE,
        report=report,
        message="x86_64 failed",
    )
    split_dir: Path | None = None

    def fake_extract(
        materialization_request: OtaDscMaterializationRequest,
    ) -> OtaDscMaterializationResult | OtaDscNotPresent | OtaDscUnavailable:
        arch = materialization_request.requested_arch
        if arch == Arch.X86_64:
            if terminated:
                raise OtaDscProcessTerminatedError(signal.SIGTERM)
            return unavailable
        if arch == Arch.ARM64E_X1:
            return _arch_not_present(arch)
        assert arch == Arch.ARM64E
        dsc = materialization_request.output_root / "dyld_shared_cache_arm64e"
        dsc.touch()
        return OtaDscMaterializationResult(dscs=(OtaDscSource(arch=arch, artifact=dsc),))

    def fake_split(search_results: list[DSCSearchResult]) -> list[Path]:
        nonlocal split_dir
        split_dir = search_results[0].split_dir
        split_dir.mkdir(parents=True)
        return [split_dir]

    def fake_compress(directory: Path) -> Path:
        archive = directory.parent / f"{directory.name}.tar.zst"
        directory.rmdir()
        archive.write_bytes(b"archive")
        return archive

    monkeypatch.setattr("symx.ota.extract.extract_ota", fake_extract)
    monkeypatch.setattr("symx.ota.extract.split_dsc", fake_split)
    monkeypatch.setattr("symx.directory_archive.compress_directory", fake_compress)
    monkeypatch.setattr(
        "symx.ota.extract._symsort_split_results",
        lambda *args: pytest.fail("symsort must not run after a later architecture fails"),
    )

    expected_error = OtaDscProcessTerminatedError if terminated else OtaDscMaterializationError
    with pytest.raises(expected_error) as exc_info:
        extract_symbols(request)

    if isinstance(exc_info.value, OtaDscMaterializationError):
        assert exc_info.value.unavailable is unavailable
    assert split_dir is not None and not split_dir.exists()
    assert not list(request.work_dir.glob("**/*.tar.zst"))
    assert artifact.exists()


def test_extract_symbols_macos_classifies_once_when_all_architectures_are_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    artifact = tmp_path / "test.ota"
    artifact.touch()
    request = OtaExtractionRequest(
        local_ota=artifact,
        work_dir=tmp_path / "work",
        platform="macos",
        version="26.6.1",
        build="25G76",
        bundle_id="ota_test",
    )
    attempts: list[Arch] = []
    classified: list[OtaExtractionRequest] = []

    def fake_extract(materialization_request: OtaDscMaterializationRequest) -> OtaDscNotPresent:
        arch = materialization_request.requested_arch
        assert arch is not None
        attempts.append(arch)
        return _arch_not_present(arch)

    def fake_classify(classification_request: OtaExtractionRequest) -> OtaClassification:
        classified.append(classification_request)
        return OtaClassification.RECOVERY

    monkeypatch.setattr("symx.ota.extract.extract_ota", fake_extract)
    monkeypatch.setattr("symx.ota.extract._classify_ota", fake_classify)
    monkeypatch.setattr(
        "symx.ota.extract.split_dsc",
        lambda *args: pytest.fail("absent architectures must not be split"),
    )

    result = extract_symbols(request)

    assert result == OtaExtractionSkipped(reason=OtaExtractionSkipReason.RECOVERY)
    assert attempts == list(MACOS_DSC_ARCHITECTURES)
    assert classified == [request]
    assert artifact.exists()


def test_extract_symbols_deletes_workflow_owned_ota_before_final_symsort(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    artifact = tmp_path / "test.ota"
    artifact.touch()
    request = OtaExtractionRequest(
        local_ota=artifact,
        work_dir=tmp_path / "work",
        platform="macos",
        version="26.6.1",
        build="25G76",
        bundle_id="ota_test",
        owns_local_ota=True,
    )

    def fake_extract(
        materialization_request: OtaDscMaterializationRequest,
    ) -> OtaDscMaterializationResult | OtaDscNotPresent:
        arch = materialization_request.requested_arch
        assert arch is not None
        if arch != Arch.ARM64E:
            return _arch_not_present(arch)
        dsc = materialization_request.output_root / "dyld_shared_cache_arm64e"
        dsc.touch()
        return OtaDscMaterializationResult(dscs=(OtaDscSource(arch=arch, artifact=dsc),))

    def fake_split(search_results: list[DSCSearchResult]) -> list[Path]:
        split_dir = search_results[0].split_dir
        split_dir.mkdir(parents=True)
        return [split_dir]

    def fake_compress(directory: Path) -> Path:
        archive = directory.parent / f"{directory.name}.tar.zst"
        directory.rmdir()
        archive.write_bytes(b"archive")
        return archive

    def fake_decompress(archive: Path, target: Path) -> None:
        target.mkdir(parents=True)

    def fake_symsort(split_dirs: list[Path], platform: str, bundle_id: str, output_dir: Path) -> list[Path]:
        assert not artifact.exists()
        return [output_dir / "symbols" / bundle_id]

    monkeypatch.setattr("symx.ota.extract.extract_ota", fake_extract)
    monkeypatch.setattr("symx.ota.extract.split_dsc", fake_split)
    monkeypatch.setattr("symx.directory_archive.compress_directory", fake_compress)
    monkeypatch.setattr("symx.directory_archive.decompress_archive", fake_decompress)
    monkeypatch.setattr("symx.ota.extract._symsort_split_results", fake_symsort)

    extract_symbols(request)

    assert not artifact.exists()


def test_probe_payload_dsc_inventory_uses_zip_inventory_without_materializing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    artifact = Path("/tmp/test.zip")

    monkeypatch.setattr("symx.ota.extract._ota_is_zip_archive", lambda artifact: True)
    monkeypatch.setattr(
        "symx.ota.extract._read_post_bom_dsc_matches",
        lambda artifact: ["System/Library/Caches/com.apple.dyld/dyld_shared_cache_armv7k"],
    )
    monkeypatch.setattr(
        "symx.ota.extract._payload_entry_names",
        lambda artifact: ["AssetData/payloadv2/payload.000", "AssetData/payloadv2/payload.001"],
    )
    monkeypatch.setattr(
        "symx.ota.extract.subprocess.run",
        lambda *args, **kwargs: pytest.fail("the failure probe must not materialize payload files"),
    )

    assert _probe_payload_dsc_inventory(artifact) is None


def test_probe_payload_dsc_inventory_keeps_zip_bom_evidence_without_payload_members(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    artifact = Path("/tmp/test.zip")
    span_data: dict[str, object] = {}

    class RecordingSpan:
        def set_attribute(self, key: str, value: object) -> None:
            span_data[key] = value

    @contextmanager
    def recording_span(*args: object, **kwargs: object) -> Generator[RecordingSpan]:
        yield RecordingSpan()

    monkeypatch.setattr("symx.ota.extract.sentry_sdk.start_span", recording_span)
    monkeypatch.setattr("symx.ota.extract._ota_is_zip_archive", lambda artifact: True)
    monkeypatch.setattr(
        "symx.ota.extract._read_post_bom_dsc_matches",
        lambda artifact: ["System/Library/Caches/com.apple.dyld/dyld_shared_cache_arm64e"],
    )
    monkeypatch.setattr("symx.ota.extract._payload_entry_names", lambda artifact: [])

    assert _probe_payload_dsc_inventory(artifact) is None
    assert span_data["dsc_referenced"] is True
    assert span_data["payload_member_count"] == 0


def test_dsc_entries_from_ipsw_listing_parses_payload_and_bom_listing() -> None:
    listing = (
        "\n"
        "- [ PAYLOAD FILES    ] --------------------------------------------------\n"
        "\x1b[34m\x1b[1m   •\x1b[22m "
        "System/Library/Caches/com.apple.dyld/dyld_shared_cache_arm64e\x1b[0m\n"
        "- [ BOM FILES        ] --------------------------------------------------\n"
        "      (OTA might not actually contain all these files if it is a partial update file)\n"
        "\x1b[94m-rwxr-xr-x\x1b[0m "
        "\x1b[2m2026-07-03T05:47:41+02:00\x1b[22m "
        "\x1b[96m23 MB\x1b[0m   "
        "\x1b[1mSystem/DriverKit/System/Library/dyld/dyld_shared_cache_arm64e\x1b[22m\n"
        "-rwxr-xr-x 2026-07-03T05:47:41+02:00 131 MB  "
        "System/Library/Caches/com.apple.dyld/dyld_shared_cache_arm64e.01\n"
        "System/Library/Other/file\n"
    )

    assert _dsc_entries_from_ipsw_listing(listing) == [
        "System/Library/Caches/com.apple.dyld/dyld_shared_cache_arm64e",
        "System/DriverKit/System/Library/dyld/dyld_shared_cache_arm64e",
        "System/Library/Caches/com.apple.dyld/dyld_shared_cache_arm64e.01",
    ]


def test_probe_payload_dsc_inventory_records_aea_dsc_listing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    artifact = Path("/tmp/test.aea")

    monkeypatch.setattr("symx.ota.extract._ota_is_zip_archive", lambda artifact: False)
    monkeypatch.setattr("symx.ota.extract._ota_is_aea_archive", lambda artifact: True)
    monkeypatch.setattr(
        "symx.ota.extract._probe_aea_payload_listing_for_dsc",
        lambda artifact: {
            "returncode": 0,
            "stdout": "System/Library/Caches/com.apple.dyld/dyld_shared_cache_arm64e",
            "stderr": None,
            "dsc_entries": ["System/Library/Caches/com.apple.dyld/dyld_shared_cache_arm64e"],
        },
    )

    assert _probe_payload_dsc_inventory(artifact) is None


def test_probe_payload_dsc_inventory_records_aea_bom_dsc_references(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    artifact = Path("/tmp/test.aea")

    monkeypatch.setattr("symx.ota.extract._ota_is_zip_archive", lambda artifact: False)
    monkeypatch.setattr("symx.ota.extract._ota_is_aea_archive", lambda artifact: True)
    monkeypatch.setattr(
        "symx.ota.extract._probe_aea_payload_listing_for_dsc",
        lambda artifact: {
            "returncode": 1,
            "stdout": "- [ PAYLOAD FILES    ] --------------------------------------------------",
            "stderr": "Invalid/non-supported archive stream",
            "dsc_entries": [],
        },
    )
    monkeypatch.setattr(
        "symx.ota.extract._probe_aea_bom_listing_for_dsc",
        lambda artifact: {
            "returncode": 0,
            "stdout": "System/Library/Caches/com.apple.dyld/dyld_shared_cache_arm64e",
            "stderr": None,
            "dsc_entries": ["System/Library/Caches/com.apple.dyld/dyld_shared_cache_arm64e"],
        },
    )

    assert _probe_payload_dsc_inventory(artifact) is None


def test_probe_payload_dsc_inventory_handles_aea_without_dsc_references(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    artifact = Path("/tmp/test.aea")

    monkeypatch.setattr("symx.ota.extract._ota_is_zip_archive", lambda artifact: False)
    monkeypatch.setattr("symx.ota.extract._ota_is_aea_archive", lambda artifact: True)
    monkeypatch.setattr(
        "symx.ota.extract._probe_aea_payload_listing_for_dsc",
        lambda artifact: {
            "returncode": 1,
            "stdout": "- [ PAYLOAD FILES    ] --------------------------------------------------",
            "stderr": "Invalid/non-supported archive stream",
            "dsc_entries": [],
        },
    )
    monkeypatch.setattr(
        "symx.ota.extract._probe_aea_bom_listing_for_dsc",
        lambda artifact: {
            "returncode": 0,
            "stdout": "- [ BOM FILES        ] --------------------------------------------------",
            "stderr": None,
            "dsc_entries": [],
        },
    )

    assert _probe_payload_dsc_inventory(artifact) is None


def test_extract_symbols_keeps_payload_extract_failure_as_materialization_error_when_dsc_is_referenced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    artifact = tmp_path / "test.aea"
    artifact.write_bytes(b"AEA1")
    request = OtaExtractionRequest(
        local_ota=artifact,
        work_dir=tmp_path / "work",
        platform="visionos",
        version="27.0",
        build="24M5316k",
        bundle_id="ota_test",
    )

    report = OtaDscReport.model_validate_json(
        _ota_dsc_report(
            complete=False,
            files=[],
            errors=[{"phase": "payload-extract", "source": "payloadv2", "message": "transient I/O failure"}],
        )
    )
    unavailable = OtaDscUnavailable(
        reason=OtaDscUnavailableReason.INCOMPLETE,
        report=report,
        message="OTA DSC materialization was incomplete",
    )
    monkeypatch.setattr("symx.ota.extract.extract_ota", lambda materialization_request: unavailable)
    monkeypatch.setattr(
        "symx.ota.extract._classify_ota",
        lambda artifact: pytest.fail("materialization-phase failures must not be reclassified"),
    )
    inventory_probes: list[Path] = []
    monkeypatch.setattr(
        "symx.ota.extract._probe_payload_dsc_inventory",
        lambda artifact: inventory_probes.append(artifact),
    )

    with pytest.raises(OtaDscMaterializationError) as exc_info:
        extract_symbols(request)

    assert exc_info.value.unavailable is unavailable
    assert inventory_probes == [artifact]


def test_classify_ota_evidence_recognizes_prerequisite_delta() -> None:
    evidence = OtaClassificationEvidence(
        platform="tvos",
        info_succeeded=True,
        prerequisite_build="24J5346a",
        is_recovery=False,
        metadata_source="test",
    )

    assert _classify_ota_evidence(evidence) == OtaClassification.DELTA


def test_classify_ota_evidence_recognizes_synced_delivery_delta() -> None:
    evidence = OtaClassificationEvidence(
        platform="tvos",
        info_succeeded=True,
        prerequisite_build=None,
        is_recovery=False,
        metadata_source="request-metadata",
        delivery="delta",
    )

    assert _classify_ota_evidence(evidence) == OtaClassification.DELTA


def test_classify_ota_evidence_recognizes_prerequisite_version_delta() -> None:
    evidence = OtaClassificationEvidence(
        platform="tvos",
        info_succeeded=True,
        prerequisite_build=None,
        is_recovery=False,
        metadata_source="request-metadata",
        prerequisite_version="26.0",
    )

    assert _classify_ota_evidence(evidence) == OtaClassification.DELTA


def test_classify_ota_evidence_uses_trusted_recovery_platform() -> None:
    evidence = OtaClassificationEvidence(
        platform="recovery",
        info_succeeded=False,
        prerequisite_build=None,
        is_recovery=False,
        metadata_source="test",
    )

    assert _classify_ota_evidence(evidence) == OtaClassification.RECOVERY


def test_classify_ota_evidence_uses_trusted_artifact_recovery_metadata() -> None:
    evidence = OtaClassificationEvidence(
        platform="tvos",
        info_succeeded=True,
        prerequisite_build=None,
        is_recovery=True,
        metadata_source="test",
    )

    assert _classify_ota_evidence(evidence) == OtaClassification.RECOVERY


def test_classify_ota_evidence_requires_successful_typed_metadata() -> None:
    evidence = OtaClassificationEvidence(
        platform="ios",
        info_succeeded=False,
        prerequisite_build="22A1",
        is_recovery=True,
        metadata_source="test",
    )

    assert _classify_ota_evidence(evidence) == OtaClassification.UNKNOWN


def test_classify_ota_reads_prerequisite_build_from_root_info_plist(tmp_path: Path) -> None:
    artifact = tmp_path / "delta.zip"
    with zipfile.ZipFile(artifact, "w") as archive:
        archive.writestr(
            "Info.plist",
            plistlib.dumps({"MobileAssetProperties": {"PrerequisiteBuild": "22A1"}}),
        )
    request = OtaExtractionRequest(
        local_ota=artifact,
        work_dir=tmp_path / "work",
        platform="ios",
        version="16.0.1",
        build="20A1",
        bundle_id="ota_test",
    )

    assert _classify_ota(request) == OtaClassification.DELTA


@pytest.mark.parametrize(
    "metadata",
    [
        {
            "CFBundleIdentifier": "com.apple.MobileAsset.RecoveryOSUpdate",
            "MobileAssetProperties": {},
        },
        {"MobileAssetProperties": {"ReleaseType": "Darwin Recovery"}},
    ],
)
def test_classify_ota_reads_recovery_type_from_root_info_plist(tmp_path: Path, metadata: dict[str, object]) -> None:
    artifact = tmp_path / "recovery.zip"
    with zipfile.ZipFile(artifact, "w") as archive:
        archive.writestr("Info.plist", plistlib.dumps(metadata))
    request = OtaExtractionRequest(
        local_ota=artifact,
        work_dir=tmp_path / "work",
        platform="tvos",
        version="27.0",
        build="24J360",
        bundle_id="ota_test",
    )

    assert _classify_ota(request) == OtaClassification.RECOVERY


def test_classify_ota_does_not_treat_full_cryptex_image_patches_as_delta(tmp_path: Path) -> None:
    artifact = tmp_path / "full.zip"
    with zipfile.ZipFile(artifact, "w") as archive:
        archive.writestr("Info.plist", plistlib.dumps({"MobileAssetProperties": {}}))
        archive.writestr("AssetData/payloadv2/image_patches/cryptex-system-arm64e", b"patch")
    request = OtaExtractionRequest(
        local_ota=artifact,
        work_dir=tmp_path / "work",
        platform="macos",
        version="15.7.7",
        build="24G720",
        bundle_id="ota_test",
    )

    assert _classify_ota(request) == OtaClassification.UNKNOWN


def test_classify_ota_keeps_non_zip_metadata_unknown(tmp_path: Path) -> None:
    artifact = tmp_path / "test.ota"
    artifact.write_bytes(b"unknown")
    request = OtaExtractionRequest(
        local_ota=artifact,
        work_dir=tmp_path / "work",
        platform="visionos",
        version="27.0",
        build="24M1",
        bundle_id="ota_test",
    )

    assert _classify_ota(request) == OtaClassification.UNKNOWN


def test_classify_ota_reads_reconstructed_aea_info_plist(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    artifact = tmp_path / "test.aea"
    artifact.write_bytes(b"AEA1")
    request = OtaExtractionRequest(
        local_ota=artifact,
        work_dir=tmp_path / "work",
        platform="tvos",
        version="27.0",
        build="24J5353b",
        bundle_id="ota_test",
    )

    def fake_run(args: list[str], **kwargs: object) -> CompletedProcess[bytes]:
        assert "extract" in args
        assert "--flat" not in args
        output_root = Path(args[args.index("--output") + 1])
        for relative_path in (
            Path("24J5353b__AppleTV14,1/Info.plist"),
            Path("payload.001/System/Library/CoreServices/Info.plist"),
        ):
            info_path = output_root / relative_path
            info_path.parent.mkdir(parents=True)
            info_path.write_bytes(plistlib.dumps({"MobileAssetProperties": {"PrerequisiteBuild": "24J5346a"}}))
        return CompletedProcess(args=args, returncode=1, stdout=b"", stderr=b"unrelated payload failure")

    monkeypatch.setattr("symx.ota.extract.subprocess.run", fake_run)

    evidence = _collect_ota_classification_evidence(request)

    assert evidence.prerequisite_build == "24J5346a"
    assert evidence.is_recovery is False
    assert evidence.metadata_source == "aea-extracted-info-plist"
    assert _classify_ota_evidence(evidence) == OtaClassification.DELTA


def test_classify_ota_reads_reconstructed_aea_recovery_info_plist(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    artifact = tmp_path / "test.aea"
    artifact.write_bytes(b"AEA1")
    request = OtaExtractionRequest(
        local_ota=artifact,
        work_dir=tmp_path / "work",
        platform="visionos",
        version="27.0",
        build="24M362",
        bundle_id="ota_test",
    )

    def fake_run(args: list[str], **kwargs: object) -> CompletedProcess[bytes]:
        output_root = Path(args[args.index("--output") + 1])
        info_path = output_root / "24M362__RealityDevice17,1" / "Info.plist"
        info_path.parent.mkdir(parents=True)
        info_path.write_bytes(
            plistlib.dumps(
                {
                    "CFBundleIdentifier": "com.apple.MobileAsset.RecoveryOSUpdate",
                    "MobileAssetProperties": {"ReleaseType": "Darwin Recovery"},
                }
            )
        )
        return CompletedProcess(args=args, returncode=0, stdout=b"", stderr=b"")

    monkeypatch.setattr("symx.ota.extract.subprocess.run", fake_run)

    evidence = _collect_ota_classification_evidence(request)

    assert evidence.is_recovery is True
    assert evidence.metadata_source == "aea-extracted-info-plist"
    assert _classify_ota_evidence(evidence) == OtaClassification.RECOVERY


def test_classify_ota_keeps_conflicting_aea_info_plists_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    artifact = tmp_path / "test.aea"
    artifact.write_bytes(b"AEA1")
    request = OtaExtractionRequest(
        local_ota=artifact,
        work_dir=tmp_path / "work",
        platform="tvos",
        version="27.0",
        build="24J5353b",
        bundle_id="ota_test",
    )

    def fake_run(args: list[str], **kwargs: object) -> CompletedProcess[bytes]:
        if "info" in args:
            pytest.fail("conflicting extracted metadata must not select the text fallback")
        output_root = Path(args[args.index("--output") + 1])
        for relative_path, prerequisite_build in (
            (Path("24J5353b__AppleTV14,1/Info.plist"), "24J5346a"),
            (Path("payload.001/System/Library/CoreServices/Info.plist"), "23L5766a"),
        ):
            info_path = output_root / relative_path
            info_path.parent.mkdir(parents=True)
            info_path.write_bytes(plistlib.dumps({"MobileAssetProperties": {"PrerequisiteBuild": prerequisite_build}}))
        return CompletedProcess(args=args, returncode=0, stdout=b"", stderr=b"")

    monkeypatch.setattr("symx.ota.extract.subprocess.run", fake_run)

    evidence = _collect_ota_classification_evidence(request)

    assert evidence.info_succeeded is False
    assert evidence.prerequisite_build is None
    assert evidence.metadata_source == "aea-extracted-info-plist-conflict"
    assert _classify_ota_evidence(evidence) == OtaClassification.UNKNOWN


def test_classify_ota_falls_back_to_aea_info_text(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    artifact = tmp_path / "test.aea"
    artifact.write_bytes(b"AEA1")
    request = OtaExtractionRequest(
        local_ota=artifact,
        work_dir=tmp_path / "work",
        platform="tvos",
        version="27.0",
        build="24J5353b",
        bundle_id="ota_test",
    )
    commands: list[list[str]] = []

    def fake_run(args: list[str], **kwargs: object) -> CompletedProcess[bytes] | CompletedProcess[str]:
        commands.append(args)
        if "extract" in args:
            return CompletedProcess(args=args, returncode=1, stdout=b"", stderr=b"unsupported archive stream")
        return CompletedProcess(
            args=args,
            returncode=0,
            stdout="Version = 27.0\nPrereqBuild    = 24J5346a\n",
            stderr="",
        )

    monkeypatch.setattr("symx.ota.extract.subprocess.run", fake_run)

    evidence = _collect_ota_classification_evidence(request)

    assert ["extract" in command for command in commands] == [True, False]
    assert evidence.prerequisite_build == "24J5346a"
    assert evidence.metadata_source == "ipsw-info-text-fallback"
    assert _classify_ota_evidence(evidence) == OtaClassification.DELTA


def test_classify_ota_uses_recovery_platform_without_reading_artifact(tmp_path: Path) -> None:
    request = OtaExtractionRequest(
        local_ota=tmp_path / "missing.ota",
        work_dir=tmp_path / "work",
        platform="recovery",
        version="27.0",
        build="24A1",
        bundle_id="ota_test",
    )

    assert _classify_ota(request) == OtaClassification.RECOVERY


@pytest.mark.parametrize(
    ("release_type", "asset_type"),
    [
        ("Darwin Recovery", None),
        (None, "com.apple.MobileAsset.RecoveryOSUpdate"),
    ],
)
def test_classify_ota_uses_synced_recovery_metadata_without_reading_artifact(
    tmp_path: Path,
    release_type: str | None,
    asset_type: str | None,
) -> None:
    request = OtaExtractionRequest(
        local_ota=tmp_path / "missing.ota",
        work_dir=tmp_path / "work",
        platform="tvos",
        version="27.0",
        build="24J360",
        bundle_id="ota_test",
        release_type=release_type,
        asset_type=asset_type,
    )

    assert _classify_ota(request) == OtaClassification.RECOVERY


def test_classify_ota_uses_synced_delta_metadata_before_artifact_fallback(tmp_path: Path) -> None:
    artifact = tmp_path / "conflicting.zip"
    with zipfile.ZipFile(artifact, "w") as archive:
        archive.writestr(
            "Info.plist",
            plistlib.dumps(
                {
                    "CFBundleIdentifier": "com.apple.MobileAsset.RecoveryOSUpdate",
                    "MobileAssetProperties": {"ReleaseType": "Darwin Recovery"},
                }
            ),
        )
    request = OtaExtractionRequest(
        local_ota=artifact,
        work_dir=tmp_path / "work",
        platform="tvos",
        version="27.0",
        build="24J5353b",
        bundle_id="ota_test",
        delivery="delta",
    )

    evidence = _collect_ota_classification_evidence(request)

    assert evidence.metadata_source == "request-metadata"
    assert _classify_ota_evidence(evidence) == OtaClassification.DELTA


def test_synced_full_delivery_does_not_fall_back_to_conflicting_artifact_metadata(tmp_path: Path) -> None:
    artifact = tmp_path / "conflicting.zip"
    with zipfile.ZipFile(artifact, "w") as archive:
        archive.writestr(
            "Info.plist",
            plistlib.dumps({"MobileAssetProperties": {"PrerequisiteBuild": "24J5346a"}}),
        )
    request = OtaExtractionRequest(
        local_ota=artifact,
        work_dir=tmp_path / "work",
        platform="tvos",
        version="27.0",
        build="24J5353b",
        bundle_id="ota_test",
        delivery="full",
    )

    evidence = _collect_ota_classification_evidence(request)

    assert evidence.metadata_source == "request-metadata"
    assert _classify_ota_evidence(evidence) == OtaClassification.UNKNOWN


def test_extract_symbols_classifies_delta_after_reconstruction_inputs_are_skipped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    artifact = tmp_path / "test.zip"
    artifact.touch()
    request = OtaExtractionRequest(
        local_ota=artifact,
        work_dir=tmp_path / "work",
        platform="tvos",
        version="27.0",
        build="24J5353b",
        bundle_id="ota_test",
    )
    report = OtaDscReport.model_validate_json(
        _ota_dsc_report(
            complete=False,
            files=[],
            errors=[
                {
                    "phase": "payload-extract",
                    "source": "payload.000",
                    "message": "Invalid/non-supported archive stream",
                },
                {
                    "phase": "dsc-discovery",
                    "source": "",
                    "message": "no dyld_shared_cache files were materialized",
                },
            ],
        )
    )
    unavailable = OtaDscUnavailable(
        reason=OtaDscUnavailableReason.INCOMPLETE,
        report=report,
        message="OTA DSC materialization was incomplete",
    )
    monkeypatch.setattr("symx.ota.extract.extract_ota", lambda materialization_request: unavailable)
    classified_requests: list[OtaExtractionRequest] = []

    def classify(classification_request: OtaExtractionRequest) -> OtaClassification:
        classified_requests.append(classification_request)
        return OtaClassification.DELTA

    monkeypatch.setattr("symx.ota.extract._classify_ota", classify)
    monkeypatch.setattr(
        "symx.ota.extract._probe_payload_dsc_inventory",
        lambda artifact: pytest.fail("a classified delta does not need payload inventory diagnostics"),
    )

    result = extract_symbols(request)

    assert result == OtaExtractionSkipped(reason=OtaExtractionSkipReason.DELTA)
    assert classified_requests == [request]


def test_extract_symbols_classifies_delta_after_dsc_family_validation_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    artifact = tmp_path / "test.aea"
    artifact.touch()
    request = OtaExtractionRequest(
        local_ota=artifact,
        work_dir=tmp_path / "work",
        platform="tvos",
        version="27.0",
        build="24J361",
        bundle_id="ota_test",
        delivery="delta",
        prerequisite_build="22K160",
    )
    report = OtaDscReport.model_validate_json(
        _ota_dsc_report(
            complete=False,
            files=[
                {
                    "path": "24J361__AppleTV14,1/System/Library/Caches/com.apple.dyld/dyld_shared_cache_arm64e",
                    "arch": "arm64e",
                    "source": "payloadv2",
                }
            ],
            errors=[
                {
                    "phase": "dsc-validation",
                    "source": "payloadv2",
                    "message": "cache family is missing dyld_shared_cache_arm64e.31",
                }
            ],
        )
    )
    unavailable = OtaDscUnavailable(
        reason=OtaDscUnavailableReason.INCOMPLETE,
        report=report,
        message="OTA DSC materialization was incomplete",
    )
    monkeypatch.setattr("symx.ota.extract.extract_ota", lambda materialization_request: unavailable)

    result = extract_symbols(request)

    assert result == OtaExtractionSkipped(reason=OtaExtractionSkipReason.DELTA)


def test_extract_symbols_keeps_dsc_family_validation_failure_for_full_ota(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    artifact = tmp_path / "test.aea"
    artifact.touch()
    request = OtaExtractionRequest(
        local_ota=artifact,
        work_dir=tmp_path / "work",
        platform="tvos",
        version="27.0",
        build="24J361",
        bundle_id="ota_test",
        delivery="full",
    )
    report = OtaDscReport.model_validate_json(
        _ota_dsc_report(
            complete=False,
            files=[
                {
                    "path": "24J361__AppleTV14,1/System/Library/Caches/com.apple.dyld/dyld_shared_cache_arm64e",
                    "arch": "arm64e",
                    "source": "payloadv2",
                }
            ],
            errors=[
                {
                    "phase": "dsc-validation",
                    "source": "payloadv2",
                    "message": "cache family is missing dyld_shared_cache_arm64e.31",
                }
            ],
        )
    )
    unavailable = OtaDscUnavailable(
        reason=OtaDscUnavailableReason.INCOMPLETE,
        report=report,
        message="OTA DSC materialization was incomplete",
    )
    monkeypatch.setattr("symx.ota.extract.extract_ota", lambda materialization_request: unavailable)

    with pytest.raises(OtaDscMaterializationError) as exc_info:
        extract_symbols(request)

    assert exc_info.value.unavailable is unavailable


def test_extract_symbols_keeps_mixed_validation_and_extraction_failure_for_delta(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    artifact = tmp_path / "test.aea"
    artifact.touch()
    request = OtaExtractionRequest(
        local_ota=artifact,
        work_dir=tmp_path / "work",
        platform="tvos",
        version="27.0",
        build="24J361",
        bundle_id="ota_test",
        delivery="delta",
        prerequisite_build="22K160",
    )
    report = OtaDscReport.model_validate_json(
        _ota_dsc_report(
            complete=False,
            files=[],
            errors=[
                {
                    "phase": "dsc-validation",
                    "source": "payloadv2",
                    "message": "cache family is missing dyld_shared_cache_arm64e.31",
                },
                {
                    "phase": "payload-extract",
                    "source": "payload.026",
                    "message": "aa extraction failed",
                },
            ],
        )
    )
    unavailable = OtaDscUnavailable(
        reason=OtaDscUnavailableReason.INCOMPLETE,
        report=report,
        message="OTA DSC materialization was incomplete",
    )
    monkeypatch.setattr("symx.ota.extract.extract_ota", lambda materialization_request: unavailable)
    monkeypatch.setattr("symx.ota.extract._probe_payload_dsc_inventory", lambda artifact: None)

    with pytest.raises(OtaDscMaterializationError) as exc_info:
        extract_symbols(request)

    assert exc_info.value.unavailable is unavailable


def test_extract_symbols_keeps_unknown_no_primary_outcome_as_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    artifact = tmp_path / "test.zip"
    artifact.touch()
    request = OtaExtractionRequest(
        local_ota=artifact,
        work_dir=tmp_path / "work",
        platform="tvos",
        version="27.0",
        build="24J5353b",
        bundle_id="ota_test",
    )
    report = OtaDscReport.model_validate_json(
        _ota_dsc_report(
            complete=True,
            files=[
                {
                    "path": "System/Library/Caches/com.apple.dyld/dyld_shared_cache_arm64e.01",
                    "arch": "arm64e",
                    "source": "payloadv2",
                }
            ],
        )
    )
    unavailable = OtaDscUnavailable(
        reason=OtaDscUnavailableReason.NO_SUPPORTED_PRIMARY,
        report=report,
        message="no supported primary DSC",
    )
    monkeypatch.setattr("symx.ota.extract.extract_ota", lambda materialization_request: unavailable)
    monkeypatch.setattr("symx.ota.extract._classify_ota", lambda artifact: OtaClassification.UNKNOWN)

    with pytest.raises(OtaDscMaterializationError) as exc_info:
        extract_symbols(request)

    assert exc_info.value.unavailable is unavailable


def test_extract_symbols_classifies_delta_when_only_subcaches_are_materialized(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    artifact = tmp_path / "test.zip"
    with zipfile.ZipFile(artifact, "w") as archive:
        archive.writestr(
            "Info.plist",
            plistlib.dumps({"MobileAssetProperties": {"PrerequisiteBuild": "24J5335e"}}),
        )
    request = OtaExtractionRequest(
        local_ota=artifact,
        work_dir=tmp_path / "work",
        platform="tvos",
        version="27.0",
        build="24J5346a",
        bundle_id="ota_test",
    )
    files = [
        {
            "path": "24J5346a__AppleTV11,1/System/Library/Caches/com.apple.dyld/dyld_shared_cache_arm64e.symbols",
            "arch": "arm64e",
            "source": "payloadv2",
        },
        {
            "path": "24J5346a__AppleTV11,1/System/Library/Caches/com.apple.dyld/dyld_shared_cache_arm64e.03",
            "arch": "arm64e",
            "source": "payloadv2",
        },
    ]

    def fake_run(args: list[str], **kwargs: object) -> CompletedProcess[bytes] | CompletedProcess[str]:
        if args[:4] == ["ipsw", "--no-color", "ota", "extract"]:
            output_root = Path(args[args.index("--output") + 1])
            for entry in files:
                _touch_reported_file(output_root, entry["path"])
            return CompletedProcess(
                args=args,
                returncode=0,
                stdout=_ota_dsc_report(complete=True, files=files),
                stderr=b"",
            )
        raise AssertionError(f"unexpected command: {args}")

    monkeypatch.setattr("symx.ota.extract.subprocess.run", fake_run)

    result = extract_symbols(request)

    assert result == OtaExtractionSkipped(reason=OtaExtractionSkipReason.DELTA)


def test_extract_symbols_classifies_plain_no_dsc_materialization(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    artifact = tmp_path / "test.ota"
    artifact.touch()
    request = OtaExtractionRequest(
        local_ota=artifact,
        work_dir=tmp_path / "work",
        platform="recovery",
        version="27.0",
        build="24A1",
        bundle_id="ota_test",
    )
    report = OtaDscReport.model_validate_json(
        _ota_dsc_report(
            complete=False,
            files=[],
            errors=[{"phase": "dsc-discovery", "source": "", "message": "no caches"}],
        )
    )
    unavailable = OtaDscUnavailable(
        reason=OtaDscUnavailableReason.INCOMPLETE,
        report=report,
        message="no DSC materialized",
    )
    monkeypatch.setattr("symx.ota.extract.extract_ota", lambda materialization_request: unavailable)
    classified_requests: list[OtaExtractionRequest] = []

    def classify(classification_request: OtaExtractionRequest) -> OtaClassification:
        classified_requests.append(classification_request)
        return OtaClassification.RECOVERY

    monkeypatch.setattr("symx.ota.extract._classify_ota", classify)
    monkeypatch.setattr(
        "symx.ota.extract._probe_payload_dsc_inventory",
        lambda artifact: pytest.fail("plain no-DSC reports do not need payload inventory diagnostics"),
    )

    result = extract_symbols(request)

    assert result == OtaExtractionSkipped(reason=OtaExtractionSkipReason.RECOVERY)
    assert classified_requests == [request]
