"""OTA delta and recovery classification policy and metadata evidence collectors."""

from __future__ import annotations

import logging
import plistlib
import re
import stat
import subprocess
import tempfile
import zipfile
from collections.abc import Callable, Sequence
from pathlib import Path

from pydantic import ValidationError

from symx.diagnostics import decode_subprocess_output, truncate_text
from symx.ota.model import (
    OtaClassification,
    OtaClassificationEvidence,
    OtaExtractionRequest,
)
from symx.ota.model.artifact_info import (
    RECOVERY_OTA_BUNDLE_IDENTIFIER,
    RECOVERY_OTA_RELEASE_TYPE,
    OtaArtifactInfo,
)

logger = logging.getLogger(__name__)

MAX_OTA_INFO_PLIST_BYTES = 4 * 1024 * 1024
AEA_MAGIC = b"AEA1"
_PREREQUISITE_BUILD_LINE_RE = re.compile(r"^PrereqBuild\s*=\s*(\S+)\s*$", re.MULTILINE)

BytesCommandRunner = Callable[[Sequence[str]], subprocess.CompletedProcess[bytes]]
OtaClassifier = Callable[[OtaExtractionRequest], OtaClassification]


def _run_bytes_command(command: Sequence[str]) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True)


def is_zip_archive(artifact: Path) -> bool:
    try:
        return zipfile.is_zipfile(artifact)
    except OSError:
        return False


def is_aea_archive(artifact: Path) -> bool:
    try:
        with artifact.open("rb") as f:
            return f.read(len(AEA_MAGIC)) == AEA_MAGIC
    except OSError:
        return False


def classify_ota_evidence(evidence: OtaClassificationEvidence) -> OtaClassification:
    """Apply pure policy to trusted request context and typed artifact metadata."""
    if evidence.platform == "recovery" or (evidence.info_succeeded and evidence.is_recovery):
        return OtaClassification.RECOVERY

    if evidence.info_succeeded and (
        evidence.delivery == "delta" or evidence.prerequisite_build or evidence.prerequisite_version
    ):
        return OtaClassification.DELTA

    return OtaClassification.UNKNOWN


def collect_ota_classification_evidence(
    request: OtaExtractionRequest,
    *,
    run_command: BytesCommandRunner = _run_bytes_command,
) -> OtaClassificationEvidence:
    """Prefer synced classification facts, then inspect the artifact only for historical rows."""
    if (
        request.platform == "recovery"
        or request.asset_type == RECOVERY_OTA_BUNDLE_IDENTIFIER
        or request.release_type == RECOVERY_OTA_RELEASE_TYPE
    ):
        return OtaClassificationEvidence(
            platform=request.platform,
            info_succeeded=True,
            prerequisite_build=request.prerequisite_build,
            is_recovery=True,
            metadata_source="request-metadata",
            delivery=request.delivery,
            prerequisite_version=request.prerequisite_version,
        )

    if (
        request.delivery is not None
        or request.prerequisite_build is not None
        or request.prerequisite_version is not None
    ):
        return OtaClassificationEvidence(
            platform=request.platform,
            info_succeeded=True,
            prerequisite_build=request.prerequisite_build,
            is_recovery=False,
            metadata_source="request-metadata",
            delivery=request.delivery,
            prerequisite_version=request.prerequisite_version,
        )

    if is_zip_archive(request.local_ota):
        return _read_zip_ota_classification_evidence(request)

    if is_aea_archive(request.local_ota):
        return _extract_aea_ota_info(request, run_command) or _read_aea_info_text_fallback(request, run_command)

    return _unavailable_classification_evidence(request.platform)


def classify_ota(
    request: OtaExtractionRequest,
    *,
    run_command: BytesCommandRunner = _run_bytes_command,
) -> OtaClassification:
    return classify_ota_evidence(collect_ota_classification_evidence(request, run_command=run_command))


def _unavailable_classification_evidence(
    platform: str,
    *,
    metadata_source: str = "unavailable",
) -> OtaClassificationEvidence:
    return OtaClassificationEvidence(
        platform=platform,
        info_succeeded=False,
        prerequisite_build=None,
        is_recovery=False,
        metadata_source=metadata_source,
    )


def _parse_ota_info_plist(data: bytes) -> OtaArtifactInfo:
    if len(data) > MAX_OTA_INFO_PLIST_BYTES:
        raise ValueError(f"root Info.plist is too large: {len(data)} bytes")

    return OtaArtifactInfo.model_validate(plistlib.loads(data))


