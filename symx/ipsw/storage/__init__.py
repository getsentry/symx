from collections.abc import Callable, Iterable, Iterator, Sequence
from pathlib import Path
from typing import Protocol

from symx.ipsw.model import IpswArtifact, IpswArtifactDb, IpswSource


class IpswStorage(Protocol):
    local_dir: Path

    def update_source(self, artifact_key: str, source: IpswSource) -> IpswArtifactDb:
        """Persist processing-state fields for one IPSW source without overwriting sibling sources."""
        ...

    def artifact_iter(
        self, filter_fun: Callable[[Iterable[IpswArtifact]], Sequence[IpswArtifact]]
    ) -> Iterator[IpswArtifact]: ...

    def upload_ipsw(self, artifact: IpswArtifact, downloaded_source: tuple[Path, IpswSource]) -> IpswArtifact: ...

    def download_ipsw(self, ipsw_source: IpswSource) -> Path | None: ...

    def upload_symbols(self, prefix: str, bundle_id: str, binary_dir: Path) -> None:
        """Upload symbol files without changing or persisting processing state."""
        ...

    def clean_local_dir(self) -> None: ...
