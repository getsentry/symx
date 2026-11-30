from datetime import UTC, date, datetime

import pytest
from pydantic import HttpUrl, TypeAdapter

from symx.admin.actions import (
    AdminActionKind,
    AdminStore,
    ApplyBatchRequest,
    ApplyBatchResult,
    ApplyBatchStatus,
    IpswTarget,
    OtaTarget,
    WorkerDispatchResult,
    WorkerDispatchStatus,
)
from symx.admin.remote import append_apply_summary, execute_apply_request
from symx.ipsw.model import (
    ARTIFACTS_META_JSON as IPSW_META_JSON,
    IpswArtifact,
    IpswArtifactDb,
    IpswArtifactHashes,
    IpswPlatform,
    IpswReleaseStatus,
    IpswSource,
)
from symx.model import ArtifactProcessingState
from symx.ota.model import ARTIFACTS_META_JSON as OTA_META_JSON, OtaArtifact
from symx.ota.storage.gcs import ota_meta_store
from tests.fakes import FakeVersionedBucket


def _make_ipsw_payload() -> str:
    ipsw_db = IpswArtifactDb(
        artifacts={
            "iOS_18.0_22A100": IpswArtifact(
                platform=IpswPlatform.IOS,
                version="18.0",
                build="22A100",
                released=date(2024, 9, 1),
                release_status=IpswReleaseStatus.RELEASE,
                sources=[
                    IpswSource(
                        devices=["iPhone17,1"],
                        link=HttpUrl("https://updates.cdn-apple.com/test.ipsw"),
                        hashes=IpswArtifactHashes(sha1="abc", sha2=None),
                        size=123,
                        processing_state=ArtifactProcessingState.SYMBOLS_EXTRACTED,
                        mirror_path="mirror/ipsw/iOS/18.0/22A100/test.ipsw",
                        last_run=111,
                        last_modified=datetime(2024, 9, 3, 12, 0, 0),
                    )
                ],
            )
        }
    )
    return ipsw_db.model_dump_json()


def _make_ota_payload(*, download_path: str | None = "mirror/ota/ios/18.0/22A100/test.zip") -> str:
    ota_meta = {
        "ota-1": OtaArtifact(
            id="a" * 40,
            build="22A100",
            version="18.0",
            platform="ios",
            url="https://updates.cdn-apple.com/test.zip",
            hash="abc",
            hash_algorithm="SHA-1",
            description=[],
            devices=["iPhone17,1"],
            download_path=download_path,
            processing_state=ArtifactProcessingState.SYMBOL_EXTRACTION_FAILED,
            last_run=111,
            last_modified=datetime(2024, 9, 3, 12, 0, 0, tzinfo=UTC),
        )
    }
    return TypeAdapter(dict[str, OtaArtifact]).dump_json(ota_meta).decode("utf-8")


