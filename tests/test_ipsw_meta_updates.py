"""Tests for IPSW metadata persistence, batch inserts, and sibling-source CAS safety."""

from __future__ import annotations

from datetime import date, datetime
from pathlib import Path
from typing import cast

import pytest
from google.cloud.storage import Bucket
from pydantic import HttpUrl

from symx.ipsw.model import (
    ARTIFACTS_META_JSON,
    IpswArtifact,
    IpswArtifactDb,
    IpswPlatform,
    IpswReleaseStatus,
    IpswSource,
)
from symx.ipsw.runners import import_meta_from_appledb
from symx.ipsw.storage.gcs import IpswGcsStorage
from symx.model import ArtifactProcessingState
from symx.versioned_store import VersionedSnapshot
from tests.fakes import FakeVersionedBucket


def _source(
    filename: str,
    *,
    state: ArtifactProcessingState = ArtifactProcessingState.INDEXED,
    mirror_path: str | None = None,
    devices: list[str] | None = None,
    last_run: int = 1,
    last_modified: datetime | None = None,
) -> IpswSource:
    return IpswSource(
        devices=devices or ["iPhone15,2"],
        link=HttpUrl(f"https://updates.cdn-apple.com/iOS/{filename}"),
        processing_state=state,
        mirror_path=mirror_path,
        last_run=last_run,
        last_modified=last_modified or datetime(2025, 1, 1, 0, 0, 0),
    )


def _artifact(
    version: str,
    build: str,
    state: ArtifactProcessingState = ArtifactProcessingState.INDEXED,
    *,
    sources: list[IpswSource] | None = None,
) -> IpswArtifact:
    return IpswArtifact(
        platform=IpswPlatform.IOS,
        version=version,
        build=build,
        released=date(2025, 1, 1),
        release_status=IpswReleaseStatus.RELEASE,
        sources=sources or [_source(f"iPhone_{version}_{build}_Restore.ipsw", state=state)],
    )


def _storage(tmp_path: Path, bucket: FakeVersionedBucket) -> IpswGcsStorage:
    return IpswGcsStorage(tmp_path, cast(Bucket, bucket))


def test_load_meta_snapshot_returns_zero_only_for_observed_absence(tmp_path: Path) -> None:
    bucket = FakeVersionedBucket()
    storage = _storage(tmp_path, bucket)

    snapshot = storage.load_meta_snapshot()

    assert snapshot == VersionedSnapshot(value=IpswArtifactDb(), generation=0, exists=False)
    assert not (tmp_path / ARTIFACTS_META_JSON).exists()


def test_load_meta_snapshot_reloads_and_redownloads_unknown_existing_generation(tmp_path: Path) -> None:
    bucket = FakeVersionedBucket(populate_generation_on_download=False)
    db = IpswArtifactDb(artifacts={"iOS_18.0_22A100": _artifact("18.0", "22A100")})
    bucket.seed(ARTIFACTS_META_JSON, db.model_dump_json(), generation=321)
    storage = _storage(tmp_path, bucket)

    snapshot = storage.load_meta_snapshot()

    assert snapshot.exists is True
    assert snapshot.generation == 321
    assert set(snapshot.value.artifacts) == {"iOS_18.0_22A100"}
    assert bucket.reload_calls == [ARTIFACTS_META_JSON]
    assert bucket.download_calls == [(ARTIFACTS_META_JSON, None), (ARTIFACTS_META_JSON, 321)]


def test_insert_new_artifacts_uploads_batch_from_base_without_refreshing(tmp_path: Path) -> None:
    base_db = IpswArtifactDb(artifacts={"iOS_18.0_22A100": _artifact("18.0", "22A100")})
    bucket = FakeVersionedBucket()
    bucket.seed(ARTIFACTS_META_JSON, base_db.model_dump_json(), generation=123)
    storage = _storage(tmp_path, bucket)

    base_snapshot = VersionedSnapshot(value=base_db, generation=123, exists=True)
    new_artifacts = [_artifact("18.1", "22B100"), _artifact("18.2", "22C100")]

    updated = storage.insert_new_artifacts(new_artifacts, base_snapshot=base_snapshot)

    assert bucket.download_calls == []
    assert len(bucket.upload_calls) == 1
    _, payload, if_generation_match = bucket.upload_calls[0]
    assert if_generation_match == 123
    uploaded_db = IpswArtifactDb.model_validate_json(payload)
    assert set(uploaded_db.artifacts) == {"iOS_18.0_22A100", "iOS_18.1_22B100", "iOS_18.2_22C100"}
    assert set(updated.artifacts) == set(uploaded_db.artifacts)
    assert set(base_db.artifacts) == {"iOS_18.0_22A100"}


