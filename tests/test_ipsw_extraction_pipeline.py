"""Unit tests for IPSW extraction orchestration, naming, and manifest helpers."""

from __future__ import annotations

import plistlib
import zipfile
from collections.abc import Generator, Sequence
from contextlib import contextmanager
from pathlib import Path
from subprocess import CompletedProcess

import pytest

from symx.directory_archive import SplitArchiveStaging
from symx.ipsw.extract import (
    DscSplitSource,
    IpswExtractError,
    IpswExtractionDeps,
    IpswExtractionRequest,
    IpswProductMetadata,
    _IpswExtractionRun,
    extract_ipsw,
    find_rosetta_dsc_sources,
    generate_bundle_id,
    inspect_ipsw_product_metadata,
    map_platform_to_prefix,
    parse_symsorter_summary,
)
from symx.ipsw.image_plan import (
    ImageKind,
    IpswDscAttemptRequest,
    IpswImageTarget,
    build_extraction_plan,
    macos_dsc_architectures,
)
from symx.ipsw.materialization import (
    IpswDscMaterializationAttempt,
    IpswDscMaterialized,
    IpswDscNotPresent,
    IpswDscUnavailable,
    IpswDscUnavailableReason,
)
from symx.ipsw.model import IpswPlatform
from symx.model import Arch
from tests.test_ipsw_systemos_images import COMMON, ToolHarness, identity, make_request


class _FakeArchiver:
    def compress(self, directory: Path) -> Path:
        archive = directory.parent / f"{directory.name}.tar.zst"

        for child in directory.iterdir():
            child.unlink()
        directory.rmdir()

        archive.write_bytes(b"archive")

        return archive

    def decompress(self, archive_path: Path, target_dir: Path) -> None:
        assert archive_path.is_file()
        target_dir.mkdir(parents=True, exist_ok=True)


# --- map_platform_to_prefix & generate_bundle_id tests ---


def test_map_platform_ipados_to_ios() -> None:
    """iPadOS and iOS share the same symbol prefix."""
    assert map_platform_to_prefix(IpswPlatform.IPADOS) == "ios"


def test_map_platform_all_lowercase() -> None:
    """All platform prefixes should be lowercase."""
    for platform in IpswPlatform:
        prefix = map_platform_to_prefix(platform)
        assert prefix == prefix.lower()


def test_generate_bundle_id_standard() -> None:
    assert generate_bundle_id("iPhone14,7_18.2_22C152_Restore.ipsw") == "ipsw_iPhone14_7_18.2_22C152_Restore"


def test_generate_bundle_id_no_commas() -> None:
    assert generate_bundle_id("UniversalMac_15.0_24A5279h_Restore.ipsw") == "ipsw_UniversalMac_15.0_24A5279h_Restore"


