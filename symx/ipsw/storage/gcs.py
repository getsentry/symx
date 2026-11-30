import datetime
import logging
import shutil
from collections.abc import Callable, Iterable, Iterator, Sequence
from pathlib import Path

import sentry_sdk
import sentry_sdk.metrics
from google.cloud.storage import Bucket

from symx.gcs import (
    ARTIFACT_UPLOAD_CHUNK_SIZE,
    SYMX_GCS_RETRY,
    compare_md5_hash,
    try_download_to_filename,
    upload_symbol_binaries,
)
from symx.ipsw.mirror import verify_download
from symx.ipsw.model import (
    ARTIFACTS_META_JSON,
    IpswArtifact,
    IpswArtifactDb,
    IpswSource,
)
from symx.ipsw.storage import IpswStorage
from symx.model import ArtifactProcessingState
from symx.telemetry import set_diagnostic
from symx.versioned_store import VersionedBucket, VersionedJsonStore, VersionedSnapshot

logger = logging.getLogger(__name__)


class _IpswMetaCodec:
    def loads(self, raw: str) -> IpswArtifactDb:
        return IpswArtifactDb.model_validate_json(raw)

    def dumps(self, value: IpswArtifactDb) -> str:
        return value.model_dump_json()

    def empty(self) -> IpswArtifactDb:
        return IpswArtifactDb()

    def clone(self, value: IpswArtifactDb) -> IpswArtifactDb:
        return value.model_copy(deep=True)


def ipsw_meta_store(bucket: VersionedBucket) -> VersionedJsonStore[IpswArtifactDb]:
    """Create a generation-matched JSON store for ``ipsw_meta.json``."""
    return VersionedJsonStore(bucket, ARTIFACTS_META_JSON, _IpswMetaCodec())


def _ipsw_artifact_sort_by_released(artifact: IpswArtifact) -> datetime.date:
    if artifact.released:
        return artifact.released
    else:
        return datetime.date(datetime.MINYEAR, 1, 1)


def extract_filter(
    artifacts: Iterable[IpswArtifact],
) -> Sequence[IpswArtifact]:
    # we can extract from any source that has been mirrored
    return [
        artifact
        for artifact in artifacts
        if any(source.processing_state == ArtifactProcessingState.MIRRORED for source in artifact.sources)
    ]


def mirror_filter(
    artifacts: Iterable[IpswArtifact],
) -> Sequence[IpswArtifact]:
    # to mirror, we want all artifacts...
    # - that have a release date within this and the previous year and
    # - where some of its sources are still indexed
    return [
        artifact
        for artifact in artifacts
        if artifact.released is not None
        and artifact.released.year >= datetime.date.today().year - 1
        and any(source.processing_state == ArtifactProcessingState.INDEXED for source in artifact.sources)
    ]