def test_execute_apply_request_refuses_stale_generation_without_downloading_body(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    request = ApplyBatchRequest(
        store=AdminStore.IPSW,
        action=AdminActionKind.QUEUE_EXTRACT,
        snapshot_id="ipsw-101__ota-202",
        base_generation=100,
        reason="retry extract",
        targets=(IpswTarget(artifact_key="iOS_18.0_22A100", link="https://updates.cdn-apple.com/test.ipsw"),),
    )
    bucket = FakeVersionedBucket()
    bucket.seed(IPSW_META_JSON, _make_ipsw_payload(), generation=101)
    monkeypatch.setattr("symx.admin.remote._bucket_for_storage", lambda storage: bucket)

    result = execute_apply_request("gs://bucket", request)

    assert result.status == ApplyBatchStatus.STALE_GENERATION
    assert result.remote_generation == 101
    assert bucket.download_calls == []
    assert bucket.upload_calls == []


def test_execute_apply_request_handles_concurrent_write_between_reload_and_download(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    request = ApplyBatchRequest(
        store=AdminStore.IPSW,
        action=AdminActionKind.QUEUE_EXTRACT,
        snapshot_id="ipsw-100__ota-202",
        base_generation=100,
        reason="retry extract",
        targets=(IpswTarget(artifact_key="iOS_18.0_22A100", link="https://updates.cdn-apple.com/test.ipsw"),),
    )
    bucket = FakeVersionedBucket()
    bucket.seed(IPSW_META_JSON, _make_ipsw_payload(), generation=100)
    bucket.before_download.append(lambda: bucket.seed(IPSW_META_JSON, _make_ipsw_payload(), generation=102))
    monkeypatch.setattr("symx.admin.remote._bucket_for_storage", lambda storage: bucket)

    result = execute_apply_request("gs://bucket", request)

    assert result.status == ApplyBatchStatus.STALE_GENERATION
    assert result.remote_generation == 102
    assert bucket.upload_calls == []


def test_execute_apply_request_handles_concurrent_write_before_upload_without_retrying(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    request = ApplyBatchRequest(
        store=AdminStore.IPSW,
        action=AdminActionKind.QUEUE_EXTRACT,
        snapshot_id="ipsw-100__ota-202",
        base_generation=100,
        reason="retry extract",
        targets=(IpswTarget(artifact_key="iOS_18.0_22A100", link="https://updates.cdn-apple.com/test.ipsw"),),
    )
    bucket = FakeVersionedBucket()
    bucket.seed(IPSW_META_JSON, _make_ipsw_payload(), generation=100)
    bucket.before_upload.append(lambda: bucket.seed(IPSW_META_JSON, _make_ipsw_payload(), generation=103))
    monkeypatch.setattr("symx.admin.remote._bucket_for_storage", lambda storage: bucket)

    result = execute_apply_request("gs://bucket", request)

    assert result.status == ApplyBatchStatus.STALE_GENERATION
    assert result.remote_generation == 103
    assert len(bucket.upload_calls) == 1


def test_execute_apply_request_reports_stale_when_remote_blob_is_absent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    request = ApplyBatchRequest(
        store=AdminStore.OTA,
        action=AdminActionKind.QUEUE_EXTRACT,
        snapshot_id="ipsw-100__ota-202",
        base_generation=202,
        reason="retry extract",
        targets=(OtaTarget(ota_key="ota-1"),),
    )
    bucket = FakeVersionedBucket()
    monkeypatch.setattr("symx.admin.remote._bucket_for_storage", lambda storage: bucket)

    result = execute_apply_request("gs://bucket", request)

    assert result.status == ApplyBatchStatus.STALE_GENERATION
    assert result.remote_generation == 0
    assert bucket.download_calls == []


def test_execute_apply_request_returns_validation_failed_without_uploading(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    request = ApplyBatchRequest(
        store=AdminStore.OTA,
        action=AdminActionKind.QUEUE_EXTRACT,
        snapshot_id="ipsw-100__ota-202",
        base_generation=202,
        reason="retry extract",
        targets=(OtaTarget(ota_key="ota-1"),),
    )
    bucket = FakeVersionedBucket()
    bucket.seed(OTA_META_JSON, _make_ota_payload(download_path=None), generation=202)
    monkeypatch.setattr("symx.admin.remote._bucket_for_storage", lambda storage: bucket)

    result = execute_apply_request("gs://bucket", request)

    assert result.status == ApplyBatchStatus.VALIDATION_FAILED
    assert result.remote_generation == 202
    assert bucket.upload_calls == []


def test_append_apply_summary_appends_to_existing_file(tmp_path) -> None:
    summary_path = tmp_path / "summary.md"
    summary_path.write_text("existing summary\n")
    result = ApplyBatchResult(
        status=ApplyBatchStatus.APPLIED,
        store=AdminStore.IPSW,
        action=AdminActionKind.QUEUE_EXTRACT,
        snapshot_id="ipsw-101__ota-202",
        base_generation=101,
        remote_generation=101,
        targets=(IpswTarget(artifact_key="iOS_18.0_22A100", link="https://updates.cdn-apple.com/test.ipsw"),),
        reason="retry extract",
        applied_count=1,
        message="applied",
    )

    append_apply_summary(summary_path, result)

    content = summary_path.read_text()
    assert content.startswith("existing summary\n")
    assert "# Admin apply: applied" in content
    assert content.count("# Admin apply: applied") == 1


def test_execute_apply_request_returns_worker_warning_after_successful_apply(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    request = ApplyBatchRequest(
        store=AdminStore.IPSW,
        action=AdminActionKind.QUEUE_EXTRACT,
        snapshot_id="ipsw-101__ota-202",
        base_generation=101,
        reason="retry extract",
        targets=(IpswTarget(artifact_key="iOS_18.0_22A100", link="https://updates.cdn-apple.com/test.ipsw"),),
    )
    bucket = FakeVersionedBucket()
    bucket.seed(IPSW_META_JSON, _make_ipsw_payload(), generation=101)

    monkeypatch.setattr("symx.admin.remote._bucket_for_storage", lambda storage: bucket)
    monkeypatch.setattr(
        "symx.admin.remote.ensure_worker_running",
        lambda request, status_callback=None: WorkerDispatchResult(
            workflow="symx-ipsw-extract.yml",
            status=WorkerDispatchStatus.DISPATCH_FAILED,
            detail="gh workflow run failed",
        ),
    )
    monkeypatch.setenv("GITHUB_RUN_ID", "555")

    result = execute_apply_request("gs://bucket", request)

    assert result.status == ApplyBatchStatus.APPLIED_WITH_WORKER_WARNING
    assert result.applied_count == 1
    assert result.remote_generation == 101
    assert bucket.upload_calls[0][2] == 101
    uploaded_db = IpswArtifactDb.model_validate_json(bucket.current_payload(IPSW_META_JSON) or "")
    uploaded_source = uploaded_db.artifacts["iOS_18.0_22A100"].sources[0]
    assert uploaded_source.processing_state == ArtifactProcessingState.MIRRORED
    assert uploaded_source.last_run == 555


def test_execute_apply_request_applies_ota_batch(monkeypatch: pytest.MonkeyPatch) -> None:
    request = ApplyBatchRequest(
        store=AdminStore.OTA,
        action=AdminActionKind.QUEUE_EXTRACT,
        snapshot_id="ipsw-101__ota-202",
        base_generation=202,
        reason="retry ota extract",
        targets=(OtaTarget(ota_key="ota-1"),),
    )
    bucket = FakeVersionedBucket()
    bucket.seed(OTA_META_JSON, _make_ota_payload(), generation=202)

    monkeypatch.setattr("symx.admin.remote._bucket_for_storage", lambda storage: bucket)
    monkeypatch.setattr(
        "symx.admin.remote.ensure_worker_running",
        lambda request, status_callback=None: WorkerDispatchResult(
            workflow="symx-ota-extract.yml",
            status=WorkerDispatchStatus.DISPATCHED,
            detail="dispatched",
        ),
    )
    monkeypatch.setenv("GITHUB_RUN_ID", "666")

    result = execute_apply_request("gs://bucket", request)
    assert result.status == ApplyBatchStatus.APPLIED
    assert result.applied_count == 1
    assert result.remote_generation == 202
    assert bucket.upload_calls[0][2] == 202

    reloaded = ota_meta_store(bucket).load().value
    assert reloaded["ota-1"].processing_state == ArtifactProcessingState.MIRRORED
    assert reloaded["ota-1"].last_run == 666
