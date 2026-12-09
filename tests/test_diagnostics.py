"""Unit tests for shared ipsw CLI, filesystem tree, and text diagnostic helpers."""

from __future__ import annotations

from pathlib import Path

import pytest

from symx.diagnostics import (
    directory_tree_delta,
    directory_tree_stats,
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


@pytest.mark.parametrize(
    ("stderr", "expected"),
    [
        (
            "• Extracting dyld_shared_cache\nUsage:\n  ipsw extract [flags]\nFlags:\n  -h, --help\n"
            "   ⨯ no dyld_shared_cache files found\ncleanup detail\n",
            "• Extracting dyld_shared_cache\n   ⨯ no dyld_shared_cache files found\ncleanup detail\n",
        ),
        (
            "\x1b[1mUsage:\x1b[0m\n  ipsw extract [flags]\n\x1b[31m  ⨯ failed to mount DMG\x1b[0m\n",
            "\x1b[31m  ⨯ failed to mount DMG\x1b[0m\n",
        ),
        ("Usage:\n  ipsw extract [flags]\nError: failed to mount DMG\n", "Error: failed to mount DMG\n"),
        ("Error: invalid input\nUsage:\n  ipsw extract [flags]\n", "Error: invalid input\n"),
        ("ordinary diagnostic\n", "ordinary diagnostic\n"),
    ],
)
def test_filter_ipsw_usage_preserves_diagnostics(stderr: str, expected: str) -> None:
    assert filter_ipsw_usage(stderr) == expected


def test_filter_ipsw_usage_removes_real_arch_probe_usage_block() -> None:
    stderr = """• Extracting dyld_shared_cache
      • Preparing caches: SystemOS
      • Extracted /tmp/044-44677-110.dmg.aea from UniversalMac_26.0_25A5316i_Restore.ipsw
      • Mounting DMG /tmp/044-44677-110.dmg
      • Unmounting /tmp/044-44677-110.dmg.aea
Usage:
  ipsw extract <IPSW/OTA | URL> [flags]
Aliases:
  extract, e, ex
Examples:
# Extract dyld_shared_cache for specific architecture
$ ipsw extract --dyld --dyld-arch arm64e iPhone.ipsw
Flags:
  -d, --dyld                    Extract dyld_shared_cache
  -a, --dyld-arch stringArray   dyld_shared_cache architecture to extract
  -h, --help                    help for extract
Global Flags:
      --color           colorize output
  -V, --verbose         verbose output
   ⨯ no dyld_shared_cache files found matching the specified archs: [arm64e_x1]
"""

    assert (
        filter_ipsw_usage(stderr)
        == """• Extracting dyld_shared_cache
      • Preparing caches: SystemOS
      • Extracted /tmp/044-44677-110.dmg.aea from UniversalMac_26.0_25A5316i_Restore.ipsw
      • Mounting DMG /tmp/044-44677-110.dmg
      • Unmounting /tmp/044-44677-110.dmg.aea
   ⨯ no dyld_shared_cache files found matching the specified archs: [arm64e_x1]
"""
    )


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


def test_ipsw_command_data_excludes_usage_from_span_diagnostics() -> None:
    data = ipsw_command_data(
        ["ipsw", "extract"],
        None,
        "progress\nUsage:\n  ipsw extract [flags]\n   ⨯ extraction failed\n",
        [],
    )

    assert data["stderr"] == "progress\n   ⨯ extraction failed"
    assert data["stderr_summary"] == "extraction failed"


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


def test_directory_tree_stats_counts_unique_files_without_following_links(tmp_path: Path) -> None:
    file_path = tmp_path / "file"
    file_path.write_bytes(b"abc")

    nested = tmp_path / "nested"
    nested.mkdir()

    (nested / "other").write_bytes(b"data")
    (tmp_path / "hardlink").hardlink_to(file_path)
    (tmp_path / "symlink").symlink_to(file_path)

    stats = directory_tree_stats(tmp_path)

    assert stats.file_count == 2
    assert stats.total_file_size_bytes == 7
    assert stats.directory_count == 1
    assert stats.symlink_count == 1


def test_directory_tree_delta_uses_zero_for_missing_before_counts(tmp_path: Path) -> None:
    before = directory_tree_stats(tmp_path / "missing")
    (tmp_path / "created").write_bytes(b"abc")

    after = directory_tree_stats(tmp_path)
    delta = directory_tree_delta(before, after)

    assert delta.file_count_delta == 1
    assert delta.total_file_size_bytes_delta == 3
