"""Unit tests for shared ipsw CLI and text diagnostic helpers."""

from __future__ import annotations

from pathlib import Path

import pytest

from symx.diagnostics import (
    filter_ipsw_usage,
    ipsw_command_data,
    normalize_ipsw_output_line,
    strip_ansi,
    summarize_ipsw_stderr,
)


def test_strip_ansi_removes_sgr_escape_sequences() -> None:
    assert strip_ansi("\x1b[31m\x1b[1merror\x1b[0m plain") == "error plain"


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("   • System/Library/dyld/dyld_shared_cache_arm64e  ", "System/Library/dyld/dyld_shared_cache_arm64e"),
        ("  ⨯ failed to extract  ", "failed to extract"),
        ("plain line", "plain line"),
    ],
)
def test_normalize_ipsw_output_line_strips_glyphs_and_whitespace(line: str, expected: str) -> None:
    assert normalize_ipsw_output_line(line) == expected


def test_summarize_ipsw_stderr_prefers_last_non_help_error_line() -> None:
    stderr = (
        "• Preparing caches\n"
        "Usage:\n"
        "  ipsw extract [flags]\n"
        "Flags:\n"
        "  -h, --help  help for extract\n"
        "\x1b[31m  ⨯ failed to mount DMG: invalid key\x1b[0m\n"
    )
    assert summarize_ipsw_stderr(stderr) == "failed to mount DMG: invalid key"


def test_summarize_ipsw_stderr_returns_none_without_error_markers() -> None:
    assert summarize_ipsw_stderr("• Extracting cache\n• Done\n") is None
    assert summarize_ipsw_stderr(None) is None


def test_filter_ipsw_usage_accepts_bytes_and_preserves_trailing_error() -> None:
    raw = b"progress\nUsage:\n  ipsw foo\nError: unable to open archive\n"
    assert filter_ipsw_usage(raw) == "progress\nError: unable to open archive\n"


def test_ipsw_command_data_records_filtered_stderr_and_directory_samples(tmp_path: Path) -> None:
    (tmp_path / "sample.bin").write_bytes(b"data")
    data = ipsw_command_data(
        ["ipsw", "extract", str(tmp_path)],
        b"stdout line",
        b"Usage:\n  ipsw extract\nError: file not found\n",
        [tmp_path],
    )

    assert data["stdout"] == "stdout line"
    assert data["stderr"] == "Error: file not found"
    assert data["stderr_summary"] == "Error: file not found"
    assert isinstance(data["directories"], list) and len(data["directories"]) == 1
