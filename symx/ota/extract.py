"""OTA extraction pipeline orchestrator: materialize, split, stage, and symsort."""

from __future__ import annotations

import logging
import tempfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from subprocess import CompletedProcess

import sentry_sdk

from symx.directory_archive import (
    DirectoryArchiveError,
    DirectoryArchiver,
    SplitArchiveStaging,
    ZstdTarArchiver,
)
from symx.fs import rmdir_if_exists
from symx.model import MACOS_DSC_ARCHITECTURES, Arch
from symx.ota.classify import OtaClassifier, classify_ota
from symx.ota.materialize import OtaDscMaterializer, extract_ota
from symx.ota.model import (
    DSCSearchResult,
    DscSplitter,
    OtaClassification,
    OtaExtractError,
    OtaExtractionRequest,
    OtaExtractionResult,
    OtaExtractionSkipped,
    OtaExtractionSkipReason,
    OtaSymbolsExtracted,
)
from symx.ota.model.materialization import (
    OtaDscMaterializationError,
    OtaDscMaterializationRequest,
    OtaDscMaterializationResult,
    OtaDscNotPresent,
    OtaDscProtocolError,
    OtaDscSource,
    OtaDscUnavailable,
    OtaDscUnavailableReason,
)
from symx.ota.payload_probe import OtaPayloadProber, probe_payload_dsc_inventory
from symx.tools import dyld_split, symsort as common_symsort

logger = logging.getLogger(__name__)

OtaSymsortRunner = Callable[[Path, str, str, Path | Sequence[Path]], CompletedProcess[bytes]]


@dataclass(frozen=True)
class OtaExtractionDeps:
    """Injectable collaborator hooks for OTA symbol extraction."""

    materialize: OtaDscMaterializer = extract_ota
    splitter: DscSplitter = dyld_split
    archiver: DirectoryArchiver = field(default_factory=ZstdTarArchiver)
    symsort_runner: OtaSymsortRunner = common_symsort
    classify: OtaClassifier = classify_ota
    probe_payload: OtaPayloadProber = probe_payload_dsc_inventory


def split_dsc(
    search_result: list[DSCSearchResult],
    splitter: DscSplitter = dyld_split,
) -> list[Path]:
    """Split DSC files into individual binaries.

    Raises:
        OtaExtractError: If all split attempts fail.
    """
    split_dirs: list[Path] = []
    for result_item in search_result:
        with sentry_sdk.start_span(
            attributes={"sentry.op": "subprocess.dyld_split"},
            name=f"Split DSC {result_item.arch}",
        ) as span:
            span.set_attribute("arch", str(result_item.arch))
            span.set_attribute("artifact", str(result_item.artifact))
            logger.info("Splitting DSC %s (%s)", result_item.artifact.name, result_item.arch)
            result = splitter(result_item.artifact, result_item.split_dir)
            if result.returncode != 0:
                logger.warning(
                    "DSC split failed for %s (%s)",
                    result_item.artifact.name,
                    result_item.arch,
                )
                span.status = "error"
                span.set_attribute("symx.failure_reason", "internal_error")
            else:
                logger.info("DSC split successful for %s (%s)", result_item.artifact.name, result_item.arch)
                split_dirs.append(result_item.split_dir)

    if not split_dirs:
        artifacts = "\n".join([f"{result_item.artifact}_{result_item.arch}" for result_item in search_result])
        raise OtaExtractError(f"Split failed for all of:\n{artifacts}")

    return split_dirs


def symsort(
    dsc_split_dirs: list[Path],
    output_dir: Path,
    prefix: str,
    bundle_id: str,
    *,
    runner: OtaSymsortRunner = common_symsort,
) -> None:
    logger.info("Symsorting %d DSC split directories -> %s", len(dsc_split_dirs), output_dir)

    rmdir_if_exists(output_dir)
    result = runner(output_dir, prefix, bundle_id, dsc_split_dirs)

    if result.returncode != 0:
        raise OtaExtractError(f"Symsorter failed with {result}")


def extract_symbols(
    request: OtaExtractionRequest,
    *,
    deps: OtaExtractionDeps | None = None,
) -> OtaExtractionResult:
    """Extract symbols or return an expected artifact disposition without storage side effects."""
    resolved_deps = deps if deps is not None else OtaExtractionDeps()
    return _process_ota(request, resolved_deps)


def _resolve_unavailable_materialization(
    request: OtaExtractionRequest,
    unavailable: OtaDscUnavailable,
    deps: OtaExtractionDeps,
) -> OtaExtractionSkipped:
    if unavailable.exhausted_sources_without_primary or unavailable.has_only_dsc_validation_failures:
        classification = deps.classify(request)
        if classification == OtaClassification.DELTA:
            return OtaExtractionSkipped(reason=OtaExtractionSkipReason.DELTA)
        if classification == OtaClassification.RECOVERY:
            return OtaExtractionSkipped(reason=OtaExtractionSkipReason.RECOVERY)

    if unavailable.has_payload_extraction_failure:
        deps.probe_payload(request.local_ota)

    raise OtaDscMaterializationError(unavailable)