def _read_zip_ota_classification_evidence(request: OtaExtractionRequest) -> OtaClassificationEvidence:
    try:
        with zipfile.ZipFile(request.local_ota) as archive:
            info_entry = archive.getinfo("Info.plist")
            if info_entry.file_size > MAX_OTA_INFO_PLIST_BYTES:
                raise ValueError(f"root Info.plist is too large: {info_entry.file_size} bytes")

            info = _parse_ota_info_plist(archive.read(info_entry))
    except (KeyError, OSError, ValueError, plistlib.InvalidFileException, ValidationError, zipfile.BadZipFile) as error:
        logger.warning("Could not read trusted OTA metadata from %s: %s", request.local_ota, error)
        return _unavailable_classification_evidence(request.platform)

    return OtaClassificationEvidence(
        platform=request.platform,
        info_succeeded=True,
        prerequisite_build=info.prerequisite_build,
        is_recovery=info.is_recovery,
        metadata_source="zip-info-plist",
    )


def _extract_aea_ota_info(
    request: OtaExtractionRequest,
    run_command: BytesCommandRunner,
) -> OtaClassificationEvidence | None:
    """Try to reconstruct a root Info.plist from an AEA without materializing symbols."""
    with tempfile.TemporaryDirectory(suffix="_ota_info") as output_dir:
        command = [
            "ipsw",
            "--no-color",
            "ota",
            "extract",
            str(request.local_ota),
            "--pattern",
            r"^Info\.plist$",
            "--confirm",
            "--output",
            output_dir,
        ]
        try:
            result = run_command(command)
        except OSError as error:
            logger.warning("Could not invoke AEA OTA metadata extractor for %s: %s", request.local_ota, error)
            return None

        parsed: list[OtaArtifactInfo] = []
        output_root = Path(output_dir).resolve()
        for candidate in Path(output_dir).rglob("Info.plist"):
            try:
                resolved = candidate.resolve(strict=True)
                if not resolved.is_relative_to(output_root):
                    continue

                mode = candidate.stat(follow_symlinks=False).st_mode
                if not stat.S_ISREG(mode) or candidate.stat().st_size > MAX_OTA_INFO_PLIST_BYTES:
                    continue

                parsed.append(_parse_ota_info_plist(candidate.read_bytes()))
            except (OSError, ValueError, plistlib.InvalidFileException, ValidationError):
                continue

        classification_facts = {(info.prerequisite_build, info.is_recovery) for info in parsed}
        if len(classification_facts) == 1:
            prerequisite_build, is_recovery = classification_facts.pop()
            logger.info(
                "Read AEA OTA classification metadata from extracted Info.plist for %s (extract exit %d)",
                request.local_ota,
                result.returncode,
            )
            return OtaClassificationEvidence(
                platform=request.platform,
                info_succeeded=True,
                prerequisite_build=prerequisite_build,
                is_recovery=is_recovery,
                metadata_source="aea-extracted-info-plist",
            )

        if parsed:
            logger.warning(
                "AEA OTA metadata extraction returned conflicting Info.plist files for %s", request.local_ota
            )
            return _unavailable_classification_evidence(
                request.platform,
                metadata_source="aea-extracted-info-plist-conflict",
            )

        logger.info(
            "AEA OTA metadata extraction did not return a usable root Info.plist for %s (exit %d): %s",
            request.local_ota,
            result.returncode,
            truncate_text(result.stderr) or "<empty stderr>",
        )
        return None


def _read_aea_info_text_fallback(
    request: OtaExtractionRequest,
    run_command: BytesCommandRunner,
) -> OtaClassificationEvidence:
    """Temporary fallback until structured ipsw AEA metadata includes PrerequisiteBuild."""
    command = ["ipsw", "--no-color", "ota", "info", str(request.local_ota)]
    try:
        result = run_command(command)
    except OSError as error:
        logger.warning("Could not invoke AEA OTA metadata fallback for %s: %s", request.local_ota, error)
        return _unavailable_classification_evidence(request.platform)

    if result.returncode != 0:
        logger.warning(
            "Could not inspect AEA OTA metadata for %s (exit %d): %s",
            request.local_ota,
            result.returncode,
            truncate_text(result.stderr) or "<empty stderr>",
        )
        return _unavailable_classification_evidence(request.platform)

    combined = decode_subprocess_output(result.stdout) + "\n" + decode_subprocess_output(result.stderr)
    prerequisite_builds = set(_PREREQUISITE_BUILD_LINE_RE.findall(combined))
    if len(prerequisite_builds) > 1:
        logger.warning("AEA OTA metadata fallback returned conflicting prerequisite builds for %s", request.local_ota)
        return _unavailable_classification_evidence(request.platform)

    prerequisite_build = next(iter(prerequisite_builds), None)
    logger.info("Read AEA OTA classification metadata from ipsw info text fallback for %s", request.local_ota)
    return OtaClassificationEvidence(
        platform=request.platform,
        info_succeeded=True,
        prerequisite_build=prerequisite_build,
        is_recovery=False,
        metadata_source="ipsw-info-text-fallback",
    )
