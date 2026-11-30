"""Optimistic-concurrency versioned JSON blob store backed by GCS."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol

from google.api_core.exceptions import NotFound, PreconditionFailed


class VersionedBlob(Protocol):
    """Minimal GCS blob surface required for generation-matched JSON reads and writes."""

    @property
    def generation(self) -> int | None: ...

    def reload(self) -> None: ...

    def download_as_text(self, *, if_generation_match: int | None = None) -> str: ...

    def upload_from_string(self, data: str, *, if_generation_match: int) -> None: ...


class VersionedBucket(Protocol):
    """Minimal GCS bucket surface required by :class:`VersionedJsonStore`."""

    def blob(self, blob_name: str) -> VersionedBlob: ...


class JsonCodec[T](Protocol):
    """Typed serialization boundary for a versioned JSON document."""

    def loads(self, raw: str) -> T: ...

    def dumps(self, value: T) -> str: ...

    def empty(self) -> T: ...

    def clone(self, value: T) -> T: ...


@dataclass(frozen=True)
class VersionedSnapshot[T]:
    """Point-in-time document state paired with its GCS object generation."""

    value: T
    generation: int
    exists: bool

    def __post_init__(self) -> None:
        if self.generation < 0:
            raise ValueError(f"generation must be non-negative, got {self.generation}")

        if self.exists and self.generation == 0:
            raise ValueError("Existing snapshot must have a positive generation")

        if not self.exists and self.generation != 0:
            raise ValueError(f"Absent snapshot must have generation 0, got {self.generation}")


class StaleGenerationError(RuntimeError):
    """Raised when a strict compare-and-swap observes a generation mismatch."""

    def __init__(self, expected_generation: int, actual_generation: int) -> None:
        self.expected_generation = expected_generation
        self.actual_generation = actual_generation
        super().__init__(f"Stale generation: expected={expected_generation}, actual={actual_generation}")


class VersionedJsonStore[T]:
    """Generation-matched JSON persistence over a single GCS blob.

    Separates concurrency mechanics (atomic load, retry-on-conflict, and strict
    single-shot CAS) from domain models and domain mutation policy.
    """

    def __init__(
        self,
        bucket: VersionedBucket,
        blob_name: str,
        codec: JsonCodec[T],
        *,
        load_attempts: int = 5,
    ) -> None:
        if load_attempts < 1:
            raise ValueError(f"load_attempts must be at least 1, got {load_attempts}")

        self._bucket = bucket
        self._blob_name = blob_name
        self._codec = codec
        self._load_attempts = load_attempts

    @property
    def blob_name(self) -> str:
        return self._blob_name

    def load(self) -> VersionedSnapshot[T]:
        """Atomically load the remote JSON document and its GCS generation.

        Returns ``exists=False`` and ``generation=0`` only when the remote blob is
        observed as absent (``NotFound``). Never coerces an unknown generation on an
        existing object to ``0``: if a transport/fake did not populate
        ``blob.generation`` on download, reloads the generation and re-downloads
        pinned with ``if_generation_match`` so payload bytes and generation always
        belong to the same object version.
        """
        for _ in range(self._load_attempts):
            blob = self._bucket.blob(self._blob_name)
            try:
                raw = blob.download_as_text()
            except NotFound:
                return VersionedSnapshot(value=self._codec.empty(), generation=0, exists=False)

            generation = blob.generation
            if generation is not None:
                if generation <= 0:
                    raise RuntimeError(
                        f"Invalid generation {generation} reported for existing blob {self._blob_name!r}"
                    )
                return VersionedSnapshot(value=self._codec.loads(raw), generation=generation, exists=True)

            generation = self._current_generation(blob)
            if generation == 0:
                return VersionedSnapshot(value=self._codec.empty(), generation=0, exists=False)

            pinned_blob = self._bucket.blob(self._blob_name)
            try:
                pinned_raw = pinned_blob.download_as_text(if_generation_match=generation)
            except NotFound:
                return VersionedSnapshot(value=self._codec.empty(), generation=0, exists=False)
            except PreconditionFailed:
                continue

            return VersionedSnapshot(value=self._codec.loads(pinned_raw), generation=generation, exists=True)

        raise RuntimeError(
            f"Failed to load consistent snapshot for {self._blob_name!r} after {self._load_attempts} attempts"
        )

    def update(
        self,
        mutate: Callable[[T], None],
        *,
        base: VersionedSnapshot[T] | None = None,
        max_attempts: int = 5,
    ) -> VersionedSnapshot[T]:
        """Apply ``mutate`` in an optimistic-concurrency read-modify-write loop.

        When ``base`` is supplied, the first attempt clones ``base.value`` and
        writes directly against ``base.generation`` without an extra download;
        caller state in ``base`` is never mutated. On ``PreconditionFailed``,
        reloads the latest remote snapshot and replays ``mutate``.
        """
        if max_attempts < 1:
            raise ValueError(f"max_attempts must be at least 1, got {max_attempts}")

        pending_base = base
        for _ in range(max_attempts):
            if pending_base is not None:
                snapshot = VersionedSnapshot(
                    value=self._codec.clone(pending_base.value),
                    generation=pending_base.generation,
                    exists=pending_base.exists,
                )
                pending_base = None
            else:
                snapshot = self.load()

            mutate(snapshot.value)
            payload = self._codec.dumps(snapshot.value)
            upload_blob = self._bucket.blob(self._blob_name)
            try:
                upload_blob.upload_from_string(payload, if_generation_match=snapshot.generation)
            except PreconditionFailed:
                continue

            new_generation = upload_blob.generation
            if new_generation is None or new_generation <= 0:
                new_generation = snapshot.generation + 1

            return VersionedSnapshot(value=snapshot.value, generation=int(new_generation), exists=True)

        raise RuntimeError(
            f"Failed to update {self._blob_name!r} after {max_attempts} attempts due to concurrent modifications"
        )

    def compare_and_swap[R](
        self,
        expected_generation: int,
        mutate: Callable[[T], R],
    ) -> tuple[VersionedSnapshot[T], R]:
        """Run a strict single-shot CAS against ``expected_generation`` (no retry).

        Checks the remote generation with a metadata-only ``reload()`` first so a
        stale request fails immediately without downloading the JSON payload.
        When the generation matches, downloads pinned with ``if_generation_match``
        so ``mutate`` never inspects or validates a newer generation.
        """
        if expected_generation < 0:
            raise ValueError(f"expected_generation must be non-negative, got {expected_generation}")

        probe_blob = self._bucket.blob(self._blob_name)
        remote_generation = self._current_generation(probe_blob)
        if remote_generation != expected_generation:
            raise StaleGenerationError(expected_generation=expected_generation, actual_generation=remote_generation)

        if expected_generation == 0:
            value = self._codec.empty()
        else:
            read_blob = self._bucket.blob(self._blob_name)

            try:
                raw = read_blob.download_as_text(if_generation_match=expected_generation)
            except NotFound:
                raise StaleGenerationError(expected_generation=expected_generation, actual_generation=0) from None
            except PreconditionFailed:
                actual = self._current_generation(self._bucket.blob(self._blob_name))
                raise StaleGenerationError(expected_generation=expected_generation, actual_generation=actual) from None

            value = self._codec.loads(raw)

        outcome = mutate(value)
        payload = self._codec.dumps(value)

        upload_blob = self._bucket.blob(self._blob_name)
        try:
            upload_blob.upload_from_string(payload, if_generation_match=expected_generation)
        except PreconditionFailed:
            actual = self._current_generation(self._bucket.blob(self._blob_name))
            raise StaleGenerationError(expected_generation=expected_generation, actual_generation=actual) from None

        new_generation = upload_blob.generation
        if new_generation is None or new_generation <= 0:
            new_generation = expected_generation + 1

        return VersionedSnapshot(value=value, generation=int(new_generation), exists=True), outcome

    def _current_generation(self, blob: VersionedBlob) -> int:
        try:
            blob.reload()
        except NotFound:
            return 0

        generation = blob.generation
        if generation is None or generation <= 0:
            raise RuntimeError(f"Failed to determine generation for existing blob {self._blob_name!r}")

        return int(generation)
