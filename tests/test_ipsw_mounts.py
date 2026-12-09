import io
import plistlib
import shutil
import subprocess
from collections.abc import Sequence
from pathlib import Path

import pytest

from symx.ipsw import mounts
from symx.ipsw.errors import IpswExtractError, IpswMountCleanupError
from symx.ipsw.image_plan import build_extraction_plan
from tests.test_ipsw_systemos_images import FakeProcess, ToolHarness, make_request


def test_cli_retains_processing_directory_on_unresolved_detach(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import symx.ipsw.app as app

    roots: list[Path] = []

    def storage(root: Path, uri: str) -> object:
        roots.append(root)
        (root / "live-volume").mkdir()
        (root / "live-volume" / "do-not-delete").touch()
        return object()

    def fail(*args: object) -> None:
        raise IpswMountCleanupError("still attached")

    monkeypatch.setattr(app, "init_storage", storage)
    monkeypatch.setattr(app, "extract_runner", fail)
    with pytest.raises(IpswMountCleanupError):
        app.extract(storage="unused-local-fake", timeout=1)
    assert (roots[0] / "live-volume" / "do-not-delete").exists()
    # It is only a dummy directory; explicitly release the test's retained tree.
    shutil.rmtree(roots[0])


def test_existing_workspace_is_an_unsafe_ownership_conflict(tmp_path: Path) -> None:
    root = tmp_path / "owned"
    root.mkdir()
    (root / "possibly-live-volume").mkdir()
    with pytest.raises(IpswMountCleanupError, match="existing"):
        with mounts.image_workspace(root):
            pytest.fail("must not reuse a potentially mounted workspace")
    assert (root / "possibly-live-volume").exists()


def test_unknown_mount_inventory_retains_workspace(tmp_path: Path) -> None:
    def unreadable(command: Sequence[str], *, timeout: float | None = None) -> subprocess.CompletedProcess[bytes]:
        return subprocess.CompletedProcess([], 0, b"not a plist", b"")

    root = tmp_path / "owned"
    with pytest.raises(IpswMountCleanupError):
        with mounts.image_workspace(root, run_command=unreadable):
            (root / "backing.dmg").touch()

    assert (root / "backing.dmg").exists()


def test_detach_failure_keeps_original_exception_as_cause(tmp_path: Path) -> None:
    root = tmp_path / "owned"
    info = {"images": [{"image-path": str(root / "backing.dmg"), "system-entities": [{"dev-entry": "/dev/test"}]}]}
    commands: list[list[str]] = []

    def busy(command: Sequence[str], *, timeout: float | None = None) -> subprocess.CompletedProcess[bytes]:
        cmd = list(command)
        commands.append(cmd)
        if cmd[1] == "info":
            return subprocess.CompletedProcess(cmd, 0, plistlib.dumps(info), b"")
        return subprocess.CompletedProcess(cmd, 1, b"", b"busy")

    original = IpswExtractError("split failed first")
    with pytest.raises(IpswMountCleanupError) as caught:
        with mounts.image_workspace(root, run_command=busy):
            (root / "backing.dmg").touch()
            raise original

    assert caught.value.__cause__ is original
    assert (root / "backing.dmg").exists()
    assert ["hdiutil", "detach", "/dev/test"] in commands


def test_file_cleanup_failure_after_detach_is_not_a_live_mount_emergency(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "owned"

    def detached(command: Sequence[str], *, timeout: float | None = None) -> subprocess.CompletedProcess[bytes]:
        return subprocess.CompletedProcess([], 0, plistlib.dumps({"images": []}), b"")

    def cannot_remove(path: Path) -> None:
        raise OSError("backing deletion denied")

    monkeypatch.setattr(mounts.shutil, "rmtree", cannot_remove)
    with pytest.raises(IpswExtractError, match="Failed to remove detached workspace") as caught:
        with mounts.image_workspace(root, run_command=detached):
            (root / "backing.dmg").touch()

    assert not isinstance(caught.value, IpswMountCleanupError)


def test_detach_confirmation_not_process_status_controls_deletion(tmp_path: Path) -> None:
    root = tmp_path / "owned"
    mounted = True
    unrelated = {"image-path": "/elsewhere/not-ours.dmg", "system-entities": [{"dev-entry": "/dev/other"}]}

    def run(command: Sequence[str], *, timeout: float | None = None) -> subprocess.CompletedProcess[bytes]:
        nonlocal mounted
        cmd = list(command)
        if cmd[1] == "detach":
            assert cmd[-1] == "/dev/owned"
            mounted = False
            return subprocess.CompletedProcess(cmd, 0, b"", b"")

        images = [unrelated]
        if mounted:
            images.append({"image-path": str(root / "backing.dmg"), "system-entities": [{"dev-entry": "/dev/owned"}]})

        return subprocess.CompletedProcess(cmd, 0, plistlib.dumps({"images": images}), b"")

    with mounts.image_workspace(root, run_command=run):
        (root / "backing.dmg").touch()

    assert not root.exists()


def test_mount_sys_image_passes_vendored_pem_db_when_available(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    request = make_request(tmp_path)
    tools = ToolHarness(request, monkeypatch)
    image = build_extraction_plan(request).system_images[0]

    with mounts.mount_sys_image(
        request.ipsw_path,
        image,
        request.processing_dir / "mounts" / image.key,
        popen=tools.popen,
        kill_group=tools.kill_group,
        run_command=tools.run,
        is_mount=tools.is_mount,
    ) as mount_point:
        assert mount_point.is_dir()

    command = tools.commands[0]
    assert command[-2:] == ["--pem-db", str(tools.pem_db)]
    assert not tools.live_mounts


def test_mount_sys_image_kills_mount_process_after_cleanup_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    request = make_request(tmp_path)
    tools = ToolHarness(request, monkeypatch)
    tools.stuck_mount = True
    killed: list[mounts.ManagedProcess] = []

    def kill(process: mounts.ManagedProcess) -> None:
        killed.append(process)
        tools.kill_group(process)

    image = build_extraction_plan(request).system_images[0]
    with pytest.raises(IpswMountCleanupError):
        with mounts.mount_sys_image(
            request.ipsw_path,
            image,
            request.processing_dir / "mounts" / image.key,
            popen=tools.popen,
            kill_group=kill,
            run_command=tools.run,
            is_mount=tools.is_mount,
        ):
            pass

    assert killed
    assert tools.live_mounts
    assert tools.mounts[0].backing.exists()  # Killing is NOT evidence of detach.


@pytest.mark.parametrize("failure", [IpswExtractError("boom"), KeyboardInterrupt()])
def test_mount_sys_image_cleans_extracted_aea_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: BaseException
) -> None:
    request = make_request(tmp_path)
    tools = ToolHarness(request, monkeypatch)
    image = build_extraction_plan(request).system_images[0]

    with pytest.raises(type(failure)):
        with mounts.mount_sys_image(
            request.ipsw_path,
            image,
            request.processing_dir / "mounts" / image.key,
            popen=tools.popen,
            kill_group=tools.kill_group,
            run_command=tools.run,
            is_mount=tools.is_mount,
        ):
            raise failure

    assert not tools.live_mounts
    mount = tools.mounts[0]
    assert not mount.point.exists()
    assert not mount.backing.exists()
    assert not mount.backing.with_suffix("").exists()


def test_mount_sys_image_raises_on_mount_failure_and_cleans_mount_artifacts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    request = make_request(tmp_path)
    tools = ToolHarness(request, monkeypatch)
    original = tools.popen

    def fail_readiness(command: list[str], **kwargs: object) -> FakeProcess:
        original(command, **kwargs)  # Materialize/mount, but never report readiness.
        log = kwargs["stdout"]
        assert isinstance(log, io.TextIOBase)
        log.seek(0)
        log.truncate()
        log.write("failed to mount sys DMG: Permission denied\n")
        log.flush()
        return FakeProcess(returncode=1)

    image = build_extraction_plan(request).system_images[0]
    with pytest.raises(IpswExtractError, match="failed to mount sys DMG"):
        with mounts.mount_sys_image(
            request.ipsw_path,
            image,
            request.processing_dir / "mounts" / image.key,
            popen=fail_readiness,
            kill_group=tools.kill_group,
            run_command=tools.run,
            is_mount=tools.is_mount,
        ):
            pass

    assert not tools.live_mounts  # Acquired volume was found by backing-file ownership.
    assert not tools.mounts[0].point.exists()
    assert not tools.mounts[0].backing.exists()
    assert not tools.mounts[0].backing.with_suffix("").exists()
