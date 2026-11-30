from google.api_core.retry import Retry
from google.cloud.storage.bucket import Bucket
from google.cloud.storage.retry import ConditionalRetryPolicy

type _Timeout = float | tuple[float, float] | None
type _Retry = Retry | ConditionalRetryPolicy | None

class Blob:
    def __init__(
        self,
        name: str,
        bucket: Bucket,
        chunk_size: int | None = None,
        encryption_key: bytes | None = None,
        kms_key_name: str | None = None,
        generation: int | None = None,
    ) -> None: ...
    @property
    def name(self) -> str: ...
    @property
    def bucket(self) -> Bucket: ...
    @property
    def chunk_size(self) -> int | None: ...
    @chunk_size.setter
    def chunk_size(self, value: int | None) -> None: ...
    @property
    def generation(self) -> int | None: ...
    @property
    def md5_hash(self) -> str | None: ...
    def exists(
        self,
        *,
        if_generation_match: int | None = None,
        timeout: _Timeout = ...,
        retry: _Retry = ...,
    ) -> bool: ...
    def reload(
        self,
        *,
        if_generation_match: int | None = None,
        timeout: _Timeout = ...,
        retry: _Retry = ...,
    ) -> None: ...
    def download_to_filename(
        self,
        filename: str,
        *,
        if_generation_match: int | None = None,
        timeout: _Timeout = ...,
        retry: _Retry = ...,
    ) -> None: ...
    def download_as_bytes(
        self,
        *,
        if_generation_match: int | None = None,
        timeout: _Timeout = ...,
        retry: _Retry = ...,
    ) -> bytes: ...
    def download_as_text(
        self,
        *,
        encoding: str | None = None,
        if_generation_match: int | None = None,
        timeout: _Timeout = ...,
        retry: _Retry = ...,
    ) -> str: ...
    def upload_from_filename(
        self,
        filename: str,
        content_type: str | None = None,
        *,
        if_generation_match: int | None = None,
        timeout: _Timeout = ...,
        retry: _Retry = ...,
    ) -> None: ...
    def upload_from_string(
        self,
        data: str | bytes,
        content_type: str = "text/plain",
        *,
        if_generation_match: int | None = None,
        timeout: _Timeout = ...,
        retry: _Retry = ...,
    ) -> None: ...