def test_insert_new_artifacts_refreshes_replays_and_does_not_overwrite_concurrent_keys(tmp_path: Path) -> None:
    base_db = IpswArtifactDb(artifacts={"iOS_18.0_22A100": _artifact("18.0", "22A100")})
    bucket = FakeVersionedBucket()
    bucket.seed(ARTIFACTS_META_JSON, base_db.model_dump_json(), generation=123)

    concurrent_other = _artifact("18.0.1", "22A101", ArtifactProcessingState.MIRRORED)
    concurrent_same = _artifact("18.1", "22B100", ArtifactProcessingState.MIRRORED)
    latest_db = IpswArtifactDb(
        artifacts={
            "iOS_18.0_22A100": _artifact("18.0", "22A100"),
            concurrent_other.key: concurrent_other,
            concurrent_same.key: concurrent_same,
        }
    )
    bucket.before_upload.append(lambda: bucket.seed(ARTIFACTS_META_JSON, latest_db.model_dump_json(), generation=124))

    storage = _storage(tmp_path, bucket)
    new_artifacts = [_artifact("18.1", "22B100"), _artifact("18.2", "22C100")]

    updated = storage.insert_new_artifacts(
        new_artifacts,
        base_snapshot=VersionedSnapshot(value=base_db, generation=123, exists=True),
    )

    assert bucket.download_calls == [(ARTIFACTS_META_JSON, None)]
    assert [match for _, _, match in bucket.upload_calls] == [123, 124]
    assert set(updated.artifacts) == {
        "iOS_18.0_22A100",
        concurrent_other.key,
        "iOS_18.1_22B100",
        "iOS_18.2_22C100",
    }
    assert updated.artifacts[concurrent_other.key].sources[0].processing_state == ArtifactProcessingState.MIRRORED
    # Already-inserted 18.1 was preserved rather than clobbered back to INDEXED.
    assert updated.artifacts["iOS_18.1_22B100"].sources[0].processing_state == ArtifactProcessingState.MIRRORED


def test_update_source_preserves_concurrent_sibling_source_update_on_conflict(tmp_path: Path) -> None:
    source_a = _source("iPhone_A.ipsw", state=ArtifactProcessingState.MIRRORED, mirror_path="mirror/A.ipsw")
    source_b = _source(
        "iPhone_B.ipsw", state=ArtifactProcessingState.SYMBOL_EXTRACTION_FAILED, mirror_path="mirror/B.ipsw"
    )
    initial_artifact = _artifact("18.0", "22A100", sources=[source_a, source_b])
    initial_db = IpswArtifactDb(artifacts={initial_artifact.key: initial_artifact})

    bucket = FakeVersionedBucket()
    bucket.seed(ARTIFACTS_META_JSON, initial_db.model_dump_json(), generation=10)

    # Concurrently, an admin rerun resets sibling source_b to MIRRORED and bumps generation to 11.
    concurrent_db = initial_db.model_copy(deep=True)
    concurrent_db.artifacts[initial_artifact.key].sources[1].processing_state = ArtifactProcessingState.MIRRORED
    concurrent_db.artifacts[initial_artifact.key].sources[1].last_run = 999
    bucket.before_upload.append(
        lambda: bucket.seed(ARTIFACTS_META_JSON, concurrent_db.model_dump_json(), generation=11)
    )

    # Meanwhile, the extraction worker marks source_a as SYMBOLS_EXTRACTED.
    updated_source_a = source_a.model_copy(deep=True)
    updated_source_a.processing_state = ArtifactProcessingState.SYMBOLS_EXTRACTED
    updated_source_a.last_run = 555
    updated_source_a.last_modified = datetime(2025, 2, 1, 12, 0, 0)

    storage = _storage(tmp_path, bucket)
    result = storage.update_source(initial_artifact.key, updated_source_a)

    assert [match for _, _, match in bucket.upload_calls] == [10, 11]
    persisted = result.artifacts[initial_artifact.key]
    assert persisted.sources[0].processing_state == ArtifactProcessingState.SYMBOLS_EXTRACTED
    assert persisted.sources[0].last_run == 555
    assert persisted.sources[1].processing_state == ArtifactProcessingState.MIRRORED
    assert persisted.sources[1].last_run == 999


def test_update_source_raises_without_uploading_when_artifact_or_source_missing(tmp_path: Path) -> None:
    artifact = _artifact("18.0", "22A100")
    bucket = FakeVersionedBucket()
    bucket.seed(ARTIFACTS_META_JSON, IpswArtifactDb(artifacts={artifact.key: artifact}).model_dump_json(), generation=1)
    storage = _storage(tmp_path, bucket)

    with pytest.raises(KeyError, match="not found in remote meta-data"):
        storage.update_source("iOS_99.0_99Z999", _source("missing.ipsw"))

    with pytest.raises(KeyError, match="not found in artifact"):
        storage.update_source(artifact.key, _source("other.ipsw"))

    assert bucket.upload_calls == []


def test_import_meta_from_appledb_passes_in_memory_db_and_reuses_generation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    existing_db = IpswArtifactDb(artifacts={"iOS_18.0_22A100": _artifact("18.0", "22A100")})
    bucket = FakeVersionedBucket()
    bucket.seed(ARTIFACTS_META_JSON, existing_db.model_dump_json(), generation=456)
    storage = _storage(tmp_path, bucket)

    class FakeImporter:
        instances: list[FakeImporter] = []

        def __init__(self, meta_db: IpswArtifactDb) -> None:
            self.meta_db = meta_db
            self.new_artifacts = [_artifact("18.1", "22B100"), _artifact("18.2", "22C100")]
            self.run_called = False
            self.instances.append(self)

        def run(self) -> None:
            self.run_called = True

    monkeypatch.setattr("symx.ipsw.runners.AppleDbIpswImport", FakeImporter)

    import_meta_from_appledb(storage)

    importer = FakeImporter.instances[0]
    assert importer.run_called is True
    assert set(importer.meta_db.artifacts) == {"iOS_18.0_22A100"}
    assert bucket.download_calls == [(ARTIFACTS_META_JSON, None)]
    assert len(bucket.upload_calls) == 1
    assert bucket.upload_calls[0][2] == 456
    assert not (tmp_path / ARTIFACTS_META_JSON).exists()
    persisted = IpswArtifactDb.model_validate_json(bucket.current_payload(ARTIFACTS_META_JSON) or "")
    assert set(persisted.artifacts) == {"iOS_18.0_22A100", "iOS_18.1_22B100", "iOS_18.2_22C100"}
