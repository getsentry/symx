import logging
import shutil
from dataclasses import dataclass
from pathlib import Path
from collections.abc import Iterable, Sequence
from typing import Protocol

import sentry_sdk
import sentry_sdk.metrics
from sentry_sdk.traces import Span

from symx.model import (
    ArtifactProcessingState,
    Timeout,
)
from symx.download import DownloadError, try_download_url_to_file
from symx.fs import log_disk_usage
from symx.tools import validate_shell_deps
from symx.ipsw.model import IpswArtifact, IpswSource
from symx.ipsw.errors import IpswMountCleanupError
from symx.ipsw.extract import IpswExtractionRequest, extract_ipsw, generate_bundle_id, map_platform_to_prefix
from symx.ipsw.meta_sync.appledb import AppleDbIpswImport
from symx.ipsw.mirror import verify_download
from symx.ipsw.storage import IpswStorage
from symx.ipsw.storage.gcs import (
    IpswGcsStorage,
    extract_filter,
    mirror_filter,
)


# -- Injectable interfaces --


class Downloader(Protocol):
    def download(self, url: str, filepath: Path) -> None: ...

    def verify(self, filepath: Path, source: IpswSource) -> bool: ...


@dataclass(frozen=True)
class ExtractionResult:
    symbols_dir: Path
    prefix: str
    bundle_id: str


class SymbolExtractor(Protocol):
    def validate_deps(self) -> None: ...

    def extract(self, request: IpswExtractionRequest) -> ExtractionResult:
        """Run the full extract pipeline, return symbols dir + metadata."""
        ...


logger = logging.getLogger(__name__)


def _set_artifact_context(span: Span, artifact: IpswArtifact) -> None:
    for key, value in {
        "ipsw.artifact.key": artifact.key,
        "ipsw.artifact.platform": str(artifact.platform),
        "ipsw.artifact.version": artifact.version,
        "ipsw.artifact.build": artifact.build,
    }.items():
        span.set_attribute(key, value)
        sentry_sdk.set_tag(key, value)
    sentry_sdk.set_context(
        "ipsw_artifact",
        {
            "key": artifact.key,
            "platform": str(artifact.platform),
            "version": artifact.version,
            "build": artifact.build,
            "released": str(artifact.released) if artifact.released else None,
            "sources": [
                {
                    "file_name": s.file_name,
                    "link": str(s.link),
                    "processing_state": str(s.processing_state),
                    "mirror_path": s.mirror_path,
                    "size": s.size,
                }
                for s in artifact.sources
            ],
        },
    )


def import_meta_from_appledb(ipsw_storage: "IpswGcsStorage") -> None:
    with sentry_sdk.start_span(attributes={"sentry.op": "ipsw.meta_sync"}, name="IPSW meta-sync from AppleDB"):
        base_snapshot = ipsw_storage.load_meta_snapshot()

        importer = AppleDbIpswImport(base_snapshot.value)
        importer.run()

        logger.info("Updating IPSW meta with %d new artifacts", len(importer.new_artifacts))
        sentry_sdk.metrics.distribution("ipsw.meta_sync.new_artifacts", len(importer.new_artifacts))

        with sentry_sdk.start_span(
            attributes={"sentry.op": "ipsw.meta_sync.upsert"}, name="Upsert new artifacts"
        ) as upsert_span:
            upsert_span.set_attribute("count", len(importer.new_artifacts))
            if importer.new_artifacts:
                ipsw_storage.insert_new_artifacts(
                    importer.new_artifacts,
                    base_snapshot=base_snapshot,
                )


