import logging
from pathlib import Path

import sentry_sdk
import sentry_sdk.metrics
from google.cloud.storage import Bucket, Client
from pydantic import TypeAdapter

from symx.gcs import (
    ARTIFACT_UPLOAD_CHUNK_SIZE,
    compare_md5_hash,
    parse_gcs_url,
    try_download_to_filename,
    upload_symbol_binaries,
)
from symx.model import ArtifactProcessingState
from symx.ota.meta import merge_meta_data
from symx.ota.mirror import check_ota_hash
from symx.ota.model import (
    ARTIFACTS_META_JSON,
    OtaArtifact,
    OtaMetaData,
    OtaStorage,
)
from symx.telemetry import set_diagnostic
from symx.versioned_store import VersionedBucket, VersionedJsonStore

logger = logging.getLogger(__name__)

_OTA_META_DATA = TypeAdapter(dict[str, OtaArtifact])


class _OtaMetaCodec:
    def loads(self, raw: str) -> OtaMetaData:
        return _OTA_META_DATA.validate_json(raw)

    def dumps(self, value: OtaMetaData) -> str:
        return _OTA_META_DATA.dump_json(value).decode("utf-8")

    def empty(self) -> OtaMetaData:
        return {}

    def clone(self, value: OtaMetaData) -> OtaMetaData:
        return {key: artifact.model_copy(deep=True) for key, artifact in value.items()}


def ota_meta_store(bucket: VersionedBucket) -> VersionedJsonStore[OtaMetaData]:
    """Create a generation-matched JSON store for ``ota_image_meta.json``."""
    return VersionedJsonStore(bucket, ARTIFACTS_META_JSON, _OtaMetaCodec())


def ota_mirror_path(ota_meta: OtaArtifact, ota_file: Path) -> str:
    return f"mirror/ota/{ota_meta.platform}/{ota_meta.version}/{ota_meta.build}/{ota_file.name}"


def _apply_ota_workflow_state(target: OtaArtifact, updated: OtaArtifact) -> None:
    target.processing_state = updated.processing_state
    target.download_path = updated.download_path
    target.last_run = updated.last_run
    target.last_modified = updated.last_modified


