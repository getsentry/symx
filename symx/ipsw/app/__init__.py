import datetime
import tempfile
from pathlib import Path

import sentry_sdk
import typer
from google.cloud.storage import Client

from symx.gcs import parse_gcs_url
from symx.ipsw.extract import IpswExtractionRequest, extract_ipsw
from symx.ipsw.model import IpswPlatform
from symx.ipsw.mounts import extraction_directory
from symx.ipsw.runners import (
    extract as extract_runner,
)
from symx.ipsw.runners import (
    import_meta_from_appledb,
)
from symx.ipsw.runners import (
    migrate as migrate_runner,
)
from symx.ipsw.runners import (
    mirror as mirror_runner,
)
from symx.ipsw.storage.gcs import IpswGcsStorage
from symx.tools import validate_shell_deps

ipsw_app = typer.Typer()


def init_storage(local_dir: Path, storage: str) -> IpswGcsStorage | None:
    uri = parse_gcs_url(storage)
    if uri is None or uri.hostname is None:
        return None

    client = Client(project=uri.username)
    return IpswGcsStorage(local_dir, client.bucket(uri.hostname))


@ipsw_app.command()
def meta_sync(storage: str = typer.Option(..., "--storage", "-s", help="Storage")) -> None:
    """
    Synchronize meta-data with appledb.
    """
    with (
        sentry_sdk.start_span(parent_span=None, attributes={"sentry.op": "ipsw.meta_sync"}, name="IPSW meta-sync"),
        tempfile.TemporaryDirectory() as processing_dir,
    ):
        storage_backend = init_storage(Path(processing_dir), storage)
        if storage_backend:
            import_meta_from_appledb(storage_backend)


@ipsw_app.command()
def mirror(
    storage: str = typer.Option(..., "--storage", "-s", help="Storage"),
    timeout: int = typer.Option(
        345,
        "--timeout",
        "-t",
        help="timeout in minutes triggering an ordered shutdown after it elapsed",
    ),
) -> None:
    """
    Mirror all indexed artifacts.
    """
    with tempfile.TemporaryDirectory() as processing_dir:
        storage_backend = init_storage(Path(processing_dir), storage)
        if storage_backend:
            from symx.model import Timeout

            mirror_runner(storage_backend, Timeout(datetime.timedelta(minutes=timeout)))


@ipsw_app.command()
def extract(
    storage: str = typer.Option(..., "--storage", "-s", help="Storage"),
    timeout: int = typer.Option(
        345,
        "--timeout",
        "-t",
        help="timeout in minutes triggering an ordered shutdown after it elapsed",
    ),
) -> None:
    """
    Extract all mirrored artifacts and upload their binaries to the symbol store.
    """
    with extraction_directory() as processing_dir:
        storage_backend = init_storage(processing_dir, storage)

        if storage_backend:
            from symx.model import Timeout

            extract_runner(storage_backend, Timeout(datetime.timedelta(minutes=timeout)))


@ipsw_app.command()
def extract_file(
    ipsw_file: Path = typer.Argument(..., help="Path to a local IPSW file", exists=True),  # noqa: B008
    platform: IpswPlatform = typer.Option(..., "--platform", "-p", help="Platform (e.g. iOS, macOS, watchOS)"),  # noqa: B008
    output_dir: Path | None = typer.Option(None, "--output", "-o", help="Output directory (default: temp dir)"),  # noqa: B008
) -> None:
    """
    Extract symbols from a local IPSW file.
    """
    with sentry_sdk.start_span(
        parent_span=None, attributes={"sentry.op": "ipsw.extract_file"}, name=f"IPSW extract-file {ipsw_file.name}"
    ):
        validate_shell_deps()

        if output_dir is None:
            output_dir = Path(tempfile.mkdtemp(prefix="symx_ipsw_"))
            typer.echo(f"Output directory: {output_dir}")

        output_dir.mkdir(parents=True, exist_ok=True)

        request = IpswExtractionRequest.from_local_ipsw(platform, ipsw_file, output_dir)
        symbols_dir = extract_ipsw(request)

        typer.echo(f"Extracted symbols to: {symbols_dir}")


@ipsw_app.command()
def migrate(
    storage: str = typer.Option(..., "--storage", "-s", help="Storage"),
) -> None:
    """
    Migrate/Maintain storage
    """
    with (
        sentry_sdk.start_span(parent_span=None, attributes={"sentry.op": "ipsw.migrate"}, name="IPSW migrate"),
        tempfile.TemporaryDirectory() as processing_dir,
    ):
        storage_backend = init_storage(Path(processing_dir), storage)
        if storage_backend:
            migrate_runner(storage_backend)
