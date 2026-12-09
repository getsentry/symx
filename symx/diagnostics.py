"""Shared helpers for formatting subprocess, ipsw CLI, and filesystem diagnostics."""

import re
import shlex
import stat
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import cast

MAX_SUBPROCESS_OUTPUT_CHARS = 4_000
DEFAULT_DIRECTORY_SAMPLE_ENTRIES = 20

_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*m")
_LEADING_IPSW_GLYPH_RE = re.compile(r"^\s*[•⨯]\s*")
_IPSW_USAGE_RE = re.compile(r"^\s*Usage:")
_IPSW_TERMINAL_DIAGNOSTIC_RE = re.compile(r"^\s*(?:⨯\s*|Error:\s*)")
_ERROR_SUMMARY_MARKERS = (
    "error",
    "failed",
    "invalid",
    "not found",
    "unable",
    "unknown flag",
    "must specify",
)
_IGNORED_IPSW_HELP_PREFIXES = ("Usage:", "Aliases:", "Examples:", "Flags:", "Global Flags:")


def decode_subprocess_output(output: str | bytes | None) -> str:
    if output is None:
        return ""
    if isinstance(output, bytes):
        return output.decode("utf-8", errors="replace")
    return output


def strip_ansi(text: str) -> str:
    return _ANSI_ESCAPE_RE.sub("", text)


def normalize_ipsw_output_line(line: str) -> str:
    return _LEADING_IPSW_GLYPH_RE.sub("", line).strip()


def filter_ipsw_usage(stderr: str | bytes | None) -> str:
    """Remove Cobra usage blocks from ``ipsw`` stderr while retaining diagnostics."""
    text = decode_subprocess_output(stderr)
    if not text:
        return ""

    filtered: list[str] = []
    suppressing_usage = False

    for line in text.splitlines(keepends=True):
        plain_line = strip_ansi(line)

        if not suppressing_usage and _IPSW_USAGE_RE.match(plain_line):
            suppressing_usage = True
            continue

        if suppressing_usage:
            if not _IPSW_TERMINAL_DIAGNOSTIC_RE.match(plain_line):
                continue

            suppressing_usage = False

        filtered.append(line)

    return "".join(filtered)


def summarize_ipsw_stderr(stderr: str | bytes | None) -> str | None:
    """Extract the most relevant diagnostic line from ``ipsw`` stderr."""
    text = filter_ipsw_usage(stderr)
    if not text:
        return None

    stripped = strip_ansi(text)
    lines = [normalize_ipsw_output_line(line) for line in stripped.splitlines() if line.strip()]
    if not lines:
        return None

    for line in reversed(lines):
        if line.startswith(_IGNORED_IPSW_HELP_PREFIXES):
            continue

        lowered = line.lower()
        if any(marker in lowered for marker in _ERROR_SUMMARY_MARKERS):
            return line

    return None


def ipsw_command_data(
    command: Sequence[str],
    stdout: str | bytes | None,
    stderr: str | bytes | None,
    directories: Sequence[Path],
) -> dict[str, object]:
    """Build bounded structured span diagnostics for an ``ipsw`` invocation."""
    filtered_stderr = filter_ipsw_usage(stderr)
    return {
        "command": format_command(command),
        "stdout": truncate_text(stdout),
        "stderr": truncate_text(filtered_stderr),
        "stderr_summary": summarize_ipsw_stderr(filtered_stderr),
        "directories": [directory_data(directory) for directory in directories],
    }


def truncate_text(output: str | bytes | None, max_chars: int = MAX_SUBPROCESS_OUTPUT_CHARS) -> str | None:
    text = decode_subprocess_output(output).strip()
    if not text:
        return None

    if len(text) > max_chars:
        omitted = len(text) - max_chars
        text = f"{text[:max_chars]}\n... [truncated {omitted} chars]"
    return text


def format_subprocess_output(
    label: str,
    output: str | bytes | None,
    max_chars: int = MAX_SUBPROCESS_OUTPUT_CHARS,
    indent: str = "    ",
) -> str:
    text = truncate_text(output, max_chars=max_chars)
    if text is None:
        return f"  {label}: <empty>"

    indented = "\n".join(f"{indent}{line}" for line in text.splitlines())
    return f"  {label}:\n{indented}"


def subprocess_result_data(
    result: subprocess.CompletedProcess[bytes] | subprocess.CompletedProcess[str] | None,
) -> dict[str, object]:
    if result is None:
        return {"attempted": False}

    return {
        "attempted": True,
        "returncode": result.returncode,
        "stdout": truncate_text(result.stdout),
        "stderr": truncate_text(result.stderr),
    }


def format_subprocess_result(
    label: str,
    result: subprocess.CompletedProcess[bytes] | subprocess.CompletedProcess[str] | None,
) -> str:
    if result is None:
        return f"{label}: not attempted"

    return "\n".join(
        [
            f"{label}: exit={result.returncode}",
            format_subprocess_output("stdout", result.stdout),
            format_subprocess_output("stderr", result.stderr),
        ]
    )


def format_command(command: Sequence[str]) -> str:
    return " ".join(shlex.quote(part) for part in command)


