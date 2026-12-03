"""Unit tests for OTA payload-failure DSC inventory probing."""

from __future__ import annotations

import zipfile
from collections.abc import Generator, Sequence
from contextlib import contextmanager
from pathlib import Path
from subprocess import CompletedProcess

import pytest

from symx.ota.payload_probe import dsc_entries_from_ipsw_listing, probe_payload_dsc_inventory


def _record_probe_span(monkeypatch: pytest.MonkeyPatch) -> dict[str, object]:
    span_data: dict[str, object] = {}

    class RecordingSpan:
        def set_attribute(self, key: str, value: object) -> None:
            span_data[key] = value

    @contextmanager
    def recording_span(*args: object, **kwargs: object) -> Generator[RecordingSpan]:
        yield RecordingSpan()

    monkeypatch.setattr("symx.ota.payload_probe.sentry_sdk.start_span", recording_span)
    return span_data


def test_probe_payload_dsc_inventory_uses_zip_inventory_without_materializing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    artifact = tmp_path / "test.zip"
    with zipfile.ZipFile(artifact, "w") as archive:
        archive.writestr("AssetData/post.bom", b"fake-bom")
        archive.writestr("AssetData/payloadv2/payload.000", b"p0")
        archive.writestr("AssetData/payloadv2/payload.001", b"p1")
    span_data = _record_probe_span(monkeypatch)
    commands: list[list[str]] = []

    def fake_run(args: Sequence[str]) -> CompletedProcess[str]:
        commands.append(list(args))
        assert args[0] == "lsbom"
        return CompletedProcess(
            args=list(args),
            returncode=0,
            stdout="./System/Library/Caches/com.apple.dyld/dyld_shared_cache_armv7k\t100644\t0/0\n",
            stderr="",
        )

    probe_payload_dsc_inventory(artifact, run_command=fake_run)

    assert len(commands) == 1
    assert span_data["dsc_referenced"] is True
    assert span_data["payload_member_count"] == 2
    assert span_data["post_bom_dsc_match_count"] == 1


def test_probe_payload_dsc_inventory_keeps_zip_bom_evidence_without_payload_members(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    artifact = tmp_path / "test.zip"
    with zipfile.ZipFile(artifact, "w") as archive:
        archive.writestr("AssetData/post.bom", b"fake-bom")
    span_data = _record_probe_span(monkeypatch)

    def fake_run(args: Sequence[str]) -> CompletedProcess[str]:
        assert args[0] == "lsbom"
        return CompletedProcess(
            args=list(args),
            returncode=0,
            stdout="./System/Library/Caches/com.apple.dyld/dyld_shared_cache_arm64e\t100644\t0/0\n",
            stderr="",
        )

    probe_payload_dsc_inventory(artifact, run_command=fake_run)

    assert span_data["dsc_referenced"] is True
    assert span_data["payload_member_count"] == 0


def test_dsc_entries_from_ipsw_listing_parses_payload_and_bom_listing() -> None:
    listing = (
        "\n"
        "- [ PAYLOAD FILES    ] --------------------------------------------------\n"
        "\x1b[34m\x1b[1m   •\x1b[22m "
        "System/Library/Caches/com.apple.dyld/dyld_shared_cache_arm64e\x1b[0m\n"
        "- [ BOM FILES        ] --------------------------------------------------\n"
        "      (OTA might not actually contain all these files if it is a partial update file)\n"
        "\x1b[94m-rwxr-xr-x\x1b[0m "
        "\x1b[2m2026-07-03T05:47:41+02:00\x1b[22m "
        " \x1b[93m140MB\x1b[0m  "
        "\x1b[1m./System/DriverKit/System/Library/dyld/dyld_shared_cache_arm64e\x1b[0m\n"
    )

    assert dsc_entries_from_ipsw_listing(listing) == [
        "System/Library/Caches/com.apple.dyld/dyld_shared_cache_arm64e",
        "System/DriverKit/System/Library/dyld/dyld_shared_cache_arm64e",
    ]


def test_probe_payload_dsc_inventory_records_aea_dsc_listing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    artifact = tmp_path / "test.aea"
    artifact.write_bytes(b"AEA1")
    span_data = _record_probe_span(monkeypatch)
    commands: list[list[str]] = []

    def fake_run(args: Sequence[str]) -> CompletedProcess[str]:
        commands.append(list(args))
        assert "--payload" in args
        return CompletedProcess(
            args=list(args),
            returncode=0,
            stdout="System/Library/Caches/com.apple.dyld/dyld_shared_cache_arm64e\n",
            stderr="",
        )

    probe_payload_dsc_inventory(artifact, run_command=fake_run)

    assert len(commands) == 1
    assert span_data["is_aea_archive"] is True
    assert span_data["dsc_referenced"] is True


def test_probe_payload_dsc_inventory_records_aea_bom_dsc_references(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    artifact = tmp_path / "test.aea"
    artifact.write_bytes(b"AEA1")
    span_data = _record_probe_span(monkeypatch)
    commands: list[list[str]] = []

    def fake_run(args: Sequence[str]) -> CompletedProcess[str]:
        commands.append(list(args))
        if "--payload" in args:
            return CompletedProcess(
                args=list(args),
                returncode=1,
                stdout="- [ PAYLOAD FILES    ] --------------------------------------------------",
                stderr="Invalid/non-supported archive stream",
            )
        assert "--bom" in args
        return CompletedProcess(
            args=list(args),
            returncode=0,
            stdout="System/Library/Caches/com.apple.dyld/dyld_shared_cache_arm64e\n",
            stderr="",
        )

    probe_payload_dsc_inventory(artifact, run_command=fake_run)

    assert len(commands) == 2
    assert span_data["dsc_referenced"] is True


def test_probe_payload_dsc_inventory_handles_aea_without_dsc_references(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    artifact = tmp_path / "test.aea"
    artifact.write_bytes(b"AEA1")
    span_data = _record_probe_span(monkeypatch)

    def fake_run(args: Sequence[str]) -> CompletedProcess[str]:
        if "--payload" in args:
            return CompletedProcess(
                args=list(args),
                returncode=1,
                stdout="- [ PAYLOAD FILES    ] --------------------------------------------------",
                stderr="Invalid/non-supported archive stream",
            )
        return CompletedProcess(
            args=list(args),
            returncode=0,
            stdout="- [ BOM FILES        ] --------------------------------------------------",
            stderr="",
        )

    probe_payload_dsc_inventory(artifact, run_command=fake_run)

    assert span_data["dsc_referenced"] is False
