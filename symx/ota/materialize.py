"""External ipsw OTA DSC materializer and strict schema-1 report validation."""

from __future__ import annotations

import logging
import stat
import subprocess
from collections.abc import Callable, Sequence
from pathlib import Path, PurePosixPath

import sentry_sdk
import sentry_sdk.metrics
from pydantic import ValidationError
from sentry_sdk.traces import Span

from symx.diagnostics import (
    format_command,
    subprocess_result_data,
    truncate_text,
)
from symx.model import Arch
from symx.ota.model import DYLD_SHARED_CACHE, OtaExtractError
from symx.ota.model.ipsw_report import OtaDscReport, OtaDscReportFile
from symx.ota.model.materialization import (
    OtaDscMaterializationAttempt,
    OtaDscMaterializationRequest,
    OtaDscMaterializationResult,
    OtaDscNotPresent,
    OtaDscProcessTerminatedError,
    OtaDscProtocolError,
    OtaDscSource,
    OtaDscUnavailable,
    OtaDscUnavailableReason,
)
from symx.telemetry import set_diagnostic

logger = logging.getLogger(__name__)

IPSW_OTA_DSC_JSON_CONTRACT_RELEASE = "3.1.721"

BytesCommandRunner = Callable[[Sequence[str]], subprocess.CompletedProcess[bytes]]
OtaDscMaterializer = Callable[[OtaDscMaterializationRequest], OtaDscMaterializationAttempt]


def _run_bytes_command(command: Sequence[str]) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True)


def extract_ota(
    request: OtaDscMaterializationRequest,
    *,
    run_command: BytesCommandRunner = _run_bytes_command,
) -> OtaDscMaterializationAttempt:
    """Materialize and validate one requested architecture, or the unfiltered non-macOS set."""
    with sentry_sdk.start_span(
        attributes={"sentry.op": "ota.extract.materialize_dsc"}, name="Materialize OTA DSCs"
    ) as span:
        span.set_attribute("artifact", str(request.local_ota))
        span.set_attribute("output_root", str(request.output_root))
        span.set_attribute("platform", request.platform)
        span.set_attribute("version", request.version)
        span.set_attribute("build", request.build)
        span.set_attribute("source_identity", request.bundle_id)
        set_diagnostic(
            span, "requested_arch", str(request.requested_arch) if request.requested_arch is not None else None
        )
        span.set_attribute("ipsw_contract_release", IPSW_OTA_DSC_JSON_CONTRACT_RELEASE)

        command = [
            "ipsw",
            "--no-color",
            "ota",
            "extract",
            str(request.local_ota),
            "--dyld",
        ]
        if request.requested_arch is not None:
            command.extend(["--dyld-arch", str(request.requested_arch)])

        command.extend(
            [
                "--json",
                "--output",
                str(request.output_root),
            ]
        )
        logger.info("Materializing OTA DSCs: %s", format_command(command))
        try:
            result = run_command(command)
        except OSError as error:
            span.status = "error"
            span.set_attribute("symx.failure_reason", "internal_error")
            span.set_attribute("failure_reason", str(error))
            sentry_sdk.metrics.count("ota.extract.materialization.failed", 1, attributes={"platform": request.platform})
            raise OtaDscProtocolError(f"Could not invoke OTA DSC materializer: {format_command(command)}") from error

        set_diagnostic(
            span,
            "subprocess",
            {
                "command": format_command(command),
                **subprocess_result_data(result),
            },
        )
        stderr = truncate_text(result.stderr)
        if stderr is not None:
            logger.info("ipsw OTA DSC diagnostics for %s:\n%s", request.local_ota.name, stderr)

        try:
            # A signal can interrupt even a valid-looking report. Never classify
            # artifact availability from the output of a terminated producer.
            if result.returncode < 0:
                raise OtaDscProcessTerminatedError(-result.returncode, result.stderr)

            report = _parse_ota_dsc_report(request, result)
            _set_materialization_report_data(span, report)
            _validate_report_process_contract(request, result, report)
            validated_files = _validate_reported_files(request, report)

            if request.requested_arch is not None and _is_clean_requested_arch_absence(report):
                sentry_sdk.metrics.count(
                    "ota.extract.materialization.not_present",
                    1,
                    attributes={"platform": request.platform, "arch": str(request.requested_arch)},
                )
                logger.info(
                    "OTA %s does not contain a %s DSC",
                    request.local_ota.name,
                    request.requested_arch,
                )
                return OtaDscNotPresent(arch=request.requested_arch, report=report)

            if not report.complete and not _has_only_excluded_family_failures(report, validated_files):
                phases = ", ".join(sorted({error.phase for error in report.errors}))
                return _record_materialization_unavailable(
                    span,
                    request,
                    OtaDscUnavailable(
                        reason=OtaDscUnavailableReason.INCOMPLETE,
                        report=report,
                        message=(
                            f"OTA DSC materialization was incomplete for {request.local_ota} "
                            f"with exit code {result.returncode}; phases={phases}"
                        ),
                    ),
                )

            if request.requested_arch is not None:
                mismatched_arches = sorted(
                    {entry.arch for entry, _, _ in validated_files if entry.arch != request.requested_arch}
                )
                if mismatched_arches:
                    raise OtaDscProtocolError(
                        f"ipsw reported architecture(s) {', '.join(mismatched_arches)} for "
                        f"requested architecture {request.requested_arch}"
                    )

            dscs = tuple(
                dsc
                for entry, relative_path, artifact in validated_files
                if (dsc := _supported_dsc_source(entry, relative_path, artifact)) is not None
            )
            set_diagnostic(
                span,
                "report_validation",
                {
                    "validated_dsc_count": len(validated_files),
                    "supported_primary_dsc_count": len(dscs),
                },
            )

            if not dscs:
                architectures = ", ".join(sorted({entry.arch for entry in report.files}))
                return _record_materialization_unavailable(
                    span,
                    request,
                    OtaDscUnavailable(
                        reason=OtaDscUnavailableReason.NO_SUPPORTED_PRIMARY,
                        report=report,
                        message=(
                            f"OTA DSC materialization produced no supported primary {DYLD_SHARED_CACHE} files "
                            f"for {request.local_ota}; reported architectures={architectures}"
                        ),
                    ),
                )

            if request.requested_arch is not None and (len(dscs) != 1 or dscs[0].arch != request.requested_arch):
                raise OtaDscProtocolError(
                    f"ipsw reported {len(dscs)} supported primary DSCs for requested architecture "
                    f"{request.requested_arch}; expected exactly one"
                )
        except OtaExtractError as error:
            span.status = "error"
            span.set_attribute("symx.failure_reason", "internal_error")
            span.set_attribute("failure_reason", str(error))
            sentry_sdk.metrics.count("ota.extract.materialization.failed", 1, attributes={"platform": request.platform})
            raise

        sentry_sdk.metrics.count("ota.extract.materialization.succeeded", 1, attributes={"platform": request.platform})
        sentry_sdk.metrics.distribution(
            "ota.extract.materialized_dscs", len(validated_files), attributes={"platform": request.platform}
        )
        logger.info("Materialized %d supported DSC(s) from %s", len(dscs), request.local_ota.name)
        return OtaDscMaterializationResult(dscs=dscs)


