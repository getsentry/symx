"""Unit tests for the external ipsw OTA DSC materializer and schema-1 report boundary."""

from __future__ import annotations

import json
import signal
from collections.abc import Sequence
from pathlib import Path
from subprocess import CompletedProcess

import pytest

from symx.diagnostics import MAX_SUBPROCESS_OUTPUT_CHARS, truncate_text
from symx.model import Arch
from symx.ota.materialize import extract_ota
from symx.ota.model.ipsw_report import OtaDscReport
from symx.ota.model.materialization import (
    OtaDscMaterializationRequest,
    OtaDscMaterializationResult,
    OtaDscNotPresent,
    OtaDscProcessTerminatedError,
    OtaDscProtocolError,
    OtaDscSource,
    OtaDscUnavailable,
    OtaDscUnavailableReason,
)


def _ota_materialization_request(
    tmp_path: Path,
    requested_arch: Arch | None = None,
) -> OtaDscMaterializationRequest:
    artifact = tmp_path / "test.ota"
    artifact.touch()
    return OtaDscMaterializationRequest(
        local_ota=artifact,
        output_root=tmp_path / "materialized",
        platform="macos",
        version="15.7.7",
        build="24G720",
        bundle_id="ota_test",
        requested_arch=requested_arch,
    )


def _ota_dsc_report(
    *,
    complete: bool,
    files: list[dict[str, str]],
    errors: list[dict[str, str]] | None = None,
    schema_version: int = 1,
) -> bytes:
    return json.dumps(
        {
            "schema_version": schema_version,
            "complete": complete,
            "files": files,
            "errors": errors or [],
        }
    ).encode()


def _touch_reported_file(output_root: Path, relative_path: str) -> Path:
    path = output_root / relative_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch()
    return path


def test_ota_dsc_report_retains_additive_failure_phases() -> None:
    report = OtaDscReport.model_validate_json(
        _ota_dsc_report(
            complete=False,
            files=[],
            errors=[{"phase": "future-phase", "source": "payloadv2", "message": "diagnostic only"}],
        )
    )

    assert report.errors[0].phase == "future-phase"


def test_extract_ota_uses_one_structured_dyld_materialization(tmp_path: Path) -> None:
    request = _ota_materialization_request(tmp_path)
    primary_path = "24G720__MacOS/System/Library/dyld/dyld_shared_cache_arm64e"
    subcache_path = f"{primary_path}.01"
    driverkit_path = "24G720__MacOS/System/DriverKit/System/Library/dyld/dyld_shared_cache_arm64e"
    for path in (primary_path, subcache_path, driverkit_path):
        _touch_reported_file(request.output_root, path)

    files = [
        {"path": primary_path, "arch": "arm64e", "source": "cryptex-system-arm64e"},
        {"path": subcache_path, "arch": "arm64e", "source": "cryptex-system-arm64e"},
        {"path": driverkit_path, "arch": "arm64e", "source": "cryptex-system-arm64e"},
    ]
    calls: list[list[str]] = []

    def fake_run(args: Sequence[str]) -> CompletedProcess[bytes]:
        calls.append(list(args))
        return CompletedProcess(
            args=list(args), returncode=0, stdout=_ota_dsc_report(complete=True, files=files), stderr=b""
        )

    result = extract_ota(request, run_command=fake_run)

    assert isinstance(result, OtaDscMaterializationResult)
    assert [(dsc.arch, dsc.artifact) for dsc in result.dscs] == [(Arch.ARM64E, request.output_root / primary_path)]
    assert calls == [
        [
            "ipsw",
            "--no-color",
            "ota",
            "extract",
            str(request.local_ota),
            "--dyld",
            "--json",
            "--output",
            str(request.output_root),
        ]
    ]


def test_extract_ota_requests_exactly_one_architecture(tmp_path: Path) -> None:
    request = _ota_materialization_request(tmp_path, Arch.X86_64)
    primary_path = "24G720__MacOS/System/Library/dyld/dyld_shared_cache_x86_64"
    _touch_reported_file(request.output_root, primary_path)
    calls: list[list[str]] = []

    def fake_run(args: Sequence[str]) -> CompletedProcess[bytes]:
        calls.append(list(args))
        return CompletedProcess(
            args=list(args),
            returncode=0,
            stdout=_ota_dsc_report(
                complete=True,
                files=[
                    {
                        "path": primary_path,
                        "arch": "x86_64",
                        "source": "cryptex-system-arm64e",
                    }
                ],
            ),
            stderr=b"",
        )

    result = extract_ota(request, run_command=fake_run)

    assert isinstance(result, OtaDscMaterializationResult)
    assert result.dscs == (OtaDscSource(arch=Arch.X86_64, artifact=request.output_root / primary_path),)
    assert calls == [
        [
            "ipsw",
            "--no-color",
            "ota",
            "extract",
            str(request.local_ota),
            "--dyld",
            "--dyld-arch",
            "x86_64",
            "--json",
            "--output",
            str(request.output_root),
        ]
    ]