def _process_ota(request: OtaExtractionRequest, deps: OtaExtractionDeps) -> OtaExtractionResult:
    if request.platform == "macos":
        return _process_macos_ota(request, deps)

    with tempfile.TemporaryDirectory(suffix="_dsc_extract") as extract_dsc_tmp_dir:
        materialization_request = OtaDscMaterializationRequest.from_extraction_request(
            request,
            output_root=Path(extract_dsc_tmp_dir),
        )
        match deps.materialize(materialization_request):
            case OtaDscNotPresent():
                raise OtaDscProtocolError("unfiltered OTA materialization returned an architecture absence")
            case OtaDscUnavailable() as unavailable:
                return _resolve_unavailable_materialization(request, unavailable, deps)
            case OtaDscMaterializationResult(dscs=dscs):
                logger.info("Splitting & symsorting DSC for %s", request.local_ota.name)
                search_results = _dsc_search_results(dscs, request)
                split_dirs = split_dsc(search_results, splitter=deps.splitter)
                symbol_dirs = _symsort_split_results(
                    split_dirs,
                    request.platform,
                    request.bundle_id,
                    request.work_dir,
                    runner=deps.symsort_runner,
                )
                return OtaSymbolsExtracted(symbol_dirs=tuple(symbol_dirs))


def _record_ota_staging_cleanup_error(error: DirectoryArchiveError) -> None:
    wrapped = OtaExtractError(str(error))
    sentry_sdk.capture_exception(wrapped)
    logger.error("%s", wrapped)


def _process_macos_ota(request: OtaExtractionRequest, deps: OtaExtractionDeps) -> OtaExtractionResult:
    absent: list[OtaDscNotPresent] = []

    try:
        with SplitArchiveStaging(
            archiver=deps.archiver,
            on_cleanup_error=_record_ota_staging_cleanup_error,
        ) as staging:
            for arch in MACOS_DSC_ARCHITECTURES:
                with sentry_sdk.start_span(
                    attributes={"sentry.op": "ota.extract.dsc_arch"},
                    name=f"Materialize+split OTA DSC {arch}",
                ) as span:
                    span.set_attribute("arch", str(arch))

                    with tempfile.TemporaryDirectory(suffix=f"_{arch}_dsc_extract") as materialization_dir:
                        materialization_request = OtaDscMaterializationRequest.from_extraction_request(
                            request,
                            output_root=Path(materialization_dir),
                            requested_arch=arch,
                        )

                        match deps.materialize(materialization_request):
                            case OtaDscNotPresent() as not_present:
                                absent.append(not_present)
                                continue
                            case OtaDscUnavailable() as unavailable:
                                return _resolve_unavailable_materialization(request, unavailable, deps)
                            case OtaDscMaterializationResult(dscs=dscs):
                                search_results = _dsc_search_results(dscs, request)
                                for result in search_results:
                                    staging.track_dir(result.split_dir)
                                split_dirs = split_dsc(search_results, splitter=deps.splitter)
                                if len(split_dirs) != 1:
                                    raise OtaExtractError(
                                        f"Expected one split directory for macOS OTA architecture {arch}, "
                                        f"got {len(split_dirs)}"
                                    )

                                staging.stage(split_dirs[0])

            if not staging:
                if not absent:
                    raise OtaDscProtocolError("macOS OTA architecture search produced no result")
                unavailable = OtaDscUnavailable(
                    reason=OtaDscUnavailableReason.NO_SUPPORTED_PRIMARY,
                    report=absent[-1].report,
                    message=(
                        "OTA DSC materialization found none of the requested macOS architectures: "
                        f"{', '.join(str(arch) for arch in MACOS_DSC_ARCHITECTURES)}"
                    ),
                )
                return _resolve_unavailable_materialization(request, unavailable, deps)

            if request.owns_local_ota and request.local_ota.exists():
                logger.info("Deleting workflow-owned OTA after materialization: %s", request.local_ota)
                try:
                    request.local_ota.unlink()
                except OSError as error:
                    raise OtaExtractError(
                        f"Could not remove workflow-owned OTA {request.local_ota}: {error}"
                    ) from error

            restored_split_dirs = staging.restore_all()
            symbol_dirs = _symsort_split_results(
                restored_split_dirs,
                request.platform,
                request.bundle_id,
                request.work_dir,
                runner=deps.symsort_runner,
            )
            return OtaSymbolsExtracted(symbol_dirs=tuple(symbol_dirs))
    except DirectoryArchiveError as error:
        raise OtaExtractError(str(error)) from error


def _dsc_search_results(
    dscs: tuple[OtaDscSource, ...],
    request: OtaExtractionRequest,
) -> list[DSCSearchResult]:
    arch_counts: dict[Arch, int] = {}
    search_results: list[DSCSearchResult] = []
    for dsc in dscs:
        occurrence = arch_counts.get(dsc.arch, 0)
        arch_counts[dsc.arch] = occurrence + 1
        split_dir = request.work_dir / "split_symbols" / f"{request.version}_{request.build}_{dsc.arch}"
        if occurrence:
            split_dir = split_dir.parent / f"{split_dir.name}_{occurrence}"
        search_results.append(DSCSearchResult(arch=dsc.arch, artifact=dsc.artifact, split_dir=split_dir))
    return search_results


def _symsort_split_results(
    split_dirs: list[Path],
    platform: str,
    bundle_id: str,
    output_dir: Path,
    *,
    runner: OtaSymsortRunner = common_symsort,
) -> list[Path]:
    symbols_output_dir = output_dir / "symbols" / bundle_id
    symsort(
        split_dirs,
        symbols_output_dir,
        platform,
        bundle_id,
        runner=runner,
    )
    return [symbols_output_dir]