def directory_data(directory: Path, max_entries: int = DEFAULT_DIRECTORY_SAMPLE_ENTRIES) -> dict[str, object]:
    data: dict[str, object] = {
        "path": str(directory),
        "exists": directory.exists(),
        "is_dir": directory.is_dir(),
    }
    if not directory.exists() or not directory.is_dir():
        return data

    sample_entries: list[str] = []
    truncated = False
    for path in directory.rglob("*"):
        suffix = "/" if path.is_dir() else ""
        sample_entries.append(f"{path.relative_to(directory)}{suffix}")
        if len(sample_entries) >= max_entries:
            truncated = True
            break

    data["sample_entries"] = sample_entries
    data["sample_truncated"] = truncated
    return data


def describe_directory(directory: Path, max_entries: int = DEFAULT_DIRECTORY_SAMPLE_ENTRIES, indent: str = "  ") -> str:
    data = directory_data(directory, max_entries=max_entries)
    if not data["exists"]:
        return f"directory {directory}: <missing>"
    if not data["is_dir"]:
        return f"directory {directory}: <not a directory>"

    sample_entries_obj = data.get("sample_entries")
    if not isinstance(sample_entries_obj, list) or not sample_entries_obj:
        return f"directory {directory}: (empty)"

    sample_entries_raw = cast(list[object], sample_entries_obj)
    sample_entries = [str(entry) for entry in sample_entries_raw]
    lines = [f"directory {directory} sample entries:"]
    lines.extend(f"{indent}{entry}" for entry in sample_entries)
    if data.get("sample_truncated"):
        lines.append(f"{indent}... showing first {max_entries} entries")
    return "\n".join(lines)


@dataclass(frozen=True)
class DirectoryTreeStats:
    path: str
    exists: bool
    is_dir: bool
    file_count: int = 0
    total_file_size_bytes: int = 0
    directory_count: int = 0
    symlink_count: int = 0
    other_entry_count: int = 0
    error_count: int = 0

    def to_span_data(self) -> dict[str, object]:
        data: dict[str, object] = {
            "path": self.path,
            "exists": self.exists,
            "is_dir": self.is_dir,
        }
        if not self.is_dir:
            return data

        data.update(
            {
                "file_count": self.file_count,
                "total_file_size_bytes": self.total_file_size_bytes,
                "directory_count": self.directory_count,
                "symlink_count": self.symlink_count,
                "other_entry_count": self.other_entry_count,
            }
        )
        if self.error_count:
            data["error_count"] = self.error_count
        return data


@dataclass(frozen=True)
class DirectoryTreeStatsDelta:
    file_count_delta: int
    total_file_size_bytes_delta: int
    directory_count_delta: int
    symlink_count_delta: int
    other_entry_count_delta: int

    def to_span_data(self) -> dict[str, int]:
        return {
            "file_count_delta": self.file_count_delta,
            "total_file_size_bytes_delta": self.total_file_size_bytes_delta,
            "directory_count_delta": self.directory_count_delta,
            "symlink_count_delta": self.symlink_count_delta,
            "other_entry_count_delta": self.other_entry_count_delta,
        }


def directory_tree_stats(directory: Path) -> DirectoryTreeStats:
    exists = directory.exists()
    is_dir = directory.is_dir()
    if not is_dir:
        return DirectoryTreeStats(path=str(directory), exists=exists, is_dir=is_dir)

    file_count = 0
    total_file_size_bytes = 0
    directory_count = 0
    symlink_count = 0
    other_entry_count = 0
    error_count = 0
    seen_files: set[tuple[int, int]] = set()
    stack = [directory]

    while stack:
        current = stack.pop()
        try:
            entries = list(current.iterdir())
        except OSError:
            error_count += 1
            continue

        for entry in entries:
            try:
                entry_stat = entry.lstat()
            except OSError:
                error_count += 1
                continue

            mode = entry_stat.st_mode
            if stat.S_ISDIR(mode):
                directory_count += 1
                stack.append(entry)
            elif stat.S_ISREG(mode):
                file_key = (entry_stat.st_dev, entry_stat.st_ino)
                if file_key in seen_files:
                    continue

                seen_files.add(file_key)
                file_count += 1
                total_file_size_bytes += entry_stat.st_size
            elif stat.S_ISLNK(mode):
                symlink_count += 1
            else:
                other_entry_count += 1

    return DirectoryTreeStats(
        path=str(directory),
        exists=exists,
        is_dir=is_dir,
        file_count=file_count,
        total_file_size_bytes=total_file_size_bytes,
        directory_count=directory_count,
        symlink_count=symlink_count,
        other_entry_count=other_entry_count,
        error_count=error_count,
    )


def directory_tree_delta(before: DirectoryTreeStats, after: DirectoryTreeStats) -> DirectoryTreeStatsDelta:
    return DirectoryTreeStatsDelta(
        file_count_delta=after.file_count - before.file_count,
        total_file_size_bytes_delta=after.total_file_size_bytes - before.total_file_size_bytes,
        directory_count_delta=after.directory_count - before.directory_count,
        symlink_count_delta=after.symlink_count - before.symlink_count,
        other_entry_count_delta=after.other_entry_count - before.other_entry_count,
    )