def test_extract_ota_returns_clean_requested_arch_absence(tmp_path: Path) -> None:
    request = _ota_materialization_request(tmp_path, Arch.X86_64H)
    report = _ota_dsc_report(
        complete=False,
        files=[],
        errors=[
            {
                "phase": "dsc-discovery",
                "source": "",
                "message": "free-form text is not used for classification",
            }
        ],
    )

    result = extract_ota(
        request,
        run_command=lambda args: CompletedProcess(args=list(args), returncode=1, stdout=report, stderr=b""),
    )

    assert isinstance(result, OtaDscNotPresent)
    assert result.arch == Arch.X86_64H
    assert result.report.files == []


def test_extract_ota_returns_unavailable_for_source_attributed_requested_arch_absence(tmp_path: Path) -> None:
    request = _ota_materialization_request(tmp_path, Arch.X86_64H)
    report = _ota_dsc_report(
        complete=False,
        files=[],
        errors=[{"phase": "dsc-discovery", "source": "cryptex-system-x86_64", "message": "walk failed"}],
    )

    result = extract_ota(
        request,
        run_command=lambda args: CompletedProcess(args=list(args), returncode=1, stdout=report, stderr=b""),
    )

    assert isinstance(result, OtaDscUnavailable)
    assert result.reason == OtaDscUnavailableReason.INCOMPLETE
    assert "incomplete" in result.message


def test_extract_ota_returns_incomplete_report_without_fallback(tmp_path: Path) -> None:
    request = _ota_materialization_request(tmp_path)
    calls: list[list[str]] = []
    report = _ota_dsc_report(
        complete=False,
        files=[],
        errors=[{"phase": "dsc-discovery", "source": "", "message": "no caches"}],
    )

    def fake_run(args: Sequence[str]) -> CompletedProcess[bytes]:
        calls.append(list(args))
        return CompletedProcess(args=list(args), returncode=1, stdout=report, stderr=b"human diagnostic")

    result = extract_ota(request, run_command=fake_run)

    assert isinstance(result, OtaDscUnavailable)
    assert result.reason == OtaDscUnavailableReason.INCOMPLETE
    assert "incomplete" in result.message and "exit code 1" in result.message
    assert result.report.errors[0].phase == "dsc-discovery"
    assert len(calls) == 1
    assert "--json" in calls[0]


def test_extract_ota_rejects_partial_report_before_split(tmp_path: Path) -> None:
    request = _ota_materialization_request(tmp_path)
    primary_path = "24G720__MacOS/System/Library/dyld/dyld_shared_cache_arm64e"
    _touch_reported_file(request.output_root, primary_path)
    report = _ota_dsc_report(
        complete=False,
        files=[{"path": primary_path, "arch": "arm64e", "source": "payloadv2"}],
        errors=[{"phase": "payload-extract", "source": "payloadv2", "message": "one source failed"}],
    )

    result = extract_ota(
        request,
        run_command=lambda args: CompletedProcess(args=list(args), returncode=1, stdout=report, stderr=b""),
    )

    assert isinstance(result, OtaDscUnavailable)
    assert result.reason == OtaDscUnavailableReason.INCOMPLETE
    assert "incomplete" in result.message


@pytest.mark.parametrize(
    ("report", "error_match"),
    [
        (_ota_dsc_report(complete=True, files=[], schema_version=2), "schema-1 JSON report"),
        (
            json.dumps({"schema_version": 1, "complete": True, "files": [], "errors": [], "unexpected": True}).encode(),
            "schema-1 JSON report",
        ),
        (b"not json", "schema-1 JSON report"),
        (b"", "schema-1 JSON report"),
    ],
)
@pytest.mark.parametrize("returncode", [0, 1, 137])
def test_extract_ota_rejects_invalid_report_schema(
    tmp_path: Path,
    report: bytes,
    error_match: str,
    returncode: int,
) -> None:
    request = _ota_materialization_request(tmp_path)

    with pytest.raises(OtaDscProtocolError, match=error_match):
        extract_ota(
            request,
            run_command=lambda args: CompletedProcess(
                args=list(args), returncode=returncode, stdout=report, stderr=b"bad"
            ),
        )


