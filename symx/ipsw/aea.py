"""IPSW AEA key preflight, vendored PEM DB lookup, and archive member extraction."""

from __future__ import annotations

import json
import logging
import shutil
import subprocess
import tempfile
import time
import zipfile
from collections.abc import Callable, Mapping, Sequence
from functools import lru_cache
from pathlib import Path
from typing import TypeGuard
from urllib.parse import urlparse

import sentry_sdk

from symx.diagnostics import (
    decode_subprocess_output,
    ipsw_command_data,
    strip_ansi,
    summarize_ipsw_stderr,
)
from symx.ipsw.errors import IpswExtractError
from symx.ipsw.image_plan import IpswImageTarget
from symx.telemetry import set_diagnostic

logger = logging.getLogger(__name__)

_FCS_KEY_URL_LABEL = "[com.apple.wkms.fcs-key-url]:"
_VENDORED_PEM_DB = Path(__file__).resolve().parent / "data" / "fcs-keys.json"
_AEA_KEY_MAX_ATTEMPTS = 3
_AEA_KEY_RETRY_DELAY_SECONDS = 2
_TRANSIENT_FCS_KEY_ERROR_MARKERS = (
    "connection reset",
    "connection refused",
    "dial tcp",
    "i/o timeout",
    "network is unreachable",
    "no such host",
    "server misbehaving",
    "temporary failure",
    "tls handshake timeout",
)

BytesCommandRunner = Callable[[Sequence[str]], subprocess.CompletedProcess[bytes]]
IpswAeaPreflight = Callable[[Path, IpswImageTarget], None]

_UNSET_PEM_DB = object()


def _run_bytes_command(command: Sequence[str]) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(command, capture_output=True)


def _is_object_mapping(value: object) -> TypeGuard[Mapping[object, object]]:
    return isinstance(value, dict)


def vendored_ipsw_pem_db_path() -> Path | None:
    """Return the vendored IPSW AEA PEM DB if it is available in the checkout/package."""
    if _VENDORED_PEM_DB.is_file():
        return _VENDORED_PEM_DB

    return None


@lru_cache(maxsize=4)
def _load_pem_db_keys(pem_db_path: Path) -> frozenset[str]:
    with pem_db_path.open() as handle:
        raw_data_obj: object = json.load(handle)

    if not _is_object_mapping(raw_data_obj):
        raise ValueError(f"Vendored IPSW PEM DB must be a JSON object: {pem_db_path}")

    return frozenset(str(key) for key in raw_data_obj)


def extract_ipsw_member(ipsw_path: Path, member_name: str, output_path: Path) -> Path:
    with zipfile.ZipFile(ipsw_path) as archive:
        with archive.open(member_name) as src, output_path.open("wb") as dst:
            shutil.copyfileobj(src, dst)

    return output_path


def _parse_fcs_key_url(output: str | bytes | None) -> str | None:
    text = strip_ansi(decode_subprocess_output(output))
    if not text:
        return None

    lines = [line.strip() for line in text.splitlines() if line.strip()]
    for idx, line in enumerate(lines):
        if line != _FCS_KEY_URL_LABEL:
            continue
        if idx + 1 < len(lines):
            return lines[idx + 1]

    return None


def _fcs_key_id_from_url(url: str | None) -> str | None:
    if not url:
        return None

    parsed = urlparse(url)
    key_id = Path(parsed.path).name
    return key_id or None


def _is_transient_fcs_key_error(stderr: str | bytes | None) -> bool:
    text = decode_subprocess_output(stderr).lower()
    if "failed to connect to fcs-key url" not in text:
        return False

    return any(marker in text for marker in _TRANSIENT_FCS_KEY_ERROR_MARKERS)