def _is_clean_requested_arch_absence(report: OtaDscReport) -> bool:
    """Recognize ipsw's structured result for a requested architecture it did not find."""
    return (
        not report.files
        and bool(report.errors)
        and all(error.phase == "dsc-discovery" and error.source == "" for error in report.errors)
    )


def _parse_ota_dsc_report(
    request: OtaDscMaterializationRequest,
    result: subprocess.CompletedProcess[bytes],
) -> OtaDscReport:
    try:
        return OtaDscReport.model_validate_json(result.stdout or b"")
    except ValidationError as error:
        raise OtaDscProtocolError(
            f"ipsw did not return a valid schema-1 JSON report for {request.local_ota} "
            f"(exit code {result.returncode}): {error.errors(include_url=False)[0]['msg']}"
        ) from error


def _validate_report_process_contract(
    request: OtaDscMaterializationRequest,
    result: subprocess.CompletedProcess[bytes],
    report: OtaDscReport,
) -> None:
    if report.complete and report.errors:
        raise OtaDscProtocolError(f"ipsw returned complete=true with structured errors for {request.local_ota}")

    if not report.complete and not report.errors:
        raise OtaDscProtocolError(f"ipsw returned complete=false without structured errors for {request.local_ota}")

    if report.complete != (result.returncode == 0):
        raise OtaDscProtocolError(
            f"ipsw report completeness disagrees with exit code {result.returncode} for {request.local_ota}"
        )

    if report.complete and not report.files:
        raise OtaDscProtocolError(f"ipsw returned a complete report with no DSC files for {request.local_ota}")


def _reported_dsc_arch(path: PurePosixPath) -> str:
    name = path.name
    if name.startswith("aot_shared_cache."):
        return "aot"
    if not name.startswith(f"{DYLD_SHARED_CACHE}_"):
        return ""
    return name.removeprefix(f"{DYLD_SHARED_CACHE}_").split(".", 1)[0]


