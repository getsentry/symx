"""Unit tests for OTA extraction pipeline orchestration via injected callables."""

from __future__ import annotations

import functools
import json
import plistlib
import signal
import zipfile
from collections.abc import Callable, Sequence
from pathlib import Path
from subprocess import CompletedProcess

import pytest

from symx.model import MACOS_DSC_ARCHITECTURES, Arch
from symx.ota.extract import OtaExtractionDeps, _symsort_split_results, extract_symbols, split_dsc
from symx.ota.materialize import extract_ota
from symx.ota.model import (
    DSCSearchResult,
    OtaClassification,
    OtaExtractError,
    OtaExtractionRequest,
    OtaExtractionSkipped,
    OtaExtractionSkipReason,
    OtaSymbolsExtracted,
)
from symx.ota.model.ipsw_report import OtaDscReport
from symx.ota.model.materialization import (
    OtaDscMaterializationError,
    OtaDscMaterializationRequest,
    OtaDscMaterializationResult,
    OtaDscNotPresent,
    OtaDscProcessTerminatedError,
    OtaDscSource,
    OtaDscUnavailable,
    OtaDscUnavailableReason,
)


class _FakeArchiver:
    def compress(self, directory: Path) -> Path:
        archive = directory.parent / f"{directory.name}.tar.zst"
        directory.rmdir()
        archive.write_bytes(b"archive")
        return archive

    def decompress(self, archive_path: Path, target_dir: Path) -> None:
        assert archive_path.is_file()
        target_dir.mkdir(parents=True)