@pytest.mark.parametrize(
    "signal_number, signal_name", [(signal.SIGKILL, "SIGKILL"), (signal.SIGTERM, "SIGTERM"), (127, "SIG127")]
)
@pytest.mark.parametrize("stdout", [b"", b'{"partial":', _ota_dsc_report(complete=True, files=[])])
def test_extract_ota_rejects_terminated_process_before_parsing_json(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    signal_number: int,
    signal_name: str,
    stdout: bytes,
) -> None:
    request = _ota_materialization_request(tmp_path)

    def unexpected_parse(*args: object) -> OtaDscReport:
        raise AssertionError("JSON parsing must not run after subprocess signal termination")

    monkeypatch.setattr("symx.ota.materialize._parse_ota_dsc_report", unexpected_parse)

    with pytest.raises(OtaDscProcessTerminatedError) as exc_info:
        extract_ota(
            request,
            run_command=lambda args: CompletedProcess(
                args=list(args),
                returncode=-signal_number,
                stdout=stdout,
                stderr=b"RawImagePatch returned -1",
            ),
        )

    error = exc_info.value
    assert error.signal_number == signal_number
    assert error.signal_name == signal_name
    assert signal_name in str(error)
    assert "RawImagePatch returned -1" in str(error)


@pytest.mark.parametrize("stderr", [None, b"", b"bad UTF-8: \xff", b"x" * 20_000])
def test_materializer_termination_retains_only_bounded_stderr(stderr: bytes | None) -> None:
    error = OtaDscProcessTerminatedError(signal.SIGKILL, stderr)

    assert error.stderr == truncate_text(stderr)
    assert (error.stderr or "<empty stderr>") in str(error)
    assert len(str(error)) < MAX_SUBPROCESS_OUTPUT_CHARS + 200
    assert not isinstance(error, OtaDscProtocolError)


def test_extract_ota_rejects_report_process_disagreement(tmp_path: Path) -> None:
    request = _ota_materialization_request(tmp_path)
    primary_path = "24G720__MacOS/System/Library/dyld/dyld_shared_cache_arm64e"
    _touch_reported_file(request.output_root, primary_path)
    report = _ota_dsc_report(
        complete=True,
        files=[{"path": primary_path, "arch": "arm64e", "source": "ota-asset"}],
    )

    with pytest.raises(OtaDscProtocolError, match="completeness disagrees with exit code 1"):
        extract_ota(
            request,
            run_command=lambda args: CompletedProcess(args=list(args), returncode=1, stdout=report, stderr=b""),
        )


@pytest.mark.parametrize("reported_path", ["../outside/dyld_shared_cache_arm64e", "/tmp/dyld_shared_cache_arm64e"])
def test_extract_ota_rejects_report_paths_outside_output_root(tmp_path: Path, reported_path: str) -> None:
    request = _ota_materialization_request(tmp_path)
    report = _ota_dsc_report(
        complete=True,
        files=[{"path": reported_path, "arch": "arm64e", "source": "ota-asset"}],
    )

    with pytest.raises(OtaDscProtocolError, match="relative path beneath"):
        extract_ota(
            request,
            run_command=lambda args: CompletedProcess(args=list(args), returncode=0, stdout=report, stderr=b""),
        )


def test_extract_ota_rejects_missing_reported_file(tmp_path: Path) -> None:
    request = _ota_materialization_request(tmp_path)
    missing_path = "24G720__MacOS/System/Library/dyld/dyld_shared_cache_arm64e"
    report = _ota_dsc_report(
        complete=True,
        files=[{"path": missing_path, "arch": "arm64e", "source": "ota-asset"}],
    )

    with pytest.raises(OtaDscProtocolError, match="regular file"):
        extract_ota(
            request,
            run_command=lambda args: CompletedProcess(args=list(args), returncode=0, stdout=report, stderr=b""),
        )