def mirror(
    ipsw_storage: IpswStorage,
    timer: Timeout,
    downloader: Downloader | None = None,
) -> None:
    if downloader is None:
        downloader = _RealDownloader()
    artifacts_mirrored = 0
    artifacts_failed = 0

    for artifact in ipsw_storage.artifact_iter(mirror_filter):
        with sentry_sdk.start_span(
            parent_span=None,
            attributes={"sentry.op": "ipsw.mirror"},
            name=f"IPSW mirror {artifact.platform} {artifact.version} {artifact.build}",
        ) as span:
            _set_artifact_context(span, artifact)
            logger.info("Mirroring artifact %s", artifact.key)

            for source_idx, source in enumerate(artifact.sources):
                if timer.exceeded():
                    logger.warning("Exiting IPSW mirror due to elapsed timeout after %ds", timer.elapsed_seconds)
                    sentry_sdk.metrics.distribution("ipsw.mirror.artifacts_mirrored", artifacts_mirrored)
                    sentry_sdk.metrics.distribution("ipsw.mirror.artifacts_failed", artifacts_failed)
                    return

                sentry_sdk.set_tag("ipsw.artifact.source", source.file_name)
                if source.processing_state not in {
                    ArtifactProcessingState.INDEXED,
                }:
                    logger.info("Bypassing %s (already %s)", source.file_name, source.processing_state)
                    continue

                with sentry_sdk.start_span(
                    attributes={"sentry.op": "ipsw.mirror.source", "ipsw.artifact.source": source.file_name},
                    name=f"Mirror source {source.file_name}",
                ) as source_span:
                    source_span.set_attribute("source.file_name", source.file_name)

                    log_disk_usage()
                    filepath = ipsw_storage.local_dir / source.file_name

                    download_ok = False
                    try:
                        with sentry_sdk.start_span(
                            attributes={"sentry.op": "http.download"}, name=f"Download {source.file_name} from Apple"
                        ):
                            downloader.download(str(source.link), filepath)

                        with sentry_sdk.start_span(
                            attributes={"sentry.op": "ipsw.mirror.verify"}, name=f"Verify {source.file_name}"
                        ):
                            download_ok = downloader.verify(filepath, source)
                    except DownloadError as e:
                        sentry_sdk.capture_exception(e)
                        logger.warning(
                            "Download failed for source, marking as MIRRORING_FAILED",
                            extra={"source": source.file_name, "exception": e},
                        )

                    if not download_ok:
                        artifact.sources[source_idx].processing_state = ArtifactProcessingState.MIRRORING_FAILED
                        artifact.sources[source_idx].update_last_run()
                        ipsw_storage.update_source(artifact.key, artifact.sources[source_idx])
                        source_span.status = "error"
                        source_span.set_attribute("symx.failure_reason", "internal_error")
                        artifacts_failed += 1
                        sentry_sdk.metrics.count(
                            "ipsw.mirror.failed", 1, attributes={"platform": str(artifact.platform)}
                        )
                    else:
                        with sentry_sdk.start_span(
                            attributes={"sentry.op": "gcs.upload"}, name=f"Upload {source.file_name} to GCS"
                        ):
                            updated_artifact = ipsw_storage.upload_ipsw(artifact, (filepath, source))
                        ipsw_storage.update_source(updated_artifact.key, updated_artifact.sources[source_idx])
                        artifacts_mirrored += 1
                        sentry_sdk.metrics.count(
                            "ipsw.mirror.succeeded", 1, attributes={"platform": str(artifact.platform)}
                        )

                    filepath.unlink(missing_ok=True)

    sentry_sdk.metrics.distribution("ipsw.mirror.artifacts_mirrored", artifacts_mirrored)
    sentry_sdk.metrics.distribution("ipsw.mirror.artifacts_failed", artifacts_failed)