def _ota_dsc_report(
    *,
    complete: bool,
    files: list[dict[str, str]],
    errors: list[dict[str, str]] | None = None,
) -> bytes:
    return json.dumps(
        {
            "schema_version": 1,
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


def _arch_not_present(arch: Arch) -> OtaDscNotPresent:
    report = OtaDscReport.model_validate_json(
        _ota_dsc_report(
            complete=False,
            files=[],
            errors=[{"phase": "dsc-discovery", "source": "", "message": "not found"}],
        )
    )
    return OtaDscNotPresent(arch=arch, report=report)


def _make_splitter(return_codes: list[int]) -> Callable[[Path, Path], CompletedProcess[bytes]]:
    codes = iter(return_codes)

    def splitter(dsc: Path, output_dir: Path) -> CompletedProcess[bytes]:
        return CompletedProcess(args=[], returncode=next(codes), stdout=b"", stderr=b"")

    return splitter


# --- split_dsc & symsort tests ---


def test_split_dsc_all_succeed() -> None:
    search_results = [
        DSCSearchResult(arch=Arch.ARM64E, artifact=Path("/dsc1"), split_dir=Path("/out1")),
        DSCSearchResult(arch=Arch.ARM64, artifact=Path("/dsc2"), split_dir=Path("/out2")),
    ]

    result = split_dsc(search_results, splitter=_make_splitter([0, 0]))

    assert result == [Path("/out1"), Path("/out2")]


def test_split_dsc_partial_failure() -> None:
    """If some splits fail, return only successful ones."""
    search_results = [
        DSCSearchResult(arch=Arch.ARM64E, artifact=Path("/dsc1"), split_dir=Path("/out1")),
        DSCSearchResult(arch=Arch.ARM64, artifact=Path("/dsc2"), split_dir=Path("/out2")),
    ]

    result = split_dsc(search_results, splitter=_make_splitter([1, 0]))

    assert result == [Path("/out2")]


def test_split_dsc_all_fail_raises() -> None:
    """If all splits fail, raise OtaExtractError."""
    search_results = [
        DSCSearchResult(arch=Arch.ARM64E, artifact=Path("/dsc1"), split_dir=Path("/out1")),
        DSCSearchResult(arch=Arch.ARM64, artifact=Path("/dsc2"), split_dir=Path("/out2")),
    ]

    with pytest.raises(OtaExtractError, match="Split failed for all"):
        split_dsc(search_results, splitter=_make_splitter([1, 1]))


def test_split_dsc_empty_input_raises() -> None:
    """Empty input should raise since no splits succeed."""
    with pytest.raises(OtaExtractError):
        split_dsc([], splitter=_make_splitter([]))


def test_symsort_split_results_processes_all_architectures_together(tmp_path: Path) -> None:
    split_dirs = [tmp_path / "split_arm64e", tmp_path / "split_x86_64"]
    symsort_inputs: list[Path | Sequence[Path]] = []

    def fake_symsort(
        output_dir: Path,
        prefix: str,
        bundle_id: str,
        input_paths: Path | Sequence[Path],
    ) -> CompletedProcess[bytes]:
        symsort_inputs.append(input_paths)
        return CompletedProcess(args=[], returncode=0, stdout=b"", stderr=b"")

    symbol_dir = tmp_path / "symbols" / "ota_test"
    assert _symsort_split_results(split_dirs, "macos", "ota_test", tmp_path, runner=fake_symsort) == [symbol_dir]
    assert symsort_inputs == [split_dirs]


# --- Pipeline orchestration tests ---


@pytest.mark.parametrize("platform", ["macos", "ios"])
def test_extract_symbols_cleans_partial_materialization_after_termination(tmp_path: Path, platform: str) -> None:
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

    def fake_run(args: Sequence[str]) -> CompletedProcess[bytes]:
        output_root = Path(args[args.index("--output") + 1])
        output_roots.append(output_root)
        (output_root / "partial-dsc").write_bytes(b"partial")
        return CompletedProcess(args=list(args), returncode=-signal.SIGKILL, stdout=b"", stderr=b"")

    deps = OtaExtractionDeps(
        materialize=functools.partial(extract_ota, run_command=fake_run),
        splitter=lambda *args: pytest.fail("must not split after termination"),
        classify=lambda *args: pytest.fail("must not classify after termination"),
    )

    with pytest.raises(OtaDscProcessTerminatedError):
        extract_symbols(request, deps=deps)

    assert len(output_roots) == 1
    assert not output_roots[0].exists()
    assert artifact.read_bytes() == b"caller-owned OTA"


def test_extract_symbols_non_macos_splits_only_validated_report_sources(tmp_path: Path) -> None:
    request = OtaExtractionRequest(
        local_ota=tmp_path / "test.ota",
        work_dir=tmp_path / "work",
        platform="ios",
        version="15.7.7",
        build="24G720",
        bundle_id="ota_test",
    )
    request.local_ota.touch()
    split_calls: list[tuple[Path, Path]] = []
    symsort_calls: list[tuple[Path, str, str, list[Path]]] = []

    def fake_run(args: Sequence[str]) -> CompletedProcess[bytes]:
        output_root = Path(args[args.index("--output") + 1])
        primary_path = "24G720__MacOS/System/Library/dyld/dyld_shared_cache_arm64e"
        _touch_reported_file(output_root, primary_path)
        report = _ota_dsc_report(
            complete=True,
            files=[{"path": primary_path, "arch": "arm64e", "source": "cryptex-system-arm64e"}],
        )
        return CompletedProcess(args=list(args), returncode=0, stdout=report, stderr=b"")

    def fake_splitter(dsc: Path, output_dir: Path) -> CompletedProcess[bytes]:
        split_calls.append((dsc, output_dir))
        output_dir.mkdir(parents=True, exist_ok=True)
        return CompletedProcess(args=[], returncode=0, stdout=b"", stderr=b"")

    def fake_symsort(
        output_dir: Path, prefix: str, bundle_id: str, split_dirs: Path | Sequence[Path]
    ) -> CompletedProcess[bytes]:
        inputs = [split_dirs] if isinstance(split_dirs, Path) else list(split_dirs)
        symsort_calls.append((output_dir, prefix, bundle_id, inputs))
        return CompletedProcess(args=[], returncode=0, stdout=b"", stderr=b"")

    deps = OtaExtractionDeps(
        materialize=functools.partial(extract_ota, run_command=fake_run),
        splitter=fake_splitter,
        symsort_runner=fake_symsort,
    )

    result = extract_symbols(request, deps=deps)

    expected_symbol_dir = request.work_dir / "symbols" / request.bundle_id
    assert result == OtaSymbolsExtracted(symbol_dirs=(expected_symbol_dir,))
    assert len(split_calls) == 1
    assert split_calls[0][0].name == "dyld_shared_cache_arm64e"
    assert split_calls[0][1] == request.work_dir / "split_symbols/15.7.7_24G720_arm64e"
    assert symsort_calls == [
        (expected_symbol_dir, "ios", "ota_test", [request.work_dir / "split_symbols/15.7.7_24G720_arm64e"])
    ]


def test_extract_symbols_processes_macos_architectures_sequentially(tmp_path: Path) -> None:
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
    split_arches: list[str] = []
    symsort_inputs: list[list[Path]] = []

    def fake_materialize(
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

    def fake_splitter(dsc: Path, split_dir: Path) -> CompletedProcess[bytes]:
        split_arches.append(dsc.name.removeprefix("dyld_shared_cache_"))
        split_dir.mkdir(parents=True)
        return CompletedProcess(args=[], returncode=0, stdout=b"", stderr=b"")

    def fake_symsort(
        output_dir: Path, prefix: str, bundle_id: str, split_dirs: Path | Sequence[Path]
    ) -> CompletedProcess[bytes]:
        assert prefix == "macos"
        assert bundle_id == request.bundle_id
        inputs = [split_dirs] if isinstance(split_dirs, Path) else list(split_dirs)
        assert all(split_dir.is_dir() for split_dir in inputs)
        symsort_inputs.append(inputs)
        return CompletedProcess(args=[], returncode=0, stdout=b"", stderr=b"")

    deps = OtaExtractionDeps(
        materialize=fake_materialize,
        splitter=fake_splitter,
        archiver=_FakeArchiver(),
        symsort_runner=fake_symsort,
    )

    result = extract_symbols(request, deps=deps)

    assert result == OtaSymbolsExtracted(symbol_dirs=(request.work_dir / "symbols" / request.bundle_id,))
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
def test_extract_symbols_macos_real_failure_after_success_is_not_masked(tmp_path: Path, terminated: bool) -> None:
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
    split_dir_seen: list[Path] = []

    def fake_materialize(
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

    def fake_splitter(dsc: Path, split_dir: Path) -> CompletedProcess[bytes]:
        split_dir_seen.append(split_dir)
        split_dir.mkdir(parents=True)
        return CompletedProcess(args=[], returncode=0, stdout=b"", stderr=b"")

    deps = OtaExtractionDeps(
        materialize=fake_materialize,
        splitter=fake_splitter,
        archiver=_FakeArchiver(),
        symsort_runner=lambda *args: pytest.fail("symsort must not run after a later architecture fails"),
    )

    expected_error = OtaDscProcessTerminatedError if terminated else OtaDscMaterializationError
    with pytest.raises(expected_error) as exc_info:
        extract_symbols(request, deps=deps)

    if isinstance(exc_info.value, OtaDscMaterializationError):
        assert exc_info.value.unavailable is unavailable

    assert len(split_dir_seen) == 1 and not split_dir_seen[0].exists()
    assert not list(request.work_dir.glob("**/*.tar.zst"))
    assert artifact.exists()


def test_extract_symbols_macos_classifies_once_when_all_architectures_are_absent(tmp_path: Path) -> None:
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

    def fake_materialize(materialization_request: OtaDscMaterializationRequest) -> OtaDscNotPresent:
        arch = materialization_request.requested_arch
        assert arch is not None
        attempts.append(arch)
        return _arch_not_present(arch)

    def fake_classify(classification_request: OtaExtractionRequest) -> OtaClassification:
        classified.append(classification_request)
        return OtaClassification.RECOVERY

    deps = OtaExtractionDeps(
        materialize=fake_materialize,
        splitter=lambda *args: pytest.fail("absent architectures must not be split"),
        classify=fake_classify,
    )

    result = extract_symbols(request, deps=deps)

    assert result == OtaExtractionSkipped(reason=OtaExtractionSkipReason.RECOVERY)
    assert attempts == list(MACOS_DSC_ARCHITECTURES)
    assert classified == [request]
    assert artifact.exists()


def test_extract_symbols_deletes_workflow_owned_ota_before_final_symsort(tmp_path: Path) -> None:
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

    def fake_materialize(
        materialization_request: OtaDscMaterializationRequest,
    ) -> OtaDscMaterializationResult | OtaDscNotPresent:
        arch = materialization_request.requested_arch
        assert arch is not None
        if arch != Arch.ARM64E:
            return _arch_not_present(arch)

        dsc = materialization_request.output_root / "dyld_shared_cache_arm64e"
        dsc.touch()
        return OtaDscMaterializationResult(dscs=(OtaDscSource(arch=arch, artifact=dsc),))

    def fake_splitter(dsc: Path, split_dir: Path) -> CompletedProcess[bytes]:
        split_dir.mkdir(parents=True)
        return CompletedProcess(args=[], returncode=0, stdout=b"", stderr=b"")

    def fake_symsort(
        output_dir: Path, prefix: str, bundle_id: str, split_dirs: Path | Sequence[Path]
    ) -> CompletedProcess[bytes]:
        assert not artifact.exists()
        return CompletedProcess(args=[], returncode=0, stdout=b"", stderr=b"")

    deps = OtaExtractionDeps(
        materialize=fake_materialize,
        splitter=fake_splitter,
        archiver=_FakeArchiver(),
        symsort_runner=fake_symsort,
    )

    extract_symbols(request, deps=deps)

    assert not artifact.exists()


def test_extract_symbols_keeps_payload_extract_failure_as_materialization_error_when_dsc_is_referenced(
    tmp_path: Path,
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
    inventory_probes: list[Path] = []
    deps = OtaExtractionDeps(
        materialize=lambda _: unavailable,
        classify=lambda _: pytest.fail("materialization-phase failures must not be reclassified"),
        probe_payload=inventory_probes.append,
    )

    with pytest.raises(OtaDscMaterializationError) as exc_info:
        extract_symbols(request, deps=deps)

    assert exc_info.value.unavailable is unavailable
    assert inventory_probes == [artifact]


def test_extract_symbols_classifies_delta_after_reconstruction_inputs_are_skipped(tmp_path: Path) -> None:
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
    classified_requests: list[OtaExtractionRequest] = []

    def classify(classification_request: OtaExtractionRequest) -> OtaClassification:
        classified_requests.append(classification_request)
        return OtaClassification.DELTA

    deps = OtaExtractionDeps(
        materialize=lambda _: unavailable,
        classify=classify,
        probe_payload=lambda _: pytest.fail("a classified delta does not need payload inventory diagnostics"),
    )

    result = extract_symbols(request, deps=deps)

    assert result == OtaExtractionSkipped(reason=OtaExtractionSkipReason.DELTA)
    assert classified_requests == [request]


def test_extract_symbols_classifies_delta_after_dsc_family_validation_failure(tmp_path: Path) -> None:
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

    result = extract_symbols(request, deps=OtaExtractionDeps(materialize=lambda _: unavailable))

    assert result == OtaExtractionSkipped(reason=OtaExtractionSkipReason.DELTA)


def test_extract_symbols_keeps_dsc_family_validation_failure_for_full_ota(tmp_path: Path) -> None:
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

    with pytest.raises(OtaDscMaterializationError) as exc_info:
        extract_symbols(request, deps=OtaExtractionDeps(materialize=lambda _: unavailable))

    assert exc_info.value.unavailable is unavailable


def test_extract_symbols_keeps_mixed_validation_and_extraction_failure_for_delta(tmp_path: Path) -> None:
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
    deps = OtaExtractionDeps(
        materialize=lambda _: unavailable,
        probe_payload=lambda _: None,
    )

    with pytest.raises(OtaDscMaterializationError) as exc_info:
        extract_symbols(request, deps=deps)

    assert exc_info.value.unavailable is unavailable


def test_extract_symbols_keeps_unknown_no_primary_outcome_as_failure(tmp_path: Path) -> None:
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
    deps = OtaExtractionDeps(
        materialize=lambda _: unavailable,
        classify=lambda _: OtaClassification.UNKNOWN,
    )

    with pytest.raises(OtaDscMaterializationError) as exc_info:
        extract_symbols(request, deps=deps)

    assert exc_info.value.unavailable is unavailable


def test_extract_symbols_classifies_delta_when_only_subcaches_are_materialized(tmp_path: Path) -> None:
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

    def fake_run(args: Sequence[str]) -> CompletedProcess[bytes]:
        if list(args[:4]) == ["ipsw", "--no-color", "ota", "extract"]:
            output_root = Path(args[args.index("--output") + 1])
            for entry in files:
                _touch_reported_file(output_root, entry["path"])
            return CompletedProcess(
                args=list(args),
                returncode=0,
                stdout=_ota_dsc_report(complete=True, files=files),
                stderr=b"",
            )
        raise AssertionError(f"unexpected command: {args}")

    deps = OtaExtractionDeps(materialize=functools.partial(extract_ota, run_command=fake_run))
    result = extract_symbols(request, deps=deps)

    assert result == OtaExtractionSkipped(reason=OtaExtractionSkipReason.DELTA)


def test_extract_symbols_classifies_plain_no_dsc_materialization(tmp_path: Path) -> None:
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
    classified_requests: list[OtaExtractionRequest] = []

    def classify(classification_request: OtaExtractionRequest) -> OtaClassification:
        classified_requests.append(classification_request)
        return OtaClassification.RECOVERY

    deps = OtaExtractionDeps(
        materialize=lambda _: unavailable,
        classify=classify,
        probe_payload=lambda _: pytest.fail("plain no-DSC reports do not need payload inventory diagnostics"),
    )

    result = extract_symbols(request, deps=deps)

    assert result == OtaExtractionSkipped(reason=OtaExtractionSkipReason.RECOVERY)
    assert classified_requests == [request]