def test_extract_ota_rejects_reported_directory(tmp_path: Path) -> None:
    request = _ota_materialization_request(tmp_path)
    directory_path = "24G720__MacOS/System/Library/dyld/dyld_shared_cache_arm64e"
    (request.output_root / directory_path).mkdir(parents=True)
    report = _ota_dsc_report(
        complete=True,
        files=[{"path": directory_path, "arch": "arm64e", "source": "ota-asset"}],
    )

    with pytest.raises(OtaDscProtocolError, match="not a regular file"):
        extract_ota(
            request,
            run_command=lambda args: CompletedProcess(args=list(args), returncode=0, stdout=report, stderr=b""),
        )


def test_extract_ota_rejects_reported_symlink(tmp_path: Path) -> None:
    request = _ota_materialization_request(tmp_path)
    symlink_path = "24G720__MacOS/System/Library/dyld/dyld_shared_cache_arm64e"
    target = _touch_reported_file(request.output_root, f"{symlink_path}.target")
    (request.output_root / symlink_path).symlink_to(target.name)
    report = _ota_dsc_report(
        complete=True,
        files=[{"path": symlink_path, "arch": "arm64e", "source": "ota-asset"}],
    )

    with pytest.raises(OtaDscProtocolError, match="not a regular file"):
        extract_ota(
            request,
            run_command=lambda args: CompletedProcess(args=list(args), returncode=0, stdout=report, stderr=b""),
        )


def test_extract_ota_rejects_duplicate_report_paths(tmp_path: Path) -> None:
    request = _ota_materialization_request(tmp_path)
    primary_path = "24G720__MacOS/System/Library/dyld/dyld_shared_cache_arm64e"
    _touch_reported_file(request.output_root, primary_path)
    entry = {"path": primary_path, "arch": "arm64e", "source": "ota-asset"}
    report = _ota_dsc_report(complete=True, files=[entry, entry])

    with pytest.raises(OtaDscProtocolError, match="duplicate path"):
        extract_ota(
            request,
            run_command=lambda args: CompletedProcess(args=list(args), returncode=0, stdout=report, stderr=b""),
        )


def test_extract_ota_accepts_arm64e_x1_primary_cache(tmp_path: Path) -> None:
    request = _ota_materialization_request(tmp_path)
    arm64e_x1_path = "24R364__Watch8,3/System/Library/Caches/com.apple.dyld/dyld_shared_cache_arm64e_x1"
    _touch_reported_file(request.output_root, arm64e_x1_path)
    report = _ota_dsc_report(
        complete=True,
        files=[{"path": arm64e_x1_path, "arch": "arm64e_x1", "source": "ota-asset"}],
    )

    result = extract_ota(
        request,
        run_command=lambda args: CompletedProcess(args=list(args), returncode=0, stdout=report, stderr=b""),
    )

    assert isinstance(result, OtaDscMaterializationResult)
    assert result.dscs == (OtaDscSource(arch=Arch.ARM64E_X1, artifact=request.output_root / arm64e_x1_path),)


def test_extract_ota_accepts_x86_64h_primary_cache(tmp_path: Path) -> None:
    request = _ota_materialization_request(tmp_path, Arch.X86_64H)
    x86_64h_path = "24G720__MacOS/System/Library/dyld/dyld_shared_cache_x86_64h"
    _touch_reported_file(request.output_root, x86_64h_path)
    report = _ota_dsc_report(
        complete=True,
        files=[{"path": x86_64h_path, "arch": "x86_64h", "source": "cryptex-system-x86_64"}],
    )

    result = extract_ota(
        request,
        run_command=lambda args: CompletedProcess(args=list(args), returncode=0, stdout=report, stderr=b""),
    )

    assert isinstance(result, OtaDscMaterializationResult)
    assert result.dscs == (OtaDscSource(arch=Arch.X86_64H, artifact=request.output_root / x86_64h_path),)


def test_extract_ota_rejects_architecture_mismatch(tmp_path: Path) -> None:
    request = _ota_materialization_request(tmp_path, Arch.X86_64)
    arm_path = "24G720__MacOS/System/Library/dyld/dyld_shared_cache_arm64e"
    _touch_reported_file(request.output_root, arm_path)
    report = _ota_dsc_report(
        complete=True,
        files=[{"path": arm_path, "arch": "arm64e", "source": "cryptex-system-arm64e"}],
    )

    with pytest.raises(OtaDscProtocolError, match="reported architecture.*arm64e.*requested architecture x86_64"):
        extract_ota(
            request,
            run_command=lambda args: CompletedProcess(args=list(args), returncode=0, stdout=report, stderr=b""),
        )