def extract(
    ipsw_storage: IpswStorage,
    timer: Timeout,
    extractor: SymbolExtractor | None = None,
) -> None:
    if extractor is None:
        extractor = _RealSymbolExtractor()

    extractor.validate_deps()
    artifacts_extracted = 0
    artifacts_failed = 0

    for artifact in ipsw_storage.artifact_iter(extract_filter):
        with sentry_sdk.start_span(
            parent_span=None,
            attributes={"sentry.op": "ipsw.extract"},
            name=f"IPSW extract {artifact.platform} {artifact.version} {artifact.build}",
        ) as span:
            _set_artifact_context(span, artifact)
            logger.info(
                "Extracting artifact %s (%s %s %s)",
                artifact.key,
                artifact.platform,
                artifact.version,
                artifact.build,
            )

            for source_idx, source in enumerate(artifact.sources):
                # 1.) Check timeout
                if timer.exceeded():
                    logger.warning("Exiting IPSW extract due to elapsed timeout after %ds", timer.elapsed_seconds)
                    sentry_sdk.metrics.distribution("ipsw.extract.artifacts_extracted", artifacts_extracted)
                    sentry_sdk.metrics.distribution("ipsw.extract.artifacts_failed", artifacts_failed)
                    return

                # 2.) Check whether source should be extracted
                sentry_sdk.set_tag("ipsw.artifact.source", source.file_name)
                if source.processing_state != ArtifactProcessingState.MIRRORED:
                    logger.info("Bypassing %s (state=%s)", source.file_name, source.processing_state)
                    continue

                with sentry_sdk.start_span(
                    attributes={"sentry.op": "ipsw.extract.source", "ipsw.artifact.source": source.file_name},
                    name=f"Extract source {source.file_name}",
                ) as source_span:
                    source_span.set_attribute("source.file_name", source.file_name)

                    # 3.) Download IPSW from mirror. If failing update meta-data.
                    log_disk_usage()
                    with sentry_sdk.start_span(
                        attributes={"sentry.op": "gcs.download"}, name=f"Download {source.file_name} from mirror"
                    ):
                        local_path = ipsw_storage.download_ipsw(source)

                    if local_path is None:
                        artifact.sources[source_idx].processing_state = ArtifactProcessingState.MIRROR_CORRUPT
                        artifact.sources[source_idx].update_last_run()
                        ipsw_storage.update_source(artifact.key, artifact.sources[source_idx])
                        ipsw_storage.clean_local_dir()
                        source_span.status = "error"
                        source_span.set_attribute("symx.failure_reason", "internal_error")
                        artifacts_failed += 1
                        sentry_sdk.metrics.count(
                            "ipsw.extract.mirror_corrupt", 1, attributes={"platform": str(artifact.platform)}
                        )
                        continue

                    # 4.) Extract and upload symbols and update meta-data on success or failure.
                    unsafe_cleanup: IpswMountCleanupError | None = None
                    try:
                        with sentry_sdk.start_span(
                            attributes={"sentry.op": "ipsw.extract.run"},
                            name=f"IPSW extract+symsort {source.file_name}",
                        ):
                            request = IpswExtractionRequest(
                                platform=artifact.platform,
                                ipsw_path=local_path,
                                processing_dir=ipsw_storage.local_dir,
                                version=artifact.version,
                                build=artifact.build,
                                devices=tuple(source.devices),
                            )
                            result = extractor.extract(request)

                        with sentry_sdk.start_span(
                            attributes={"sentry.op": "gcs.upload_symbols"},
                            name=f"Upload symbols for {source.file_name}",
                        ):
                            ipsw_storage.upload_symbols(
                                result.prefix,
                                result.bundle_id,
                                result.symbols_dir,
                            )

                        shutil.rmtree(result.symbols_dir)
                        artifact.sources[source_idx].processing_state = ArtifactProcessingState.SYMBOLS_EXTRACTED
                        artifacts_extracted += 1
                        sentry_sdk.metrics.count(
                            "ipsw.extract.succeeded", 1, attributes={"platform": str(artifact.platform)}
                        )
                    except Exception as e:
                        if isinstance(e, IpswMountCleanupError):
                            unsafe_cleanup = e
                        sentry_sdk.capture_exception(e)
                        logger.warning(
                            "Symbol extraction failed for %s: %s. %s",
                            source.file_name,
                            e,
                            "Stopping worker; mount cleanup unresolved."
                            if unsafe_cleanup
                            else "Continuing with the next one.",
                            extra={"artifact": artifact, "source": source, "exception": e},
                        )
                        artifact.sources[source_idx].processing_state = ArtifactProcessingState.SYMBOL_EXTRACTION_FAILED
                        source_span.status = "error"
                        source_span.set_attribute("symx.failure_reason", "internal_error")
                        artifacts_failed += 1
                        sentry_sdk.metrics.count(
                            "ipsw.extract.failed", 1, attributes={"platform": str(artifact.platform)}
                        )
                    finally:
                        artifact.sources[source_idx].update_last_run()
                        try:
                            ipsw_storage.update_source(artifact.key, artifact.sources[source_idx])
                        except BaseException as update_error:
                            if unsafe_cleanup is not None:
                                unsafe_cleanup.add_note(
                                    f"Final failed-source metadata update also failed: {update_error}"
                                )
                                raise unsafe_cleanup

                            raise

                        if unsafe_cleanup is None:
                            ipsw_storage.clean_local_dir()

                    if unsafe_cleanup is not None:
                        # Propagate through the CLI's directory owner too: no
                        # recursive deletion and no next image/source/worker.
                        raise unsafe_cleanup

    sentry_sdk.metrics.distribution("ipsw.extract.artifacts_extracted", artifacts_extracted)
    sentry_sdk.metrics.distribution("ipsw.extract.artifacts_failed", artifacts_failed)


