"""Tests for OtaGcsStorage metadata persistence, scoped updates, and CAS retries."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import cast

import pytest
from google.cloud.storage import Bucket
from pydantic import TypeAdapter

from symx.model import ArtifactProcessingState
from symx.ota.model import ARTIFACTS_META_JSON, OtaArtifact, OtaDelivery, OtaMetaData
from symx.ota.storage.gcs import OtaGcsStorage
from tests.fakes import FakeVersionedBucket

_OTA_META_ADAPTER = TypeAdapter(dict[str, OtaArtifact])


def _ota(
    *,
    artifact_id: str = "a" * 40,
    build: str = "22A100",
    version: str = "18.0",
    platform: str = "ios",
    hash_value: str = "hash1",
    processing_state: ArtifactProcessingState = ArtifactProcessingState.INDEXED,
    download_path: str | None = None,
    devices: list[str] | None = None,
    supported_models: list[str] | None = None,
    release_type: str | None = None,
    asset_type: str | None = None,
    delivery: OtaDelivery | None = None,
    prerequisite_build: str | None = None,
    last_run: int = 10,
    last_modified: datetime | None = None,
) -> OtaArtifact:
    return OtaArtifact(
        id=artifact_id,
        build=build,
        version=version,
        platform=platform,
        url=f"https://updates.cdn-apple.com/patches/{artifact_id}.zip",
        hash=hash_value,
        hash_algorithm="SHA-1",
        description=[],
        devices=devices or ["iPhone15,2"],
        supported_models=supported_models or [],
        download_path=download_path,
        processing_state=processing_state,
        release_type=release_type,
        asset_type=asset_type,
        delivery=delivery,
        prerequisite_build=prerequisite_build,
        last_run=last_run,
        last_modified=last_modified or datetime(2025, 1, 1, tzinfo=UTC),
    )


def _dump(meta: OtaMetaData) -> str:
    return _OTA_META_ADAPTER.dump_json(meta).decode("utf-8")


def _storage(bucket: FakeVersionedBucket) -> OtaGcsStorage:
    return OtaGcsStorage(cast(Bucket, bucket))


def test_load_meta_returns_none_when_remote_blob_is_absent() -> None:
    bucket = FakeVersionedBucket()
    storage = _storage(bucket)

    assert storage.load_meta() is None


def test_load_meta_fails_closed_when_existing_generation_is_unknown() -> None:
    bucket = FakeVersionedBucket(populate_generation_on_download=False, unknown_generation_on_reload=True)
    bucket.seed(ARTIFACTS_META_JSON, _dump({"k1": _ota()}), generation=50)
    storage = _storage(bucket)

    with pytest.raises(RuntimeError, match="Failed to determine generation"):
        storage.load_meta()


def test_save_meta_creates_absent_blob_with_generation_zero() -> None:
    bucket = FakeVersionedBucket()
    storage = _storage(bucket)

    saved = storage.save_meta({"k1": _ota()})

    assert set(saved) == {"k1"}
    assert [match for _, _, match in bucket.upload_calls] == [0]


def test_save_meta_retries_on_conflict_without_mutating_caller_theirs() -> None:
    bucket = FakeVersionedBucket()
    existing_ga = _ota(artifact_id="a" * 40, build="22A100", hash_value="same-hash")
    bucket.seed(ARTIFACTS_META_JSON, _dump({"ga": existing_ga}), generation=10)

    # Before first upload lands, another writer updates existing_ga's state and bumps generation to 11.
    concurrent = {"ga": existing_ga.model_copy(update={"processing_state": ArtifactProcessingState.MIRRORED})}
    bucket.before_upload.append(lambda: bucket.seed(ARTIFACTS_META_JSON, _dump(concurrent), generation=11))

    # Caller passes a beta duplicate with the same hash and different build.
    beta_item = _ota(artifact_id="b" * 40, build="22A99", hash_value="same-hash")
    theirs: OtaMetaData = {"beta": beta_item}

    storage = _storage(bucket)
    saved = storage.save_meta(theirs)

    assert [match for _, _, match in bucket.upload_calls] == [10, 11]
    assert saved["ga"].processing_state == ArtifactProcessingState.MIRRORED
    assert saved["beta"].processing_state == ArtifactProcessingState.INDEXED_DUPLICATE
    # Caller's input model was never mutated across retries.
    assert beta_item.processing_state == ArtifactProcessingState.INDEXED


def test_update_meta_item_preserves_concurrently_hydrated_metadata_on_conflict() -> None:
    initial = _ota(
        processing_state=ArtifactProcessingState.INDEXED,
        devices=["iPhone15,2"],
        supported_models=[],
        delivery=None,
        asset_type=None,
    )
    bucket = FakeVersionedBucket()
    bucket.seed(ARTIFACTS_META_JSON, _dump({"k1": initial}), generation=20)

    # Concurrently, an OTA metadata refresh hydrates catalog fields on the same key.
    hydrated = initial.model_copy(
        update={
            "devices": ["iPhone15,2", "iPhone16,1"],
            "supported_models": ["D83AP"],
            "delivery": "full",
            "asset_type": "com.apple.MobileAsset.SoftwareUpdate",
            "release_type": "Beta",
        }
    )
    bucket.before_upload.append(lambda: bucket.seed(ARTIFACTS_META_JSON, _dump({"k1": hydrated}), generation=21))

    # Meanwhile, mirror worker holds its older snapshot and marks k1 MIRRORED.
    stale_copy = initial.model_copy(deep=True)
    stale_copy.processing_state = ArtifactProcessingState.MIRRORED
    stale_copy.download_path = "mirror/ota/ios/18.0/22A100/file.zip"
    stale_copy.last_run = 777
    stale_copy.last_modified = datetime(2025, 3, 1, tzinfo=UTC)

    storage = _storage(bucket)
    updated = storage.update_meta_item("k1", stale_copy)

    assert [match for _, _, match in bucket.upload_calls] == [20, 21]
    persisted = updated["k1"]
    # Workflow state fields applied:
    assert persisted.processing_state == ArtifactProcessingState.MIRRORED
    assert persisted.download_path == "mirror/ota/ios/18.0/22A100/file.zip"
    assert persisted.last_run == 777
    assert persisted.last_modified == datetime(2025, 3, 1, tzinfo=UTC)
    # Concurrently hydrated catalog metadata preserved:
    assert persisted.devices == ["iPhone15,2", "iPhone16,1"]
    assert persisted.supported_models == ["D83AP"]
    assert persisted.delivery == "full"
    assert persisted.asset_type == "com.apple.MobileAsset.SoftwareUpdate"
    assert persisted.release_type == "Beta"


def test_update_meta_item_raises_when_key_missing_without_uploading() -> None:
    bucket = FakeVersionedBucket()
    bucket.seed(ARTIFACTS_META_JSON, _dump({"k1": _ota()}), generation=1)
    storage = _storage(bucket)

    with pytest.raises(KeyError, match="not found in remote meta-data"):
        storage.update_meta_item("missing", _ota())

    assert bucket.upload_calls == []


def test_bulk_update_meta_retries_and_preserves_unrelated_updates_and_hydrated_fields() -> None:
    k1 = _ota(artifact_id="1" * 40, processing_state=ArtifactProcessingState.SYMBOL_EXTRACTION_FAILED)
    k2 = _ota(artifact_id="2" * 40, processing_state=ArtifactProcessingState.MIRRORED)
    bucket = FakeVersionedBucket()
    bucket.seed(ARTIFACTS_META_JSON, _dump({"k1": k1, "k2": k2}), generation=30)

    # Concurrently, k2 finishes extraction and k1 gets hydrated with delivery="full".
    concurrent_k1 = k1.model_copy(update={"delivery": "full"})
    concurrent_k2 = k2.model_copy(update={"processing_state": ArtifactProcessingState.SYMBOLS_EXTRACTED})
    bucket.before_upload.append(
        lambda: bucket.seed(ARTIFACTS_META_JSON, _dump({"k1": concurrent_k1, "k2": concurrent_k2}), generation=31)
    )

    reset_k1 = k1.model_copy(update={"processing_state": ArtifactProcessingState.MIRRORED, "last_run": 888})
    storage = _storage(bucket)
    storage.bulk_update_meta({"k1": reset_k1})

    assert [match for _, _, match in bucket.upload_calls] == [30, 31]
    reloaded = storage.load_meta()
    assert reloaded is not None
    assert reloaded["k1"].processing_state == ArtifactProcessingState.MIRRORED
    assert reloaded["k1"].last_run == 888
    assert reloaded["k1"].delivery == "full"
    assert reloaded["k2"].processing_state == ArtifactProcessingState.SYMBOLS_EXTRACTED
