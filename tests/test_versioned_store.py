"""Unit tests for VersionedJsonStore optimistic concurrency and CAS semantics."""

from __future__ import annotations

import copy
import json

import pytest

from symx.versioned_store import StaleGenerationError, VersionedJsonStore, VersionedSnapshot
from tests.fakes import FakeVersionedBucket


class _DictCodec:
    def loads(self, raw: str) -> dict[str, object]:
        parsed = json.loads(raw)
        assert isinstance(parsed, dict)
        return parsed

    def dumps(self, value: dict[str, object]) -> str:
        return json.dumps(value, sort_keys=True)

    def empty(self) -> dict[str, object]:
        return {}

    def clone(self, value: dict[str, object]) -> dict[str, object]:
        return copy.deepcopy(value)


def _store(bucket: FakeVersionedBucket, blob_name: str = "meta.json") -> VersionedJsonStore[dict[str, object]]:
    return VersionedJsonStore(bucket, blob_name, _DictCodec())


def test_versioned_snapshot_enforces_existence_generation_invariant() -> None:
    VersionedSnapshot(value={}, generation=0, exists=False)
    VersionedSnapshot(value={}, generation=1, exists=True)

    with pytest.raises(ValueError, match="non-negative"):
        VersionedSnapshot(value={}, generation=-1, exists=False)
    with pytest.raises(ValueError, match="positive generation"):
        VersionedSnapshot(value={}, generation=0, exists=True)
    with pytest.raises(ValueError, match="generation 0"):
        VersionedSnapshot(value={}, generation=5, exists=False)


def test_load_absent_blob_returns_zero_generation_and_exists_false() -> None:
    bucket = FakeVersionedBucket()
    store = _store(bucket)

    snapshot = store.load()

    assert snapshot == VersionedSnapshot(value={}, generation=0, exists=False)
    assert bucket.download_calls == [("meta.json", None)]
    assert bucket.reload_calls == []


def test_load_existing_blob_uses_single_atomic_download() -> None:
    bucket = FakeVersionedBucket()
    bucket.seed("meta.json", json.dumps({"a": 1}), generation=42)
    store = _store(bucket)

    snapshot = store.load()

    assert snapshot == VersionedSnapshot(value={"a": 1}, generation=42, exists=True)
    assert bucket.download_calls == [("meta.json", None)]
    assert bucket.reload_calls == []


def test_load_missing_download_generation_reloads_and_redownloads_pinned() -> None:
    bucket = FakeVersionedBucket(populate_generation_on_download=False)
    bucket.seed("meta.json", json.dumps({"v": 1}), generation=100)
    store = _store(bucket)

    snapshot = store.load()

    assert snapshot == VersionedSnapshot(value={"v": 1}, generation=100, exists=True)
    assert bucket.reload_calls == ["meta.json"]
    assert bucket.download_calls == [("meta.json", None), ("meta.json", 100)]


def test_load_missing_download_generation_retries_when_concurrent_write_races_reload() -> None:
    bucket = FakeVersionedBucket(populate_generation_on_download=False)
    bucket.seed("meta.json", json.dumps({"v": 1}), generation=100)

    # First download has no generation header; after reload sees 100, a concurrent writer bumps to 101
    # before the pinned download runs, so pinned download hits PreconditionFailed and load() retries.
    bucket.before_download.extend(
        [
            lambda: None,
            lambda: bucket.seed("meta.json", json.dumps({"v": 2}), generation=101),
        ]
    )
    store = _store(bucket)

    snapshot = store.load()

    assert snapshot == VersionedSnapshot(value={"v": 2}, generation=101, exists=True)
    assert bucket.download_calls == [
        ("meta.json", None),
        ("meta.json", 100),
        ("meta.json", None),
        ("meta.json", 101),
    ]


def test_load_fails_closed_when_generation_cannot_be_determined() -> None:
    bucket = FakeVersionedBucket(populate_generation_on_download=False, unknown_generation_on_reload=True)
    bucket.seed("meta.json", json.dumps({"v": 1}), generation=100)
    store = _store(bucket)

    with pytest.raises(RuntimeError, match="Failed to determine generation"):
        store.load()


def test_update_creates_absent_blob_with_generation_zero() -> None:
    bucket = FakeVersionedBucket()
    store = _store(bucket)

    result = store.update(lambda data: data.__setitem__("created", True))

    assert result.exists is True
    assert result.generation == 1
    assert result.value == {"created": True}
    assert bucket.upload_calls == [("meta.json", '{"created": true}', 0)]


def test_update_with_base_skips_initial_download_and_does_not_mutate_base() -> None:
    bucket = FakeVersionedBucket()
    bucket.seed("meta.json", json.dumps({"existing": 1}), generation=50)
    base: VersionedSnapshot[dict[str, object]] = VersionedSnapshot(value={"existing": 1}, generation=50, exists=True)
    store = _store(bucket)

    result = store.update(lambda data: data.__setitem__("added", 2), base=base)

    assert bucket.download_calls == []
    assert bucket.upload_calls == [("meta.json", '{"added": 2, "existing": 1}', 50)]
    assert result.value == {"existing": 1, "added": 2}
    assert result.generation == 51
    assert base.value == {"existing": 1}