# --- macOS DSC architecture & manifest policy tests ---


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

    expected_metadata = IpswProductMetadata(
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
        archive.writestr("system.dmg.aea", b"dummy")

    plan = build_extraction_plan(IpswExtractionRequest(IpswPlatform.IOS, ipsw_path, tmp_path))
    assert [image.member for image in plan.system_images] == ["system.dmg.aea"]


def _make_macos_request_with_manifest(
    tmp_path: Path, version: str, manifest: dict[str, object]
) -> IpswExtractionRequest:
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

    return IpswExtractionRequest(IpswPlatform.MACOS, ipsw_path, processing_dir, version=version, build="TestBuild")


def test_rosetta_dmg_path_for_x86_64_dsc_allows_legacy_systemos_fallback_before_macos_27(tmp_path: Path) -> None:
    request = _make_macos_request_with_manifest(
        tmp_path,
        "26.5",
        {"Cryptex1,SystemOS": {"Info": {"Path": "system.dmg.aea"}}},
    )

    assert not build_extraction_plan(request).rosetta_images


def test_rosetta_dmg_path_for_x86_64_dsc_ignores_rosetta_before_macos_27(tmp_path: Path) -> None:
    request = _make_macos_request_with_manifest(
        tmp_path,
        "26.5",
        {
            "Cryptex1,SystemOS": {"Info": {"Path": "system.dmg.aea"}},
            "Cryptex1,RosettaOS": {"Info": {"Path": "rosetta.dmg"}},
        },
    )

    assert not build_extraction_plan(request).rosetta_images


def test_rosetta_dmg_path_for_x86_64_dsc_requires_rosetta_for_macos_27(tmp_path: Path) -> None:
    request = _make_macos_request_with_manifest(
        tmp_path,
        "27.0",
        {"Cryptex1,SystemOS": {"Info": {"Path": "system.dmg.aea"}}},
    )

    with pytest.raises(IpswExtractError, match="macOS 27.0 x86_64 DSC requires Cryptex1,RosettaOS"):
        build_extraction_plan(request)


def test_rosetta_dmg_path_for_x86_64_dsc_rejects_encrypted_rosetta_for_macos_27(tmp_path: Path) -> None:
    request = _make_macos_request_with_manifest(
        tmp_path,
        "27.0",
        {
            "Cryptex1,SystemOS": {"Info": {"Path": "system.dmg.aea"}},
            "Cryptex1,RosettaOS": {"Info": {"Path": "rosetta.dmg.aea"}},
        },
    )

    with pytest.raises(IpswExtractError, match="RosettaOS DMG is AEA encrypted"):
        build_extraction_plan(request)


def test_find_rosetta_dsc_sources_finds_full_and_x86support_caches(tmp_path: Path) -> None:
    full_dsc = tmp_path / "System/Library/dyld/dyld_shared_cache_x86_64"
    full_dsc.parent.mkdir(parents=True)
    full_dsc.touch()
    x86support_dsc = tmp_path / "System/x86Support/System/Library/dyld/dyld_shared_cache_x86_64"
    x86support_dsc.parent.mkdir(parents=True)
    x86support_dsc.touch()

    assert find_rosetta_dsc_sources(tmp_path) == [
        DscSplitSource(label="x86_64", artifact=full_dsc),
        DscSplitSource(label="x86_64_x86Support", artifact=x86support_dsc),
    ]


def test_parse_symsorter_summary_extracts_counts() -> None:
    assert parse_symsorter_summary(
        b"Done.\nSorted 42 debug files\nCreated 2 source bundles\n",
        b"WARNING: File foo already exists, you seem to have duplicate debug files\n",
    ) == {
        "sorted_debug_files": 42,
        "created_source_bundles": 2,
        "duplicate_debug_file_warnings": 1,
    }


# --- Orchestration tests via injected IpswExtractionDeps ---


def test_split_rosetta_dscs_splits_full_and_x86support_caches(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    request = make_request(tmp_path)
    tools = ToolHarness(request, monkeypatch)
    plan = build_extraction_plan(request)
    attempt = next(a for a in plan.attempts if a.arch == Arch.X86_64)
    staging = SplitArchiveStaging(archiver=tools)

    _IpswExtractionRun(request, deps=tools.deps())._split_rosetta_dscs(attempt, staging)

    assert [debug_id for debug_id, _ in tools.split_outputs] == ["rosetta.full", "rosetta.x86Support"]
    assert len(staging) == 2
    assert len({entry.split_dir for entry in staging.staged}) == 2
    assert not tools.live_mounts
    assert not attempt.work_dir.exists()


def test_ipsw_symsort_dsc_skips_absent_architecture_after_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    request = make_request(tmp_path, [identity()])
    tools = ToolHarness(request, monkeypatch)
    tools.single_image = True

    result = extract_ipsw(request, deps=tools.deps())

    assert (result / f"{COMMON}.arm64e.sym").exists()
    assert not (result / f"{COMMON}.arm64e_x1.sym").exists()
    assert [(member, arch) for member, arch, _ in tools.dsc_attempts][:2] == [(COMMON, "arm64e"), (COMMON, "arm64e_x1")]
    assert not request.ipsw_path.exists()


def test_ipsw_symsort_dsc_fails_when_all_architectures_are_absent(tmp_path: Path) -> None:
    request = make_request(tmp_path, [identity()])
    symsort_calls: list[bool] = []

    @contextmanager
    def fake_mount_sys(ipsw_path: Path, image: IpswImageTarget, root: Path) -> Generator[Path, None, None]:
        mount = root / "mount"
        mount.mkdir(parents=True)
        yield mount

    @contextmanager
    def fake_materialize(
        ipsw_path: Path, attempt: IpswDscAttemptRequest
    ) -> Generator[IpswDscMaterializationAttempt, None, None]:
        assert attempt.arch is not None
        yield IpswDscNotPresent(arch=attempt.arch, message="not present")

    def fake_symsort(
        output_dir: Path, prefix: str, bundle_id: str, split_dir: Path | Sequence[Path], ignore_errors: bool = False
    ) -> CompletedProcess[bytes]:
        symsort_calls.append(ignore_errors)
        return CompletedProcess(args=[], returncode=0, stdout=b"", stderr=b"")

    deps = IpswExtractionDeps(
        preflight_aea=lambda ipsw_path, image: None,
        mount_sys=fake_mount_sys,
        materialize_dsc=fake_materialize,
        archiver=_FakeArchiver(),
        symsort_runner=fake_symsort,
    )

    with pytest.raises(IpswExtractError, match="none of the requested architectures"):
        extract_ipsw(request, deps=deps)

    assert symsort_calls == [True]  # Only ordinary sys mount scan ran; no final DSC symsort.
    assert request.ipsw_path.exists()


def test_ipsw_symsort_dsc_does_not_mask_unavailable_architecture(tmp_path: Path) -> None:
    request = make_request(tmp_path, [identity()])
    symsort_calls: list[bool] = []

    @contextmanager
    def fake_mount_sys(ipsw_path: Path, image: IpswImageTarget, root: Path) -> Generator[Path, None, None]:
        mount = root / "mount"
        mount.mkdir(parents=True)
        yield mount

    @contextmanager
    def fake_materialize(
        ipsw_path: Path, attempt: IpswDscAttemptRequest
    ) -> Generator[IpswDscMaterializationAttempt, None, None]:
        if attempt.arch == Arch.ARM64E_X1:
            yield IpswDscUnavailable(
                arch=attempt.arch,
                reason=IpswDscUnavailableReason.INVOCATION_FAILED,
                message="arm64e_x1 mount failed",
            )
            return
        attempt.output_dir.mkdir(parents=True)
        (attempt.output_dir / f"dyld_shared_cache_{attempt.arch}").touch()
        yield IpswDscMaterialized(arch=attempt.arch, extract_dir=attempt.output_dir)

    def fake_splitter(dsc: Path, output_dir: Path) -> CompletedProcess[bytes]:
        output_dir.mkdir(parents=True, exist_ok=True)
        (output_dir / "lib.dylib").write_text("sym")
        return CompletedProcess(args=[], returncode=0, stdout=b"", stderr=b"")

    def fake_symsort(
        output_dir: Path, prefix: str, bundle_id: str, split_dir: Path | Sequence[Path], ignore_errors: bool = False
    ) -> CompletedProcess[bytes]:
        symsort_calls.append(ignore_errors)
        return CompletedProcess(args=[], returncode=0, stdout=b"", stderr=b"")

    deps = IpswExtractionDeps(
        preflight_aea=lambda ipsw_path, image: None,
        mount_sys=fake_mount_sys,
        materialize_dsc=fake_materialize,
        splitter=fake_splitter,
        archiver=_FakeArchiver(),
        symsort_runner=fake_symsort,
    )

    with pytest.raises(IpswExtractError, match="arm64e_x1 mount failed"):
        extract_ipsw(request, deps=deps)

    assert symsort_calls == [True]
    assert request.ipsw_path.exists()


def _make_ipsw_run(tmp_path: Path, *, deps: IpswExtractionDeps | None = None) -> _IpswExtractionRun:
    processing_dir = tmp_path / "processing"
    processing_dir.mkdir()
    ipsw_path = tmp_path / "iPad15,7_26.4.2_23E261_Restore.ipsw"
    ipsw_path.touch()
    request = IpswExtractionRequest(IpswPlatform.IPADOS, ipsw_path, processing_dir)
    return _IpswExtractionRun(request, deps=deps)


def test_ipsw_split_raises_detailed_error_when_split_fails(tmp_path: Path) -> None:
    def fake_dyld_split(dsc: Path, output_dir: Path) -> CompletedProcess[bytes]:
        output_dir.mkdir(parents=True, exist_ok=True)
        (output_dir / "partial").touch()
        return CompletedProcess(args=[], returncode=1, stdout=b"split stdout", stderr=b"split stderr")

    extractor = _make_ipsw_run(tmp_path, deps=IpswExtractionDeps(splitter=fake_dyld_split))
    extract_dir = extractor.processing_dir / "23E261__iPad15,7"
    extract_dir.mkdir()
    (extract_dir / "dyld_shared_cache_arm64e").touch()
    attempt = IpswDscAttemptRequest(IpswImageTarget(ImageKind.SYSTEM, COMMON), None, extractor.processing_dir / "a")

    with pytest.raises(IpswExtractError, match="ipsw dyld split failed") as exc_info:
        extractor._ipsw_split(extract_dir, attempt, SplitArchiveStaging())

    assert str(exc_info.value) == f"ipsw dyld split failed for {extract_dir / 'dyld_shared_cache_arm64e'}"


def test_ipsw_symsort_raises_detailed_error_when_symsorter_fails(tmp_path: Path) -> None:
    def fake_symsort(
        output_dir: Path, prefix: str, bundle_id: str, split_dir: Path | Sequence[Path], ignore_errors: bool = False
    ) -> CompletedProcess[bytes]:
        return CompletedProcess(args=[], returncode=1, stdout=b"symsort stdout", stderr=b"symsort stderr")

    extractor = _make_ipsw_run(tmp_path, deps=IpswExtractionDeps(symsort_runner=fake_symsort))
    split_dir = extractor.processing_dir / "split_out"
    split_dir.mkdir()
    (split_dir / "binary").touch()

    with pytest.raises(IpswExtractError, match="Symsorter failed for bundle") as exc_info:
        extractor._symsort(split_dir)

    assert str(exc_info.value) == f"Symsorter failed for bundle {extractor.bundle_id}"
