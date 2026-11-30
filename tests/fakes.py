"""Shared test doubles."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta

from google.api_core.exceptions import NotFound, PreconditionFailed

from symx.model import Timeout


class FakeTimeout(Timeout):
    """A Timeout that uses a manually advanceable clock instead of real time."""

    def __init__(self, limit: timedelta) -> None:
        super().__init__(limit)
        self._elapsed = 0.0

    def exceeded(self) -> bool:
        return self._elapsed > self._limit_seconds

    @property
    def elapsed_seconds(self) -> int:
        return int(self._elapsed)

    def advance(self, seconds: float) -> None:
        self._elapsed += seconds


@dataclass
class _StoredObject:
    payload: str
    generation: int


class FakeVersionedBlob:
    """In-memory GCS blob handle modeling generation-matched preconditions."""

    def __init__(self, bucket: FakeVersionedBucket, name: str) -> None:
        self._bucket = bucket
        self.name = name
        self.generation: int | None = None

    def reload(self) -> None:
        self._bucket._run_hook(self._bucket.before_reload)
        self._bucket.reload_calls.append(self.name)
        stored = self._bucket._objects.get(self.name)

        if stored is None:
            raise NotFound(f"{self.name} not found")

        if self._bucket.unknown_generation_on_reload:
            self.generation = None
            return

        self.generation = stored.generation

    def download_as_text(self, *, if_generation_match: int | None = None) -> str:
        self._bucket._run_hook(self._bucket.before_download)
        self._bucket.download_calls.append((self.name, if_generation_match))
        stored = self._bucket._objects.get(self.name)

        if stored is None:
            raise NotFound(f"{self.name} not found")

        if if_generation_match is not None and stored.generation != if_generation_match:
            raise PreconditionFailed(
                f"Download precondition failed for {self.name}: expected={if_generation_match}, actual={stored.generation}"
            )

        if self._bucket.populate_generation_on_download:
            self.generation = stored.generation
        else:
            self.generation = None

        return stored.payload

    def upload_from_string(self, data: str, *, if_generation_match: int) -> None:
        self._bucket._run_hook(self._bucket.before_upload)
        self._bucket.upload_calls.append((self.name, data, if_generation_match))
        stored = self._bucket._objects.get(self.name)

        current_generation = stored.generation if stored is not None else 0
        if current_generation != if_generation_match:
            raise PreconditionFailed(
                f"Upload precondition failed for {self.name}: expected={if_generation_match}, actual={current_generation}"
            )

        new_generation = self._bucket._allocate_generation()
        self._bucket._objects[self.name] = _StoredObject(payload=data, generation=new_generation)
        self.generation = new_generation


class FakeVersionedBucket:
    """Stateful in-memory GCS bucket modeling atomic generations and race hooks."""

    def __init__(
        self,
        name: str = "test-bucket",
        *,
        populate_generation_on_download: bool = True,
        unknown_generation_on_reload: bool = False,
    ) -> None:
        self.name = name
        self.populate_generation_on_download = populate_generation_on_download
        self.unknown_generation_on_reload = unknown_generation_on_reload
        self._objects: dict[str, _StoredObject] = {}
        self._next_generation = 1
        self.reload_calls: list[str] = []
        self.download_calls: list[tuple[str, int | None]] = []
        self.upload_calls: list[tuple[str, str, int]] = []
        self.before_reload: list[Callable[[], object]] = []
        self.before_download: list[Callable[[], object]] = []
        self.before_upload: list[Callable[[], object]] = []

    def seed(self, blob_name: str, payload: str, *, generation: int | None = None) -> int:
        if generation is None:
            generation = self._allocate_generation()
        else:
            self._next_generation = max(self._next_generation, generation + 1)

        self._objects[blob_name] = _StoredObject(payload=payload, generation=generation)

        return generation

    def delete(self, blob_name: str) -> None:
        self._objects.pop(blob_name, None)

    def current_payload(self, blob_name: str) -> str | None:
        stored = self._objects.get(blob_name)
        return stored.payload if stored is not None else None

    def current_generation(self, blob_name: str) -> int:
        stored = self._objects.get(blob_name)
        return stored.generation if stored is not None else 0

    def blob(self, blob_name: str) -> FakeVersionedBlob:
        return FakeVersionedBlob(self, blob_name)

    def _allocate_generation(self) -> int:
        generation = self._next_generation
        self._next_generation += 1
        return generation

    @staticmethod
    def _run_hook(hooks: list[Callable[[], object]]) -> None:
        if hooks:
            hook = hooks.pop(0)
            hook()
