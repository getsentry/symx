"""IPSW extraction pipeline orchestrator: plan, preflight, mount, split, stage, and symsort."""

from __future__ import annotations

import logging
import re
import shutil
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from subprocess import CompletedProcess

import sentry_sdk

from symx.diagnostics import (
    decode_subprocess_output,
    directory_data,
    directory_tree_delta,
    directory_tree_stats,
    subprocess_result_data,
    summarize_ipsw_stderr,
    truncate_text,
)
from symx.directory_archive import (
    DirectoryArchiveError,
    DirectoryArchiver,
    SplitArchiveStaging,
    ZstdTarArchiver,
)
from symx.ipsw.aea import IpswAeaPreflight, preflight_ipsw_aea
from symx.ipsw.errors import IpswExtractError, IpswExtractTimeoutError, IpswMountCleanupError
from symx.ipsw.image_plan import (
    IpswDscAttemptRequest,
    IpswImageTarget,
    build_extraction_plan,
    macos_dsc_architectures,
    read_build_manifest,
)
from symx.ipsw.materialization import (
    IpswDscMaterialized,
    IpswDscNotPresent,
    IpswDscUnavailable,
)
from symx.ipsw.materialize import IpswDscMaterializer, materialize_ipsw_dsc
from symx.ipsw.model import IpswPlatform
from symx.ipsw.mounts import (
    IpswRosettaMounter,
    IpswSysMounter,
    mount_rosetta_image,
    mount_sys_image,
)
from symx.model import Arch
from symx.telemetry import set_diagnostic
from symx.tools import dyld_split, symsort

__all__ = [
    "DscSplitSource",
    "IpswExtractError",
    "IpswExtractTimeoutError",
    "IpswExtractionDeps",
    "IpswExtractionRequest",
    "IpswProductMetadata",
    "extract_ipsw",
    "find_rosetta_dsc_sources",
    "generate_bundle_id",
    "inspect_ipsw_product_metadata",
    "map_platform_to_prefix",
    "parse_symsorter_summary",
]

logger = logging.getLogger(__name__)

_SYMSORTER_SORTED_DEBUG_FILES_RE = re.compile(r"^Sorted (\d+) debug files$")
_SYMSORTER_CREATED_SOURCE_BUNDLES_RE = re.compile(r"^Created (\d+) source bundles$")
_ROSETTA_DSC_SOURCES = (
    ("x86_64", Path("System/Library/dyld/dyld_shared_cache_x86_64")),
    ("x86_64_x86Support", Path("System/x86Support/System/Library/dyld/dyld_shared_cache_x86_64")),
)

IpswSplitter = Callable[[Path, Path], CompletedProcess[bytes]]
IpswSymsortRunner = Callable[[Path, str, str, Path | Sequence[Path], bool], CompletedProcess[bytes]]


@dataclass(frozen=True)
class IpswProductMetadata:
    version: str | None = None
    build: str | None = None
    devices: tuple[str, ...] = ()


@dataclass(frozen=True)
class DscSplitSource:
    label: str
    artifact: Path


@dataclass(frozen=True)
class IpswExtractionRequest:
    platform: IpswPlatform
    ipsw_path: Path
    processing_dir: Path
    version: str | None = None
    build: str | None = None
    devices: tuple[str, ...] = ()

    @classmethod
    def from_local_ipsw(
        cls,
        platform: IpswPlatform,
        ipsw_path: Path,
        processing_dir: Path,
    ) -> IpswExtractionRequest:
        try:
            metadata = inspect_ipsw_product_metadata(ipsw_path)
        except Exception as error:
            logger.warning("Failed to inspect IPSW product metadata for %s: %s", ipsw_path.name, error)
            metadata = IpswProductMetadata()

        return cls(
            platform=platform,
            ipsw_path=ipsw_path,
            processing_dir=processing_dir,
            version=metadata.version,
            build=metadata.build,
            devices=metadata.devices,
        )


@dataclass(frozen=True)
class IpswExtractionDeps:
    """Injectable collaborator hooks for IPSW symbol extraction."""

    preflight_aea: IpswAeaPreflight = preflight_ipsw_aea
    mount_sys: IpswSysMounter = mount_sys_image
    mount_rosetta: IpswRosettaMounter = mount_rosetta_image
    materialize_dsc: IpswDscMaterializer = materialize_ipsw_dsc
    splitter: IpswSplitter = dyld_split
    archiver: DirectoryArchiver = field(default_factory=ZstdTarArchiver)
    symsort_runner: IpswSymsortRunner = symsort