def _source_post_mirror_condition(source: IpswSource) -> bool:
    return (
        source.processing_state == ArtifactProcessingState.MIRRORED
        or source.processing_state == ArtifactProcessingState.INDEXED
        or source.processing_state == ArtifactProcessingState.MIRRORING_FAILED
    )


def _post_mirrored_filter(  # pyright: ignore [reportUnusedFunction]
    artifacts: Iterable[IpswArtifact],
) -> Sequence[IpswArtifact]:
    return [
        artifact
        for artifact in artifacts
        if any(not _source_post_mirror_condition(source) for source in artifact.sources)
    ]


sources = [
    "UniversalMac_26.3_25D5112c_Restore.ipsw",
    "AppleTV5,3_26.3_23K5611c_Restore.ipsw",
    "Apple_Vision_Pro_26.3_23N5613b_Restore.ipsw",
    "UniversalMac_26.3_25D125_Restore.ipsw",
    "Apple_Vision_Pro_26.3_23N620_Restore.ipsw",
    "Apple_Vision_Pro_26.4_23O5209m_Restore.ipsw",
    "UniversalMac_26.4_25E5218f_Restore.ipsw",
    "Apple_Vision_Pro_26.4_23O5220e_Restore.ipsw",
]


def migrate(ipsw_storage: IpswGcsStorage) -> None:
    meta_db = ipsw_storage.load_meta_snapshot().value

    for artifact in meta_db.artifacts.values():
        for source_idx, source in enumerate(artifact.sources):
            if source.file_name in sources:
                logger.info("\t%s (%s)" % (source.file_name, source.processing_state))
                sentry_sdk.set_tag("ipsw.artifact.source", source.file_name)
                if artifact.sources[source_idx].processing_state == ArtifactProcessingState.SYMBOL_EXTRACTION_FAILED:
                    logger.info("\tChanging %s to %s" % (source.file_name, ArtifactProcessingState.MIRRORED))
                    artifact.sources[source_idx].processing_state = ArtifactProcessingState.MIRRORED
                    artifact.sources[source_idx].update_last_run()
                    ipsw_storage.update_source(artifact.key, artifact.sources[source_idx])


# -- Default (production) implementations of injectable interfaces --


class _RealDownloader(Downloader):
    def download(self, url: str, filepath: Path) -> None:
        try_download_url_to_file(url, filepath)

    def verify(self, filepath: Path, source: IpswSource) -> bool:
        return verify_download(filepath, source)


class _RealSymbolExtractor(SymbolExtractor):
    def validate_deps(self) -> None:
        validate_shell_deps()

    def extract(self, request: IpswExtractionRequest) -> ExtractionResult:
        symbols_dir = extract_ipsw(request)
        return ExtractionResult(
            symbols_dir=symbols_dir,
            prefix=map_platform_to_prefix(request.platform),
            bundle_id=generate_bundle_id(request.ipsw_path.name),
        )
