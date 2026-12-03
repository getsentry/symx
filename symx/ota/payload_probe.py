"""Diagnostic DSC inventory probing after OTA payload-extract failures."""

from __future__ import annotations

import re
import subprocess
import tempfile
import zipfile
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import TypedDict

import sentry_sdk

from symx.diagnostics import normalize_ipsw_output_line, strip_ansi, truncate_text
from symx.ota.classify import is_aea_archive, is_zip_archive
from symx.ota.model import DYLD_SHARED_CACHE
from symx.telemetry import set_diagnostic

PAYLOAD_FILE_NAME_RE = re.compile(r"(^|.*/)payloadv2/payload\.\d+$")
DYLD_BOM_ENTRY_RE = re.compile(
    r"^(?:\./)?(?:System/DriverKit/)?System/Library/(?:dyld|Caches/com\.apple\.dyld)/dyld_shared_cache_[^\s/]+$"
)
DYLD_LISTING_ENTRY_RE = re.compile(
    r"(?:\./)?(?:System/DriverKit/)?System/Library/(?:dyld|Caches/com\.apple\.dyld)/dyld_shared_cache_[^\s/]+"
)
MAX_IPSW_LISTING_PROBE_OUTPUT_CHARS = 1000

TextCommandRunner = Callable[[Sequence[str]], subprocess.CompletedProcess[str]]
OtaPayloadProber = Callable[[Path], None]


def _run_text_command(command: Sequence[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(command, capture_output=True, text=True)


class PayloadListingProbeResult(TypedDict):
    returncode: int
    stdout: str | None
    stderr: str | None
    dsc_entries: list[str]


def probe_payload_dsc_inventory(
    artifact: Path,
    *,
    run_command: TextCommandRunner = _run_text_command,
) -> None:
    """Record DSC inventory after a payload-extract failure without materializing files."""
    with sentry_sdk.start_span(
        attributes={"sentry.op": "ota.extract.payload_probe"}, name="Inspect OTA payload DSC inventory"
    ) as span:
        span.set_attribute("artifact", str(artifact))

        try:
            if not is_zip_archive(artifact):
                span.set_attribute("is_zip_archive", False)
                aea = is_aea_archive(artifact)
                span.set_attribute("is_aea_archive", aea)
                if not aea:
                    span.set_attribute("dsc_referenced", False)
                    return

                payload_listing = _probe_aea_payload_listing_for_dsc(artifact, run_command)
                payload_dsc_entries = payload_listing["dsc_entries"]
                set_diagnostic(
                    span,
                    "aea_payload_listing_probe",
                    {
                        "returncode": payload_listing["returncode"],
                        "stdout": payload_listing["stdout"],
                        "stderr": payload_listing["stderr"],
                        "dsc_entry_count": len(payload_dsc_entries),
                        "dsc_entries_sample": payload_dsc_entries[:10],
                    },
                )
                if payload_listing["returncode"] == 0 and payload_dsc_entries:
                    span.set_attribute("dsc_referenced", True)
                    return

                # `ipsw ota ls --bom` can describe post-state files for partial OTAs, so BOM matches are
                # evidence that the OTA references a DSC, not proof that every DSC byte is present.
                bom_listing = _probe_aea_bom_listing_for_dsc(artifact, run_command)
                bom_dsc_entries = bom_listing["dsc_entries"]
                set_diagnostic(
                    span,
                    "aea_bom_listing_probe",
                    {
                        "returncode": bom_listing["returncode"],
                        "stdout": bom_listing["stdout"],
                        "stderr": bom_listing["stderr"],
                        "dsc_entry_count": len(bom_dsc_entries),
                        "dsc_entries_sample": bom_dsc_entries[:10],
                    },
                )
                dsc_referenced = bom_listing["returncode"] == 0 and bool(bom_dsc_entries)
                span.set_attribute("dsc_referenced", dsc_referenced)
                return

            span.set_attribute("is_zip_archive", True)
            span.set_attribute("is_aea_archive", False)
            bom_matches = _read_post_bom_dsc_matches(artifact, run_command)
            span.set_attribute("post_bom_dsc_match_count", len(bom_matches))
            span.set_attribute("post_bom_dsc_matches", bom_matches[:10])
            if not bom_matches:
                span.set_attribute("dsc_referenced", False)
                return

            payload_names = _payload_entry_names(artifact)
            span.set_attribute("payload_member_count", len(payload_names))
            span.set_attribute("payload_members_sample", payload_names[:10])
            span.set_attribute("dsc_referenced", True)
        except (FileNotFoundError, OSError, ValueError, zipfile.BadZipFile) as exc:
            span.set_attribute("payload_probe_error", str(exc))


def dsc_entries_from_ipsw_listing(output: str) -> list[str]:
    entries: list[str] = []

    for raw_line in strip_ansi(output).splitlines():
        line = normalize_ipsw_output_line(raw_line)
        match = DYLD_LISTING_ENTRY_RE.search(line)
        if match:
            entries.append(match.group(0).removeprefix("./"))

    return entries


def _read_post_bom_dsc_matches(artifact: Path, run_command: TextCommandRunner) -> list[str]:
    with zipfile.ZipFile(artifact) as archive:
        post_bom_name = next((name for name in archive.namelist() if name.endswith("post.bom")), None)
        if post_bom_name is None:
            return []

        with tempfile.TemporaryDirectory(suffix="_ota_post_bom") as post_bom_tmp_dir:
            bom_path = Path(post_bom_tmp_dir) / Path(post_bom_name).name
            bom_path.write_bytes(archive.read(post_bom_name))
            result = run_command(["lsbom", str(bom_path)])

        if result.returncode != 0:
            return []

        matches: list[str] = []
        for line in result.stdout.splitlines():
            entry = line.split("\t", 1)[0].strip()
            if DYLD_BOM_ENTRY_RE.match(entry):
                matches.append(entry.removeprefix("./"))

        return matches


def _probe_aea_bom_listing_for_dsc(artifact: Path, run_command: TextCommandRunner) -> PayloadListingProbeResult:
    result = run_command(["ipsw", "ota", "ls", str(artifact), "--bom"])
    return {
        "returncode": result.returncode,
        "stdout": truncate_text(result.stdout, max_chars=MAX_IPSW_LISTING_PROBE_OUTPUT_CHARS),
        "stderr": truncate_text(result.stderr, max_chars=MAX_IPSW_LISTING_PROBE_OUTPUT_CHARS),
        "dsc_entries": dsc_entries_from_ipsw_listing(result.stdout),
    }


def _probe_aea_payload_listing_for_dsc(artifact: Path, run_command: TextCommandRunner) -> PayloadListingProbeResult:
    result = run_command(["ipsw", "ota", "ls", str(artifact), "--payload", "--pattern", DYLD_SHARED_CACHE])
    return {
        "returncode": result.returncode,
        "stdout": truncate_text(result.stdout, max_chars=MAX_IPSW_LISTING_PROBE_OUTPUT_CHARS),
        "stderr": truncate_text(result.stderr, max_chars=MAX_IPSW_LISTING_PROBE_OUTPUT_CHARS),
        "dsc_entries": dsc_entries_from_ipsw_listing(result.stdout),
    }


def _payload_entry_names(artifact: Path) -> list[str]:
    with zipfile.ZipFile(artifact) as archive:
        return [name for name in archive.namelist() if PAYLOAD_FILE_NAME_RE.search(name)]