def preflight_ipsw_aea(
    ipsw_path: Path,
    image: IpswImageTarget,
    *,
    run_command: BytesCommandRunner = _run_bytes_command,
    pem_db_path: Path | None | object = _UNSET_PEM_DB,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """Verify AEA decryption key availability for an encrypted IPSW image member."""
    selected_dmg = image.member
    if not selected_dmg.endswith(".aea"):
        return

    resolved_pem_db = vendored_ipsw_pem_db_path() if pem_db_path is _UNSET_PEM_DB else pem_db_path
    assert resolved_pem_db is None or isinstance(resolved_pem_db, Path)

    with sentry_sdk.start_span(attributes={"sentry.op": "ipsw.preflight.aea"}, name="IPSW AEA preflight") as span:
        span.set_attribute("ipsw_path", str(ipsw_path))
        probe_data: dict[str, object] = {"selected_dmg": selected_dmg, "image_kind": str(image.kind)}
        if resolved_pem_db is not None:
            probe_data["pem_db_path"] = str(resolved_pem_db)

        with tempfile.TemporaryDirectory(suffix="_ipsw_aea_probe") as tmpdir:
            temp_dir = Path(tmpdir)
            extracted_aea = temp_dir / Path(selected_dmg).name

            extract_ipsw_member(ipsw_path, selected_dmg, extracted_aea)

            info_command = ["ipsw", "--no-color", "fw", "aea", "--info", str(extracted_aea)]
            info_result = run_command(info_command)
            info_command_data = ipsw_command_data(info_command, info_result.stdout, info_result.stderr, [temp_dir])
            info_command_data.update(probe_data)
            set_diagnostic(span, "aea_info", info_command_data)

            if info_result.returncode != 0:
                span.status = "error"
                span.set_attribute("symx.failure_reason", "internal_error")
                summary = summarize_ipsw_stderr(info_result.stderr) or "ipsw fw aea --info failed"
                raise IpswExtractError(f"IPSW AEA preflight failed for {ipsw_path}: {summary}")

            fcs_key_url = _parse_fcs_key_url(info_result.stdout)
            fcs_key_id = _fcs_key_id_from_url(fcs_key_url)
            vendored_db_hit = False
            if fcs_key_id is not None and resolved_pem_db is not None:
                vendored_db_hit = fcs_key_id in _load_pem_db_keys(resolved_pem_db)

            probe_data["fcs_key_url"] = fcs_key_url
            probe_data["fcs_key_id"] = fcs_key_id
            probe_data["vendored_db_hit"] = vendored_db_hit
            set_diagnostic(span, "aea_probe", probe_data)

            key_command = ["ipsw", "--no-color", "fw", "aea", "--key"]
            if resolved_pem_db is not None:
                key_command.extend(["--pem-db", str(resolved_pem_db)])
            key_command.append(str(extracted_aea))

            key_result: subprocess.CompletedProcess[bytes] | None = None
            key_attempt_data: list[dict[str, object]] = []
            for attempt in range(1, _AEA_KEY_MAX_ATTEMPTS + 1):
                key_result = run_command(key_command)
                # Omit stdout so raw derived AEA key material is never attached to span diagnostics.
                key_command_data = ipsw_command_data(key_command, None, key_result.stderr, [temp_dir])
                key_command_data.update(probe_data)
                key_command_data["attempt"] = attempt
                key_attempt_data.append(key_command_data)

                if key_result.returncode == 0:
                    break
                if attempt == _AEA_KEY_MAX_ATTEMPTS or not _is_transient_fcs_key_error(key_result.stderr):
                    break

                logger.warning(
                    "Transient IPSW AEA FCS-key lookup failed for %s (attempt %d/%d), retrying",
                    ipsw_path.name,
                    attempt,
                    _AEA_KEY_MAX_ATTEMPTS,
                )
                sleep(_AEA_KEY_RETRY_DELAY_SECONDS * attempt)

            set_diagnostic(
                span, "aea_key_probe", key_attempt_data[0] if len(key_attempt_data) == 1 else key_attempt_data
            )
            if key_result is None or key_result.returncode != 0:
                span.status = "error"
                span.set_attribute("symx.failure_reason", "internal_error")
                summary = (
                    summarize_ipsw_stderr(key_result.stderr) if key_result is not None else None
                ) or "ipsw fw aea --key failed"
                raise IpswExtractError(
                    f"IPSW AEA preflight failed for {ipsw_path}: "
                    f"selected_dmg={selected_dmg}; fcs_key={fcs_key_id or '<unknown>'}; "
                    f"vendored_db_hit={vendored_db_hit}; {summary}"
                )