def _validate_reported_files(
    request: OtaDscMaterializationRequest,
    report: OtaDscReport,
) -> list[tuple[OtaDscReportFile, PurePosixPath, Path]]:
    output_root = request.output_root.resolve(strict=False)
    seen_paths: set[Path] = set()
    validated: list[tuple[OtaDscReportFile, PurePosixPath, Path]] = []

    for entry in report.files:
        relative_path = PurePosixPath(entry.path)
        if not relative_path.parts or relative_path.is_absolute() or ".." in relative_path.parts or "\\" in entry.path:
            raise OtaDscProtocolError(
                f"ipsw report path must be a relative path beneath {request.output_root}: {entry.path!r}"
            )

        artifact = request.output_root.joinpath(*relative_path.parts)
        try:
            resolved_artifact = artifact.resolve(strict=True)
        except OSError as error:
            raise OtaDscProtocolError(f"ipsw reported DSC is not an existing regular file: {entry.path!r}") from error

        if not resolved_artifact.is_relative_to(output_root):
            raise OtaDscProtocolError(
                f"ipsw report path must be a relative path beneath {request.output_root}: {entry.path!r}"
            )

        if resolved_artifact in seen_paths:
            raise OtaDscProtocolError(f"ipsw report contains duplicate path: {entry.path!r}")

        seen_paths.add(resolved_artifact)

        # Deliberately reject a reported leaf symlink: ipsw must materialize an actual regular file.
        try:
            mode = artifact.stat(follow_symlinks=False).st_mode
        except OSError as error:
            raise OtaDscProtocolError(f"ipsw reported DSC is not an existing regular file: {entry.path!r}") from error
        if not stat.S_ISREG(mode):
            raise OtaDscProtocolError(f"ipsw reported DSC is not a regular file: {entry.path!r}")

        reported_arch = _reported_dsc_arch(relative_path)
        if reported_arch != entry.arch:
            raise OtaDscProtocolError(f"ipsw report architecture {entry.arch!r} does not match path {entry.path!r}")

        validated.append((entry, relative_path, artifact))

    return validated


def _path_contains_sequence(parts: tuple[str, ...], sequence: tuple[str, ...]) -> bool:
    width = len(sequence)
    return any(parts[index : index + width] == sequence for index in range(len(parts) - width + 1))


def _is_excluded_dsc_path(path: PurePosixPath) -> bool:
    return any(
        _path_contains_sequence(path.parts, ("System", subtree, "System", "Library"))
        for subtree in ("DriverKit", "x86Support")
    )


def _has_only_excluded_family_failures(
    report: OtaDscReport,
    validated_files: list[tuple[OtaDscReportFile, PurePosixPath, Path]],
) -> bool:
    # Match only canonical primary paths derived from validated report entries.
    # A sidecar establishes the family even when its primary is missing. This
    # also keeps malformed, unreported and legacy path-less errors conservative.
    excluded_families = {
        (str(path.with_name(f"{DYLD_SHARED_CACHE}_{entry.arch}")), entry.source)
        for entry, path, _ in validated_files
        if entry.arch in Arch and _is_excluded_dsc_path(path)
    }

    if not report.errors or not all(
        error.phase == "dsc-validation" and (error.path, error.source) in excluded_families for error in report.errors
    ):
        return False

    for error in report.errors:
        logger.warning("Ignoring DSC validation failure for excluded family %s: %s", error.path, error.message)

    return True


def _supported_dsc_source(
    entry: OtaDscReportFile,
    relative_path: PurePosixPath,
    artifact: Path,
) -> OtaDscSource | None:
    try:
        arch = Arch(entry.arch)
    except ValueError:
        return None

    if relative_path.name != f"{DYLD_SHARED_CACHE}_{arch}":
        return None

    if _is_excluded_dsc_path(relative_path):
        return None

    parent_parts = relative_path.parent.parts
    supported_parent = parent_parts[-3:] == ("System", "Library", "dyld") or parent_parts[-4:] == (
        "System",
        "Library",
        "Caches",
        "com.apple.dyld",
    )
    if not supported_parent:
        return None

    return OtaDscSource(arch=arch, artifact=artifact)


def _source_kind(source: str) -> str:
    if source in {"ota-asset", "payloadv2"}:
        return source
    if source.startswith("cryptex-"):
        return "cryptex"
    return "unknown"


def _set_materialization_report_data(span: Span, report: OtaDscReport) -> None:
    set_diagnostic(
        span,
        "report",
        {
            "schema_version": report.schema_version,
            "complete": report.complete,
            "reported_dsc_count": len(report.files),
            "architectures": sorted({entry.arch for entry in report.files}),
            "source_kinds": sorted({_source_kind(entry.source) for entry in report.files}),
            "errors": [
                {
                    "phase": error.phase,
                    "source": error.source,
                    "path": error.path,
                    "message": truncate_text(error.message, max_chars=500),
                }
                for error in report.errors
            ],
        },
    )


def _record_materialization_unavailable(
    span: Span,
    request: OtaDscMaterializationRequest,
    unavailable: OtaDscUnavailable,
) -> OtaDscUnavailable:
    span.set_attribute("unavailable_reason", str(unavailable.reason))
    sentry_sdk.metrics.count(
        "ota.extract.materialization.unavailable",
        1,
        attributes={"platform": request.platform, "reason": str(unavailable.reason)},
    )

    if unavailable.reason == OtaDscUnavailableReason.INCOMPLETE:
        span.status = "error"
        span.set_attribute("symx.failure_reason", "internal_error")
        span.set_attribute("failure_reason", unavailable.message)
        sentry_sdk.metrics.count("ota.extract.materialization.failed", 1, attributes={"platform": request.platform})
        sentry_sdk.metrics.count("ota.extract.materialization.incomplete", 1, attributes={"platform": request.platform})

    return unavailable