def _default_deps() -> IpswExtractionDeps:
    return IpswExtractionDeps()


def inspect_ipsw_product_metadata(ipsw_path: Path) -> IpswProductMetadata:
    build_manifest = read_build_manifest(ipsw_path)
    return IpswProductMetadata(
        version=build_manifest.product_version,
        build=build_manifest.product_build_version,
        devices=build_manifest.supported_product_types,
    )


def parse_symsorter_summary(stdout: str | bytes | None, stderr: str | bytes | None) -> dict[str, int]:
    summary: dict[str, int] = {}
    for line in decode_subprocess_output(stdout).splitlines():
        if match := _SYMSORTER_SORTED_DEBUG_FILES_RE.match(line):
            summary["sorted_debug_files"] = int(match.group(1))
        elif match := _SYMSORTER_CREATED_SOURCE_BUNDLES_RE.match(line):
            summary["created_source_bundles"] = int(match.group(1))

    stderr_text = decode_subprocess_output(stderr)
    duplicate_warning_count = stderr_text.count("already exists")
    if duplicate_warning_count:
        summary["duplicate_debug_file_warnings"] = duplicate_warning_count

    return summary


def find_rosetta_dsc_sources(mount_point: Path) -> list[DscSplitSource]:
    sources: list[DscSplitSource] = []

    for label, relative_path in _ROSETTA_DSC_SOURCES:
        artifact = mount_point / relative_path
        if artifact.is_file():
            sources.append(DscSplitSource(label=label, artifact=artifact))

    return sources


def extract_ipsw(
    request: IpswExtractionRequest,
    *,
    deps: IpswExtractionDeps | None = None,
) -> Path:
    resolved_deps = deps if deps is not None else _default_deps()
    return _IpswExtractionRun(request, deps=resolved_deps).run()


def _split_dsc_file(dsc_root_file: Path, output: Path, splitter: IpswSplitter) -> None:
    with sentry_sdk.start_span(
        attributes={"sentry.op": "ipsw.dyld_split"}, name=f"Split IPSW DSC {dsc_root_file.name}"
    ) as span:
        span.set_attribute("dsc_root_file", str(dsc_root_file))
        result = splitter(dsc_root_file, output)
        set_diagnostic(span, "dyld_split", subprocess_result_data(result))
        set_diagnostic(span, "split_output_tree", directory_tree_stats(output).to_span_data())
        logger.info("IPSW split cache=%s output=%s returncode=%s", dsc_root_file, output, result.returncode)

        if result.returncode != 0:
            span.status = "error"
            span.set_attribute("symx.failure_reason", "internal_error")
            raise IpswExtractError(f"ipsw dyld split failed for {dsc_root_file}")


