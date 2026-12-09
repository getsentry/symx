"""External ipsw IPSW DSC materializer."""

from __future__ import annotations

import os
import subprocess
from collections.abc import Callable, Generator
from contextlib import AbstractContextManager, contextmanager
from pathlib import Path

import sentry_sdk

from symx.diagnostics import (
    directory_data,
    directory_tree_stats,
    filter_ipsw_usage,
    ipsw_command_data,
    summarize_ipsw_stderr,
)
from symx.ipsw.aea import vendored_ipsw_pem_db_path
from symx.ipsw.errors import IpswExtractTimeoutError
from symx.ipsw.image_plan import IpswDscAttemptRequest
from symx.ipsw.materialization import (
    IpswDscMaterializationAttempt,
    IpswDscMaterialized,
    IpswDscNotPresent,
    IpswDscUnavailable,
    IpswDscUnavailableReason,
)
from symx.ipsw.mounts import (
    MountCheck,
    PopenFactory,
    ProcessGroupKiller,
    TimedBytesCommandRunner,
    _default_is_mount,
    _default_popen,
    _run_bytes_command,
    image_workspace,
    kill_process_group,
    managed_process,
)
from symx.telemetry import set_diagnostic

_DSC_EXTRACT_TIMEOUT_SECONDS = 60 * 20
_CLEANUP_TIMEOUT_SECONDS = 60
_UNSET_PEM_DB = object()

IpswDscMaterializer = Callable[[Path, IpswDscAttemptRequest], AbstractContextManager[IpswDscMaterializationAttempt]]


def extract_ipsw_dsc(
    ipsw_path: Path,
    attempt: IpswDscAttemptRequest,
    *,
    pem_db_path: Path | None | object = _UNSET_PEM_DB,
    popen: PopenFactory = _default_popen,
    kill_group: ProcessGroupKiller = kill_process_group,
) -> IpswDscMaterializationAttempt:
    """Invoke ``ipsw extract -d`` inside an already-created private attempt workspace."""
    arch = attempt.arch
    arch_label = str(arch) if arch else "default"
    output_dir = attempt.output_dir
    output_dir.mkdir()
    temp_dir = attempt.work_dir / "tmp"
    temp_dir.mkdir()

    resolved_pem_db = vendored_ipsw_pem_db_path() if pem_db_path is _UNSET_PEM_DB else pem_db_path
    assert resolved_pem_db is None or isinstance(resolved_pem_db, Path)

    with sentry_sdk.start_span(
        attributes={"sentry.op": "subprocess.ipsw_extract"},
        name=f"ipsw extract DSC ({arch_label})",
    ) as span:
        span.set_attribute("arch", arch_label)
        span.set_attribute("ipsw_path", str(ipsw_path))

        command: list[str] = [
            "ipsw",
            "extract",
            str(ipsw_path),
            "-d",
            "-o",
            str(output_dir),
            "-V",
            *attempt.image.selector_args,
        ]

        if resolved_pem_db is not None:
            command.extend(["--pem-db", str(resolved_pem_db)])

        if arch is not None:
            command.append("-a")
            command.append(str(arch))

        with managed_process(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=attempt.work_dir,
            env={**os.environ, "TMPDIR": str(temp_dir)},
            popen=popen,
            kill_group=kill_group,
        ) as process:
            try:
                # IPSW extraction is typically finished in a couple of minutes. Everything beyond 20 minutes is probably
                # stuck because the dmg mounter asks for a password or something similar.
                stdout, stderr = process.communicate(timeout=_DSC_EXTRACT_TIMEOUT_SECONDS)
            except subprocess.TimeoutExpired:
                kill_group(process)
                stdout, stderr = process.communicate(timeout=_CLEANUP_TIMEOUT_SECONDS)
                set_diagnostic(span, "ipsw_extract", ipsw_command_data(command, stdout, stderr, [output_dir]))
                span.status = "error"
                span.set_attribute("symx.failure_reason", "deadline_exceeded")
                raise IpswExtractTimeoutError(f"ipsw extract timed out for {ipsw_path} ({arch_label})")

            set_diagnostic(span, "ipsw_extract", ipsw_command_data(command, stdout, stderr, [output_dir]))
            if process.returncode != 0:
                stderr_text = filter_ipsw_usage(stderr).strip()
                if arch is not None and "no dyld_shared_cache files found matching the specified archs" in stderr_text:
                    span.set_attribute("materialization_outcome", "not_present")
                    return IpswDscNotPresent(arch=arch, message=stderr_text)

                span.status = "error"
                span.set_attribute("symx.failure_reason", "internal_error")
                stderr_summary = summarize_ipsw_stderr(stderr)
                detail = f": {stderr_summary}" if stderr_summary else ""

                return IpswDscUnavailable(
                    arch=arch,
                    reason=IpswDscUnavailableReason.INVOCATION_FAILED,
                    message=(
                        f"ipsw extract failed for {ipsw_path} ({arch_label}) "
                        f"with exit code {process.returncode}{detail}"
                    ),
                )

        extract_dir = output_dir
        if not any(extract_dir.iterdir()):
            set_diagnostic(span, "processing_dir", directory_data(output_dir))
            span.status = "error"
            span.set_attribute("symx.failure_reason", "internal_error")

            return IpswDscUnavailable(
                arch=arch,
                reason=IpswDscUnavailableReason.NO_EXTRACT_DIR,
                message=(
                    f"ipsw extract produced no dyld_shared_cache extraction directory for {ipsw_path} ({arch_label})"
                ),
            )

        set_diagnostic(span, "extract_dir", directory_data(extract_dir))
        set_diagnostic(span, "extract_output_tree", directory_tree_stats(extract_dir).to_span_data())

        return IpswDscMaterialized(arch=arch, extract_dir=extract_dir)


@contextmanager
def materialize_ipsw_dsc(
    ipsw_path: Path,
    attempt: IpswDscAttemptRequest,
    *,
    pem_db_path: Path | None | object = _UNSET_PEM_DB,
    popen: PopenFactory = _default_popen,
    kill_group: ProcessGroupKiller = kill_process_group,
    run_command: TimedBytesCommandRunner = _run_bytes_command,
    is_mount: MountCheck = _default_is_mount,
) -> Generator[IpswDscMaterializationAttempt, None, None]:
    """Run one DSC materialization attempt inside a fail-closed private workspace."""
    with image_workspace(attempt.work_dir, run_command=run_command, is_mount=is_mount):
        yield extract_ipsw_dsc(
            ipsw_path,
            attempt,
            pem_db_path=pem_db_path,
            popen=popen,
            kill_group=kill_group,
        )