class IpswGcsStorage(IpswStorage):
    def __init__(self, local_dir: Path, bucket: Bucket) -> None:
        self.local_dir = local_dir
        self.bucket = bucket
        self._meta_store = ipsw_meta_store(bucket)

    def load_meta_snapshot(self) -> VersionedSnapshot[IpswArtifactDb]:
        """Atomically load the IPSW metadata DB and its GCS generation."""
        return self._meta_store.load()

    def upload_ipsw(self, artifact: IpswArtifact, downloaded_source: tuple[Path, IpswSource]) -> IpswArtifact:
        ipsw_file, source = downloaded_source
        source_idx = artifact.sources.index(source)
        if not ipsw_file.is_file():
            raise RuntimeError("Path to upload must be a file")

        with sentry_sdk.start_span(
            attributes={"sentry.op": "gcs.upload_ipsw"}, name=f"Upload IPSW {source.file_name}"
        ) as span:
            file_size = ipsw_file.stat().st_size
            span.set_attribute("file_name", source.file_name)
            span.set_attribute("file_size_bytes", file_size)
            span.set_attribute("artifact_key", artifact.key)

            logger.info("Uploading IPSW %s (%dMiB) to %s", ipsw_file.name, file_size // (1024 * 1024), self.bucket.name)

            mirror_filename = f"mirror/ipsw/{artifact.platform}/{artifact.version}/{artifact.build}/{source.file_name}"
            blob = self.bucket.blob(mirror_filename)
            if blob.exists():
                # if the existing remote file has the same MD5 hash as the file we are about to upload, we can go on
                # without uploading and only update meta, since that means some meta is still set to INDEXED instead
                # of MIRRORED. On the other hand, if the hashes differ, then we have a problem and should be getting out
                if not compare_md5_hash(ipsw_file, blob):
                    logger.error("Trying to upload IPSW that already exists in mirror with a different MD5")
                    artifact.sources[source_idx].processing_state = ArtifactProcessingState.MIRRORING_FAILED
                    artifact.sources[source_idx].update_last_run()
                    span.status = "error"
                    span.set_attribute("symx.failure_reason", "internal_error")
                    return artifact
            else:
                blob.chunk_size = ARTIFACT_UPLOAD_CHUNK_SIZE
                # Allow ample time for each large chunk.
                blob.upload_from_filename(str(ipsw_file), timeout=3600, retry=SYMX_GCS_RETRY)
                logger.info("Upload finished for %s", source.file_name)
                sentry_sdk.metrics.distribution(
                    "gcs.upload.size_bytes", file_size, unit="byte", attributes={"type": "ipsw"}
                )

            artifact.sources[source_idx].mirror_path = mirror_filename
            artifact.sources[source_idx].processing_state = ArtifactProcessingState.MIRRORED
            artifact.sources[source_idx].update_last_run()

        return artifact

    def update_source(self, artifact_key: str, source: IpswSource, *, max_attempts: int = 5) -> IpswArtifactDb:
        """Persist processing-state fields for one IPSW source without overwriting sibling sources."""
        target_link = str(source.link)

        def _apply(meta_db: IpswArtifactDb) -> None:
            remote_artifact = meta_db.get(artifact_key)
            if remote_artifact is None:
                raise KeyError(f"IPSW artifact {artifact_key!r} not found in remote meta-data")

            remote_source = next((s for s in remote_artifact.sources if str(s.link) == target_link), None)
            if remote_source is None:
                raise KeyError(f"IPSW source {target_link!r} not found in artifact {artifact_key!r}")

            remote_source.processing_state = source.processing_state
            remote_source.mirror_path = source.mirror_path
            remote_source.last_run = source.last_run
            remote_source.last_modified = source.last_modified

        return self._meta_store.update(_apply, max_attempts=max_attempts).value

    def insert_new_artifacts(
        self,
        ipsw_metas: Iterable[IpswArtifact],
        *,
        base_snapshot: VersionedSnapshot[IpswArtifactDb] | None = None,
        max_attempts: int = 5,
    ) -> IpswArtifactDb:
        """Insert brand-new IPSW artifacts without overwriting existing artifact keys."""
        pending_metas = list(ipsw_metas)
        if not pending_metas:
            if base_snapshot is not None:
                return base_snapshot.value

            return self.load_meta_snapshot().value

        def _insert(meta_db: IpswArtifactDb) -> None:
            for ipsw_meta in pending_metas:
                if not meta_db.contains(ipsw_meta.key):
                    meta_db.upsert(ipsw_meta.key, ipsw_meta.model_copy(deep=True))

        return self._meta_store.update(_insert, base=base_snapshot, max_attempts=max_attempts).value

    def artifact_iter(
        self, filter_fun: Callable[[Iterable[IpswArtifact]], Sequence[IpswArtifact]]
    ) -> Iterator[IpswArtifact]:
        """
        This iterator refreshes the database with each yield. So if you do not change the (remote) data during the loop
        it will return the same item every time. Specifically the iter is meant to enable processing that results in a
        state-change of the artifacts sources.

        If you don't do that, don't use it. There is nothing wrong with iterating an offline-version of the meta-data if
        the processing is offline and doesn't need to interact with other (live) workflows.

        Using this iter is the opposite and allows us to work with the latest data and update meta-data to the latest
        state within the context of concurrent long-running workflows.
        :param filter_fun: a callable that expects some artifacts and returns a filtered list based on some condition
        """
        while True:
            meta_db = self.load_meta_snapshot().value
            if not meta_db.artifacts:
                logger.error("No artifacts in IPSW meta-data.")
                return

            filtered_artifacts = filter_fun(meta_db.artifacts.values())
            logger.info("Number of filtered artifacts:", extra={"filtered_artifacts": len(filtered_artifacts)})
            sorted_by_age_descending = sorted(filtered_artifacts, key=_ipsw_artifact_sort_by_released, reverse=True)

            if not sorted_by_age_descending:
                break

            yield sorted_by_age_descending[0]

    def download_ipsw(self, ipsw_source: IpswSource) -> Path | None:
        with sentry_sdk.start_span(
            attributes={"sentry.op": "gcs.download_ipsw"}, name=f"Download IPSW {ipsw_source.file_name}"
        ) as span:
            span.set_attribute("file_name", ipsw_source.file_name)
            set_diagnostic(span, "mirror_path", ipsw_source.mirror_path)

            logger.info("Downloading IPSW %s from mirror", ipsw_source.file_name)
            if ipsw_source.mirror_path is None:
                logger.error("Attempting to download IPSW without mirror path")
                span.status = "error"
                span.set_attribute("symx.failure_reason", "invalid_argument")
                return None

            blob = self.bucket.blob(ipsw_source.mirror_path)
            local_ipsw_path = self.local_dir / ipsw_source.file_name
            if not blob.exists():
                logger.error("IPSW mirror path no longer accessible: %s", ipsw_source.mirror_path)
                span.status = "error"
                span.set_attribute("symx.failure_reason", "not_found")
                return None

            if not (try_download_to_filename(blob, local_ipsw_path) and verify_download(local_ipsw_path, ipsw_source)):
                span.status = "error"
                span.set_attribute("symx.failure_reason", "internal_error")
                return None

            if local_ipsw_path.exists():
                span.set_attribute("downloaded_bytes", local_ipsw_path.stat().st_size)

            return local_ipsw_path

    def upload_symbols(self, prefix: str, bundle_id: str, binary_dir: Path) -> None:
        """Upload files only; the extraction runner owns the final source state."""
        upload_symbol_binaries(self.bucket, prefix, bundle_id, binary_dir)

    def clean_local_dir(self) -> None:
        for item in self.local_dir.iterdir():
            if item.is_dir():
                try:
                    shutil.rmtree(item)
                    logger.info("Removed directory as part of local storage cleanup", extra={"directory": item})
                except Exception as e:
                    logger.error("Error occurred while removing directory.", extra={"directory": item, "exception": e})
            elif item.is_file() and item.suffix == ".ipsw":
                try:
                    item.unlink()
                    logger.info("Removed file as part of local storage cleanup.", extra={"file": item})
                except Exception as e:
                    logger.error("Error occurred while removing file.", extra={"file": item, "exception": e})