def test_update_retries_on_conflict_reloads_and_replays_mutation() -> None:
    bucket = FakeVersionedBucket()
    bucket.seed("meta.json", json.dumps({"a": 1}), generation=10)
    base: VersionedSnapshot[dict[str, object]] = VersionedSnapshot(value={"a": 1}, generation=10, exists=True)

    # Simulate a concurrent writer committing key "b" before our first upload lands.
    bucket.before_upload.append(lambda: bucket.seed("meta.json", json.dumps({"a": 1, "b": 2}), generation=11))
    store = _store(bucket)

    result = store.update(lambda data: data.__setitem__("c", 3), base=base)

    assert bucket.download_calls == [("meta.json", None)]
    assert [match for _, _, match in bucket.upload_calls] == [10, 11]
    assert result.value == {"a": 1, "b": 2, "c": 3}
    assert result.generation == 12
    assert base.value == {"a": 1}


def test_update_exhausts_max_attempts_on_persistent_conflict() -> None:
    bucket = FakeVersionedBucket()
    bucket.seed("meta.json", json.dumps({"n": 0}), generation=1)
    for next_gen in (2, 3, 4):
        bucket.before_upload.append(lambda g=next_gen: bucket.seed("meta.json", json.dumps({"n": g}), generation=g))
    store = _store(bucket)

    with pytest.raises(RuntimeError, match="after 3 attempts"):
        store.update(lambda data: data.__setitem__("mine", True), max_attempts=3)

    assert len(bucket.upload_calls) == 3


def test_update_does_not_upload_when_mutator_raises() -> None:
    bucket = FakeVersionedBucket()
    bucket.seed("meta.json", json.dumps({"a": 1}), generation=5)
    store = _store(bucket)

    def fail(data: dict[str, object]) -> None:
        data["partial"] = True
        raise ValueError("bad mutation")

    with pytest.raises(ValueError, match="bad mutation"):
        store.update(fail)

    assert bucket.upload_calls == []
    assert bucket.current_payload("meta.json") == json.dumps({"a": 1})


def test_compare_and_swap_succeeds_and_returns_mutator_outcome() -> None:
    bucket = FakeVersionedBucket()
    bucket.seed("meta.json", json.dumps({"count": 1}), generation=20)
    store = _store(bucket)

    def bump(data: dict[str, object]) -> int:
        data["count"] = 2
        return 1

    snapshot, outcome = store.compare_and_swap(20, bump)

    assert outcome == 1
    assert snapshot == VersionedSnapshot(value={"count": 2}, generation=21, exists=True)
    assert bucket.reload_calls == ["meta.json"]
    assert bucket.download_calls == [("meta.json", 20)]
    assert bucket.upload_calls == [("meta.json", '{"count": 2}', 20)]


def test_compare_and_swap_refuses_stale_generation_without_downloading_body() -> None:
    bucket = FakeVersionedBucket()
    bucket.seed("meta.json", json.dumps({"huge": "payload"}), generation=101)
    store = _store(bucket)
    mutator_called = False

    def mutate(data: dict[str, object]) -> int:
        nonlocal mutator_called
        mutator_called = True
        return 1

    with pytest.raises(StaleGenerationError) as exc_info:
        store.compare_and_swap(100, mutate)

    assert exc_info.value.expected_generation == 100
    assert exc_info.value.actual_generation == 101
    assert mutator_called is False
    assert bucket.download_calls == []
    assert bucket.upload_calls == []


def test_compare_and_swap_handles_concurrent_write_between_reload_and_download() -> None:
    bucket = FakeVersionedBucket()
    bucket.seed("meta.json", json.dumps({"v": 1}), generation=100)
    bucket.before_download.append(lambda: bucket.seed("meta.json", json.dumps({"v": 2}), generation=101))
    store = _store(bucket)
    mutator_called = False

    def mutate(data: dict[str, object]) -> int:
        nonlocal mutator_called
        mutator_called = True
        return 1

    with pytest.raises(StaleGenerationError) as exc_info:
        store.compare_and_swap(100, mutate)

    assert exc_info.value.expected_generation == 100
    assert exc_info.value.actual_generation == 101
    assert mutator_called is False
    assert bucket.upload_calls == []


def test_compare_and_swap_handles_concurrent_write_before_upload_without_retrying() -> None:
    bucket = FakeVersionedBucket()
    bucket.seed("meta.json", json.dumps({"v": 1}), generation=100)
    bucket.before_upload.append(lambda: bucket.seed("meta.json", json.dumps({"v": 2}), generation=105))
    store = _store(bucket)

    with pytest.raises(StaleGenerationError) as exc_info:
        store.compare_and_swap(100, lambda data: data.__setitem__("v", 99))

    assert exc_info.value.expected_generation == 100
    assert exc_info.value.actual_generation == 105
    assert len(bucket.upload_calls) == 1
    assert bucket.current_payload("meta.json") == json.dumps({"v": 2})


def test_compare_and_swap_reports_stale_when_blob_is_absent() -> None:
    bucket = FakeVersionedBucket()
    store = _store(bucket)

    with pytest.raises(StaleGenerationError) as exc_info:
        store.compare_and_swap(10, lambda data: None)

    assert exc_info.value.expected_generation == 10
    assert exc_info.value.actual_generation == 0
    assert bucket.download_calls == []


def test_compare_and_swap_propagates_validation_error_without_uploading() -> None:
    bucket = FakeVersionedBucket()
    bucket.seed("meta.json", json.dumps({"v": 1}), generation=10)
    store = _store(bucket)

    def reject(data: dict[str, object]) -> int:
        raise ValueError("validation failed")

    with pytest.raises(ValueError, match="validation failed"):
        store.compare_and_swap(10, reject)

    assert bucket.upload_calls == []