class _IpswExtractionRun:
    def __init__(self, request: IpswExtractionRequest, *, deps: IpswExtractionDeps | None = None) -> None:
        # Subprocesses run in private working directories, never the caller's
        # cwd. Make paths absolute without dereferencing the input's final
        # symlink: consuming that path must never unlink a different target.
        request = replace(
            request, ipsw_path=request.ipsw_path.absolute(), processing_dir=request.processing_dir.resolve()
        )
        self.request = request
        self._deps = deps if deps is not None else _default_deps()
        self.bundle_id = generate_bundle_id(request.ipsw_path.name)
        self.prefix = map_platform_to_prefix(request.platform)
        self.platform = request.platform

        if request.platform == IpswPlatform.MACOS:
            macos_dsc_architectures(request.version)

        if not request.processing_dir.is_dir():
            raise ValueError(f"IPSW processing path is expected to be a directory: {request.processing_dir}")

        self.processing_dir = request.processing_dir
        _log_directory_contents(self.processing_dir)

        if not request.ipsw_path.is_file():
            raise ValueError(f"IPSW path is expected to be a file: {request.ipsw_path}")

        self.ipsw_path = request.ipsw_path
        self._aea_preflight_complete: set[str] = set()

    def symbols_dir(self) -> Path:
        return self.processing_dir / "symbols"

    def run(self) -> Path:
        plan = build_extraction_plan(self.request)
        for image in (*plan.system_images, *plan.rosetta_images):
            logger.info(
                "IPSW image planned kind=%s member=%s selector=%s products=%d %s boards=%d %s",
                image.kind,
                image.member,
                image.selector,
                len(image.products),
                image.products[:8],
                len(image.boards),
                image.boards[:8],
            )

        if plan.unmatched_devices:
            logger.info(
                "IPSW unmatched source devices: count=%d examples=%s",
                len(plan.unmatched_devices),
                plan.unmatched_devices[:8],
            )

        try:
            with SplitArchiveStaging(
                archiver=self._deps.archiver,
                retain_on=(IpswMountCleanupError,),
            ) as staging:
                for image in plan.system_images:
                    self._preflight_aea(image)
                    self._symsort_sys_image(image)
                    before_count = len(staging)

                    for attempt in plan.attempts_for(image):
                        self._materialize_and_archive(attempt, staging)

                    if len(staging) == before_count:
                        raise IpswExtractError(
                            f"IPSW image {image.member}: none of the requested architectures has a usable DSC"
                        )

                for image in plan.rosetta_images:
                    for attempt in plan.attempts_for(image):
                        if attempt.arch == Arch.X86_64:
                            self._split_rosetta_dscs(attempt, staging)
                        else:
                            self._materialize_and_archive(attempt, staging)

                # Source ownership, not image/architecture ownership. No IPSW consumer
                # remains. Release the input before restoring one split batch at a time.
                logger.info("Deleting consumed IPSW file to save space: %s", self.ipsw_path)
                self.ipsw_path.unlink()
                for split_dir in staging.iter_restored():
                    self._symsort(split_dir)
        except DirectoryArchiveError as error:
            raise IpswExtractError(str(error)) from error

        for name in ("split_out", "dsc", "mounts"):
            directory = self.processing_dir / name
            if directory.exists():
                shutil.rmtree(directory)

        return self.symbols_dir()

    def _preflight_aea(self, image: IpswImageTarget) -> None:
        if image.member in self._aea_preflight_complete or not image.member.endswith(".aea"):
            return
        self._deps.preflight_aea(self.ipsw_path, image)
        self._aea_preflight_complete.add(image.member)

    def _materialize_and_archive(self, attempt: IpswDscAttemptRequest, staging: SplitArchiveStaging) -> None:
        with sentry_sdk.start_span(
            attributes={"sentry.op": "ipsw.extract.dsc_arch"}, name=f"{attempt.image.member} / {attempt.arch}"
        ) as span:
            span.set_attribute("image", attempt.image.member)
            set_diagnostic(span, "selector", attempt.image.selector)
            span.set_attribute("architecture", str(attempt.arch))
            with self._deps.materialize_dsc(self.ipsw_path, attempt) as outcome:
                match outcome:
                    case IpswDscNotPresent(message=message):
                        if attempt.arch is None:
                            raise IpswExtractError(
                                "unfiltered IPSW DSC materialization returned an architecture absence"
                            )

                        span.set_attribute("outcome", "not_present")
                        logger.info(
                            "IPSW DSC absent image=%s arch=%s: %s",
                            attempt.image.member,
                            attempt.arch,
                            summarize_ipsw_stderr(message) or truncate_text(message),
                        )
                        return
                    case IpswDscUnavailable(message=message):
                        raise IpswExtractError(message)
                    case IpswDscMaterialized(extract_dir=extract_dir):
                        span.set_attribute("outcome", "materialized")
                        self._ipsw_split(extract_dir, attempt, staging)

    def _archive_split(
        self,
        cache: Path,
        relative: Path,
        attempt: IpswDscAttemptRequest,
        staging: SplitArchiveStaging,
    ) -> None:
        # Include the exact image, architecture AND cache location. Two images
        # can contain different UUIDs at the same /usr/lib/... path.
        output = self.processing_dir / "split_out" / attempt.image.key / str(attempt.arch or "default") / relative
        staging.track_dir(output)
        _split_dsc_file(cache, output, self._deps.splitter)
        staged = staging.stage(output)
        logger.info(
            "IPSW split archived image=%s arch=%s cache=%s archive=%s",
            attempt.image.member,
            attempt.arch,
            relative,
            staged.archive_path,
        )

    def _symsort_sys_image(self, image: IpswImageTarget) -> None:
        workspace_root = self.processing_dir / "mounts" / image.key
        with self._deps.mount_sys(self.ipsw_path, image, workspace_root) as active_mount_point:
            self._symsort(active_mount_point, ignore_errors=True, record_input_tree=False)

    def _split_rosetta_dscs(self, attempt: IpswDscAttemptRequest, staging: SplitArchiveStaging) -> None:
        image = attempt.image
        with self._deps.mount_rosetta(self.ipsw_path, image, attempt.work_dir) as mount_point:
            sources = find_rosetta_dsc_sources(mount_point)
            if not sources:
                raise IpswExtractError(f"RosettaOS DMG contains no supported dyld_shared_cache files: {image.member}")

            for source in sources:
                self._archive_split(source.artifact, source.artifact.relative_to(mount_point), attempt, staging)

    def _ipsw_split(self, extract_dir: Path, attempt: IpswDscAttemptRequest, staging: SplitArchiveStaging) -> None:
        names = {f"dyld_shared_cache_{arch}" for arch in ((attempt.arch,) if attempt.arch else tuple(Arch))}
        primaries = sorted(
            path
            for path in extract_dir.rglob("dyld_shared_cache_*")
            if path.name in names and path.is_file() and not path.is_symlink()
        )
        if not primaries:
            raise IpswExtractError(f"Failed to find dyld_shared_cache root-file in {extract_dir}")

        for path in primaries:
            self._archive_split(path, path.relative_to(extract_dir), attempt, staging)

    def _symsort(self, split_dir: Path, ignore_errors: bool = False, record_input_tree: bool = True) -> None:
        output_dir = self.symbols_dir()
        logger.info("Symsorting %s -> %s", split_dir, output_dir)

        with sentry_sdk.start_span(
            attributes={"sentry.op": "ipsw.symsort"}, name=f"Symsort IPSW {self.bundle_id}"
        ) as span:
            span.set_attribute("bundle_id", self.bundle_id)
            set_diagnostic(span, "split_dir", directory_data(split_dir))
            if record_input_tree:
                set_diagnostic(span, "input_tree", directory_tree_stats(split_dir).to_span_data())

            output_tree_before = directory_tree_stats(output_dir)
            set_diagnostic(span, "output_dir", directory_data(output_dir))

            result = self._deps.symsort_runner(output_dir, self.prefix, self.bundle_id, split_dir, ignore_errors)
            set_diagnostic(span, "symsort", subprocess_result_data(result))
            set_diagnostic(span, "symsorter_summary", parse_symsorter_summary(result.stdout, result.stderr))

            output_tree_after = directory_tree_stats(output_dir)
            set_diagnostic(
                span, "output_tree_delta", directory_tree_delta(output_tree_before, output_tree_after).to_span_data()
            )
            set_diagnostic(span, "output_tree_total_after", output_tree_after.to_span_data())

            if result.returncode != 0:
                span.status = "error"
                span.set_attribute("symx.failure_reason", "internal_error")
                raise IpswExtractError(f"Symsorter failed for bundle {self.bundle_id}")


def generate_bundle_id(file_name: str) -> str:
    """Generate bundle ID from IPSW filename."""
    # Remove .ipsw extension and replace commas with underscores
    clean_name = file_name[:-5].replace(",", "_")
    return f"ipsw_{clean_name}"


def _log_directory_contents(directory: Path) -> None:
    if not directory.is_dir():
        return
    dir_contents = "\n".join(str(item.name) for item in directory.iterdir())
    logger.info("Contents of directory.", extra={"directory": directory, "contents": dir_contents})


def map_platform_to_prefix(ipsw_platform: IpswPlatform) -> str:
    # IPSWs differentiate between iPadOS and iOS while OTA doesn't, so we put them in the same prefix
    if ipsw_platform == IpswPlatform.IPADOS:
        prefix_platform = IpswPlatform.IOS
    else:
        prefix_platform = ipsw_platform

    # the symbols store prefixes are all lower-case
    return str(prefix_platform).lower()