class OtaGcsStorage(OtaStorage):
    def __init__(self, bucket: Bucket) -> None:
        self.bucket = bucket
        self._meta_store = ota_meta_store(bucket)

    def name(self) -> str:
        return str(self.bucket.name)

    def save_meta(self, theirs: OtaMetaData) -> OtaMetaData:
        return self._meta_store.update(lambda ours: merge_meta_data(ours, theirs)).value

    def load_meta(self) -> OtaMetaData | None:
        snapshot = self._meta_store.load()
        if not snapshot.exists:
            logger.warning("Failed to load meta-data")
            return None

        return snapshot.value

    def save_ota(self, ota_meta_key: str, ota_meta: OtaArtifact, ota_file: Path) -> None:
        if not ota_file.is_file():
            raise RuntimeError("Path to upload must be a file")

        with sentry_sdk.start_span(
            attributes={"sentry.op": "gcs.upload_ota"}, name=f"Upload OTA {ota_file.name}"
        ) as span:
            file_size = ota_file.stat().st_size
            span.set_attribute("file_name", ota_file.name)
            span.set_attribute("file_size_bytes", file_size)

            logger.info("Uploading OTA %s (%dMiB) to %s", ota_file.name, file_size // (1024 * 1024), self.bucket.name)
            mirror_filename = ota_mirror_path(ota_meta, ota_file)
            blob = self.bucket.blob(mirror_filename)
            if blob.exists():
                # if the existing remote file has the same MD5 hash as the file we are about to upload, we can go on without
                # uploading and only update meta, since that means some meta is still set to INDEXED instead of MIRRORED.
                # On the other hand, if the hashes differ, then we have a problem and should be getting out
                if not compare_md5_hash(ota_file, blob):
                    span.status = "error"
                    span.set_attribute("symx.failure_reason", "internal_error")
                    return
            else:
                blob.chunk_size = ARTIFACT_UPLOAD_CHUNK_SIZE
                # Allow ample time for each large chunk.
                blob.upload_from_filename(str(ota_file), timeout=3600)
                logger.info("Upload finished for %s", ota_file.name)
                sentry_sdk.metrics.distribution(
                    "gcs.upload.size_bytes", file_size, unit="byte", attributes={"type": "ota"}
                )

        ota_meta.download_path = mirror_filename
        ota_meta.processing_state = ArtifactProcessingState.MIRRORED
        ota_meta.update_last_run()
        self.update_meta_item(ota_meta_key, ota_meta)

    def load_ota(self, ota: OtaArtifact, download_dir: Path) -> Path | None:
        with sentry_sdk.start_span(
            attributes={"sentry.op": "gcs.download_ota"}, name=f"Download OTA {ota.platform} {ota.version}"
        ) as span:
            span.set_attribute("platform", ota.platform)
            span.set_attribute("version", ota.version)
            set_diagnostic(span, "download_path", ota.download_path)

            if ota.download_path is None:
                logger.error("OTA %s %s has no mirror path", ota.platform, ota.version)
                span.status = "error"
                span.set_attribute("symx.failure_reason", "invalid_argument")
                return None

            blob = self.bucket.blob(ota.download_path)
            local_ota_path = download_dir / f"{ota.id}.zip"
            if not blob.exists():
                logger.error("OTA mirror path no longer accessible: %s", ota.download_path)
                span.status = "error"
                span.set_attribute("symx.failure_reason", "not_found")
                return None

            if not try_download_to_filename(blob, local_ota_path):
                span.status = "error"
                span.set_attribute("symx.failure_reason", "internal_error")
                return None

            if not check_ota_hash(ota, local_ota_path):
                logger.error("SHA1 mismatch between storage and meta-data for OTA %s %s", ota.platform, ota.version)
                span.status = "error"
                span.set_attribute("symx.failure_reason", "data_loss")
                return None

            if local_ota_path.exists():
                span.set_attribute("downloaded_bytes", local_ota_path.stat().st_size)
            return local_ota_path

    def update_meta_item(self, ota_meta_key: str, ota_meta: OtaArtifact, *, max_attempts: int = 5) -> OtaMetaData:
        """Persist processing-state fields for one OTA artifact without clobbering hydrated metadata."""

        def _apply(ours: OtaMetaData) -> None:
            existing = ours.get(ota_meta_key)
            if existing is None:
                raise KeyError(f"OTA artifact {ota_meta_key!r} not found in remote meta-data")

            _apply_ota_workflow_state(existing, ota_meta)

        return self._meta_store.update(_apply, max_attempts=max_attempts).value

    def bulk_update_meta(self, updates: dict[str, OtaArtifact], *, max_attempts: int = 5) -> None:
        """Apply multiple workflow-state updates in a single read-modify-write cycle.

        The generation check prevents clobbering unrelated concurrent writes, and scoped field
        updates preserve concurrently hydrated catalog metadata. On retry, the updated keys still
        apply their target workflow states; only use this for batch operations (like migrations)
        where the affected keys are not being concurrently processed by other workflows.
        """
        if not updates:
            return

        def _apply(ours: OtaMetaData) -> None:
            for key, updated in updates.items():
                existing = ours.get(key)
                if existing is None:
                    raise KeyError(f"OTA artifact {key!r} not found in remote meta-data")

                _apply_ota_workflow_state(existing, updated)

        self._meta_store.update(_apply, max_attempts=max_attempts)
        logger.info("Bulk updated meta-data", extra={"count": len(updates)})

    def upload_symbols(self, prefix: str, bundle_id: str, binary_dir: Path) -> None:
        """Upload files only; the extraction runner owns the final artifact state."""
        upload_symbol_binaries(self.bucket, prefix, bundle_id, binary_dir)


def init_storage(storage: str) -> OtaGcsStorage | None:
    uri = parse_gcs_url(storage)
    if uri is None or uri.hostname is None:
        return None

    client = Client(project=uri.username)
    return OtaGcsStorage(client.bucket(uri.hostname))
