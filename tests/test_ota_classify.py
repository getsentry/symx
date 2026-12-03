"""Unit tests for OTA delta/recovery classification policy and evidence collectors."""

from __future__ import annotations

import plistlib
import zipfile
from collections.abc import Sequence
from pathlib import Path
from subprocess import CompletedProcess

import pytest

from symx.ota.classify import (
    classify_ota,
    classify_ota_evidence,
    collect_ota_classification_evidence,
)
from symx.ota.model import (
    OtaClassification,
    OtaClassificationEvidence,
    OtaExtractionRequest,
)


def test_classify_ota_evidence_recognizes_prerequisite_delta() -> None:
    evidence = OtaClassificationEvidence(
        platform="tvos",
        info_succeeded=True,
        prerequisite_build="24J5346a",
        is_recovery=False,
        metadata_source="test",
    )

    assert classify_ota_evidence(evidence) == OtaClassification.DELTA


def test_classify_ota_evidence_recognizes_synced_delivery_delta() -> None:
    evidence = OtaClassificationEvidence(
        platform="tvos",
        info_succeeded=True,
        prerequisite_build=None,
        is_recovery=False,
        metadata_source="request-metadata",
        delivery="delta",
    )

    assert classify_ota_evidence(evidence) == OtaClassification.DELTA


def test_classify_ota_evidence_recognizes_prerequisite_version_delta() -> None:
    evidence = OtaClassificationEvidence(
        platform="tvos",
        info_succeeded=True,
        prerequisite_build=None,
        is_recovery=False,
        metadata_source="request-metadata",
        prerequisite_version="26.0",
    )

    assert classify_ota_evidence(evidence) == OtaClassification.DELTA


def test_classify_ota_evidence_uses_trusted_recovery_platform() -> None:
    evidence = OtaClassificationEvidence(
        platform="recovery",
        info_succeeded=False,
        prerequisite_build=None,
        is_recovery=False,
        metadata_source="test",
    )

    assert classify_ota_evidence(evidence) == OtaClassification.RECOVERY


def test_classify_ota_evidence_uses_trusted_artifact_recovery_metadata() -> None:
    evidence = OtaClassificationEvidence(
        platform="tvos",
        info_succeeded=True,
        prerequisite_build=None,
        is_recovery=True,
        metadata_source="test",
    )

    assert classify_ota_evidence(evidence) == OtaClassification.RECOVERY


def test_classify_ota_evidence_requires_successful_typed_metadata() -> None:
    evidence = OtaClassificationEvidence(
        platform="ios",
        info_succeeded=False,
        prerequisite_build="22A1",
        is_recovery=True,
        metadata_source="test",
    )

    assert classify_ota_evidence(evidence) == OtaClassification.UNKNOWN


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

    assert classify_ota(request) == OtaClassification.DELTA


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

    assert classify_ota(request) == OtaClassification.RECOVERY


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

    assert classify_ota(request) == OtaClassification.UNKNOWN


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

    assert classify_ota(request) == OtaClassification.UNKNOWN


def test_classify_ota_reads_reconstructed_aea_info_plist(tmp_path: Path) -> None:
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

    def fake_run(args: Sequence[str]) -> CompletedProcess[bytes]:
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

        return CompletedProcess(args=list(args), returncode=1, stdout=b"", stderr=b"unrelated payload failure")

    evidence = collect_ota_classification_evidence(request, run_command=fake_run)

    assert evidence.prerequisite_build == "24J5346a"
    assert evidence.is_recovery is False
    assert evidence.metadata_source == "aea-extracted-info-plist"
    assert classify_ota_evidence(evidence) == OtaClassification.DELTA


def test_classify_ota_reads_reconstructed_aea_recovery_info_plist(tmp_path: Path) -> None:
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

    def fake_run(args: Sequence[str]) -> CompletedProcess[bytes]:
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
        return CompletedProcess(args=list(args), returncode=0, stdout=b"", stderr=b"")

    evidence = collect_ota_classification_evidence(request, run_command=fake_run)

    assert evidence.is_recovery is True
    assert evidence.metadata_source == "aea-extracted-info-plist"
    assert classify_ota_evidence(evidence) == OtaClassification.RECOVERY


def test_classify_ota_keeps_conflicting_aea_info_plists_unknown(tmp_path: Path) -> None:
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

    def fake_run(args: Sequence[str]) -> CompletedProcess[bytes]:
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

        return CompletedProcess(args=list(args), returncode=0, stdout=b"", stderr=b"")

    evidence = collect_ota_classification_evidence(request, run_command=fake_run)

    assert evidence.info_succeeded is False
    assert evidence.prerequisite_build is None
    assert evidence.metadata_source == "aea-extracted-info-plist-conflict"
    assert classify_ota_evidence(evidence) == OtaClassification.UNKNOWN


def test_classify_ota_falls_back_to_aea_info_text(tmp_path: Path) -> None:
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

    def fake_run(args: Sequence[str]) -> CompletedProcess[bytes]:
        commands.append(list(args))

        if "extract" in args:
            return CompletedProcess(args=list(args), returncode=1, stdout=b"", stderr=b"unsupported archive stream")

        return CompletedProcess(
            args=list(args),
            returncode=0,
            stdout=b"Version = 27.0\nPrereqBuild    = 24J5346a\n",
            stderr=b"",
        )

    evidence = collect_ota_classification_evidence(request, run_command=fake_run)

    assert ["extract" in command for command in commands] == [True, False]
    assert evidence.prerequisite_build == "24J5346a"
    assert evidence.metadata_source == "ipsw-info-text-fallback"
    assert classify_ota_evidence(evidence) == OtaClassification.DELTA


def test_classify_ota_uses_recovery_platform_without_reading_artifact(tmp_path: Path) -> None:
    request = OtaExtractionRequest(
        local_ota=tmp_path / "missing.ota",
        work_dir=tmp_path / "work",
        platform="recovery",
        version="27.0",
        build="24A1",
        bundle_id="ota_test",
    )

    assert classify_ota(request) == OtaClassification.RECOVERY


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

    assert classify_ota(request) == OtaClassification.RECOVERY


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

    evidence = collect_ota_classification_evidence(request)

    assert evidence.metadata_source == "request-metadata"
    assert classify_ota_evidence(evidence) == OtaClassification.DELTA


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

    evidence = collect_ota_classification_evidence(request)

    assert evidence.metadata_source == "request-metadata"
    assert classify_ota_evidence(evidence) == OtaClassification.UNKNOWN
