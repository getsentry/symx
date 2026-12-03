import logging
from pathlib import Path
from subprocess import CompletedProcess

import pytest

from symx import tools


@pytest.fixture(autouse=True)
def isolate_host_diagnostics(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tools, "log_extraction_host", lambda: None)


@pytest.mark.parametrize("version", ["3.1.717", "3.1.718", "3.1.719", "3.1.720"])
def test_validate_shell_deps_exits_when_ipsw_is_too_old(
    version: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(tools, "ipsw_version", lambda: version)

    def unexpected_subprocess(*args: object, **kwargs: object) -> CompletedProcess[bytes]:
        raise AssertionError("symsorter should not be checked when ipsw is too old")

    monkeypatch.setattr(tools.subprocess, "run", unexpected_subprocess)

    with caplog.at_level(logging.ERROR), pytest.raises(SystemExit) as error:
        tools.validate_shell_deps()

    assert error.value.code == 1
    assert f"ipsw {version} is too old; version 3.1.721 or newer is required" in caplog.text


def test_validate_shell_deps_exits_when_ipsw_version_is_unparseable(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(tools, "ipsw_version", lambda: "development")

    with caplog.at_level(logging.ERROR), pytest.raises(SystemExit) as error:
        tools.validate_shell_deps()

    assert error.value.code == 1
    assert "Unexpected ipsw version format: 'development'" in caplog.text


@pytest.mark.parametrize("version", ["3.1.721", "3.1.722", "3.2.0", "4.0.0"])
def test_validate_shell_deps_accepts_minimum_or_newer(version: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tools, "ipsw_version", lambda: version)
    monkeypatch.setattr(
        tools.subprocess,
        "run",
        lambda *args, **kwargs: CompletedProcess(
            args=["./symsorter", "--version"], returncode=0, stdout=b"symsorter 1.0\n"
        ),
    )
    sentry_tags: list[tuple[str, str]] = []
    monkeypatch.setattr(tools.sentry_sdk, "set_tag", lambda key, value: sentry_tags.append((key, value)))

    tools.validate_shell_deps()

    assert ("ipsw.version", version) in sentry_tags


def test_validate_shell_deps_records_host_before_tool_versions(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    monkeypatch.setattr(tools, "log_extraction_host", lambda: calls.append("host"))

    def ipsw_version() -> str:
        calls.append("ipsw")
        return "3.1.721"

    def run(*args: object, **kwargs: object) -> CompletedProcess[bytes]:
        calls.append("symsorter")
        return CompletedProcess(["./symsorter", "--version"], 0, stdout=b"symsorter 26.6.0\n")

    monkeypatch.setattr(tools, "ipsw_version", ipsw_version)
    monkeypatch.setattr(tools.subprocess, "run", run)

    tools.validate_shell_deps()

    assert calls == ["host", "ipsw", "symsorter"]


def test_tool_symsort_accepts_multiple_input_directories(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    split_dirs = [tmp_path / "split_arm64e", tmp_path / "split_x86_64"]
    calls: list[list[str | Path]] = []

    def fake_run(args: list[str | Path], capture_output: bool) -> CompletedProcess[bytes]:
        calls.append(args)
        return CompletedProcess(args=args, returncode=0, stdout=b"", stderr=b"")

    monkeypatch.setattr("symx.tools.subprocess.run", fake_run)

    output_dir = tmp_path / "symbols"
    result = tools.symsort(output_dir, "macos", "ota_test", split_dirs)

    assert result.returncode == 0
    assert calls == [
        [
            "./symsorter",
            "-zz",
            "-o",
            output_dir,
            "--prefix",
            "macos",
            "--bundle-id",
            "ota_test",
            *split_dirs,
        ]
    ]
