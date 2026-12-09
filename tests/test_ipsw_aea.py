"""Unit tests for IPSW AEA preflight and FCS-key retry policy."""

from __future__ import annotations

import json
import plistlib
import zipfile
from collections.abc import Generator, Sequence
from contextlib import contextmanager
from pathlib import Path
from subprocess import CompletedProcess

import pytest

from symx.ipsw.aea import preflight_ipsw_aea
from symx.ipsw.errors import IpswExtractError
from symx.ipsw.extract import IpswExtractionRequest
from symx.ipsw.image_plan import IpswImageTarget, build_extraction_plan
from symx.ipsw.model import IpswPlatform


def _make_aea_ipsw(tmp_path: Path) -> tuple[Path, IpswImageTarget]:
    processing_dir = tmp_path / "processing"
    processing_dir.mkdir()

    ipsw_path = tmp_path / "test.ipsw"
    build_manifest = {
        "BuildIdentities": [
            {
                "Manifest": {
                    "Cryptex1,SystemOS": {"Info": {"Path": "system.dmg.aea"}},
                    "OS": {"Info": {"Path": "filesystem.dmg.aea"}},
                },
                "Info": {"Variant": "Customer Erase Install (IPSW)"},
            }
        ]
    }
    with zipfile.ZipFile(ipsw_path, "w") as archive:
        archive.writestr("BuildManifest.plist", plistlib.dumps(build_manifest))
        archive.writestr("system.dmg.aea", b"dummy")

    request = IpswExtractionRequest(IpswPlatform.IPADOS, ipsw_path, processing_dir)

    return ipsw_path, build_extraction_plan(request).system_images[0]


def test_ipsw_aea_preflight_classifies_missing_key_failures(tmp_path: Path) -> None:
    ipsw_path, image = _make_aea_ipsw(tmp_path)
    pem_db = tmp_path / "fcs-keys.json"
    pem_db.write_text(json.dumps({"known-key": "known-value"}))
    key_attempts = 0

    def fake_run(command: Sequence[str]) -> CompletedProcess[bytes]:
        nonlocal key_attempts
        if "--info" in command:
            return CompletedProcess(
                args=list(command),
                returncode=0,
                stdout=(
                    "[com.apple.wkms.fcs-key-url]:\nhttps://wkms-public.apple.com/fcs-keys/missing-key=\n"
                ).encode(),
                stderr=b"",
            )
        key_attempts += 1
        return CompletedProcess(
            args=list(command),
            returncode=1,
            stdout=b"",
            stderr=b"\xe2\xa8\xaf failed to HPKE decrypt fcs-key: failed to connect to fcs-key URL: 403 Forbidden\n",
        )

    with pytest.raises(IpswExtractError, match="IPSW AEA preflight failed") as exc_info:
        preflight_ipsw_aea(ipsw_path, image, run_command=fake_run, pem_db_path=pem_db)

    message = str(exc_info.value)
    assert key_attempts == 1
    assert "selected_dmg=system.dmg.aea" in message
    assert "fcs_key=missing-key=" in message
    assert "vendored_db_hit=False" in message
    assert "failed to HPKE decrypt fcs-key: failed to connect to fcs-key URL: 403 Forbidden" in message


def test_ipsw_aea_preflight_retries_transient_fcs_key_lookup(tmp_path: Path) -> None:
    ipsw_path, image = _make_aea_ipsw(tmp_path)
    results = iter(
        [
            (
                1,
                b"",
                (
                    b"\xe2\xa8\xaf failed to HPKE decrypt fcs-key: failed to connect to fcs-key URL: "
                    b'Get "https://wkms-public.apple.com/fcs-keys/missing-key=": '
                    b"dial tcp: lookup wkms-public.apple.com: no such host\n"
                ),
            ),
            (0, b"key", b""),
        ]
    )
    key_attempts = 0
    sleeps: list[float] = []

    def fake_run(command: Sequence[str]) -> CompletedProcess[bytes]:
        nonlocal key_attempts
        if "--info" in command:
            return CompletedProcess(
                args=list(command),
                returncode=0,
                stdout=(
                    "[com.apple.wkms.fcs-key-url]:\nhttps://wkms-public.apple.com/fcs-keys/missing-key=\n"
                ).encode(),
                stderr=b"",
            )
        key_attempts += 1
        returncode, stdout, stderr = next(results)
        return CompletedProcess(args=list(command), returncode=returncode, stdout=stdout, stderr=stderr)

    preflight_ipsw_aea(ipsw_path, image, run_command=fake_run, pem_db_path=None, sleep=sleeps.append)

    assert key_attempts == 2
    assert sleeps == [2]


def test_ipsw_aea_preflight_omits_key_stdout_from_span_diagnostics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ipsw_path, image = _make_aea_ipsw(tmp_path)
    span_attrs: dict[str, object] = {}

    class RecordingSpan:
        def set_attribute(self, key: str, value: object) -> None:
            span_attrs[key] = value

    @contextmanager
    def recording_span(*args: object, **kwargs: object) -> Generator[RecordingSpan]:
        yield RecordingSpan()

    monkeypatch.setattr("symx.ipsw.aea.sentry_sdk.start_span", recording_span)

    def fake_run(command: Sequence[str]) -> CompletedProcess[bytes]:
        if "--info" in command:
            return CompletedProcess(
                args=list(command),
                returncode=0,
                stdout=b"[com.apple.wkms.fcs-key-url]:\nhttps://wkms-public.apple.com/fcs-keys/abc=\n",
                stderr=b"",
            )
        return CompletedProcess(args=list(command), returncode=0, stdout=b"derived-aea-key-material", stderr=b"")

    preflight_ipsw_aea(ipsw_path, image, run_command=fake_run, pem_db_path=None)

    assert "aea_key_probe.stdout" not in span_attrs
    assert all("derived-aea-key-material" not in str(value) for value in span_attrs.values())
