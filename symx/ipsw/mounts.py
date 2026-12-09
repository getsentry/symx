"""Fail-closed process and mount lifecycle for isolated IPSW workspaces."""

from __future__ import annotations

import logging
import os
import plistlib
import re
import shutil
import signal
import subprocess
import tempfile
import time
from collections import deque
from collections.abc import Callable, Generator, Sequence
from contextlib import AbstractContextManager, contextmanager
from pathlib import Path
from typing import IO, Protocol

import sentry_sdk
from pydantic import BaseModel, ConfigDict, Field

from symx.diagnostics import strip_ansi, summarize_ipsw_stderr
from symx.ipsw.aea import extract_ipsw_member, vendored_ipsw_pem_db_path
from symx.ipsw.errors import IpswExtractError, IpswExtractTimeoutError, IpswMountCleanupError
from symx.ipsw.image_plan import IpswImageTarget
from symx.telemetry import set_diagnostic

logger = logging.getLogger(__name__)
_DETACH_TIMEOUT = 60
_MOUNT_READINESS_TIMEOUT_SECONDS = 20 * 60
_ROSETTA_ATTACH_TIMEOUT_SECONDS = 20 * 60
_MOUNT_POINT_RE = re.compile(r".*Press Ctrl\+C to unmount '(.*)'")


class ManagedProcess(Protocol):
    """Minimal process handle needed for fail-closed session cleanup."""

    @property
    def pid(self) -> int: ...

    @property
    def returncode(self) -> int | None: ...

    def poll(self) -> int | None: ...

    def send_signal(self, sig: int, /) -> None: ...

    def communicate(self, *, timeout: float | None = None) -> tuple[bytes, bytes]: ...


class PopenFactory(Protocol):
    def __call__(
        self,
        command: list[str],
        *,
        start_new_session: bool,
        stdout: int | IO[str],
        stderr: int,
        cwd: Path,
        env: dict[str, str],
    ) -> ManagedProcess: ...


class TimedBytesCommandRunner(Protocol):
    def __call__(
        self, command: Sequence[str], *, timeout: float | None = None
    ) -> subprocess.CompletedProcess[bytes]: ...


ProcessGroupKiller = Callable[[ManagedProcess], None]
MountCheck = Callable[[Path], bool]
IpswSysMounter = Callable[[Path, IpswImageTarget, Path], AbstractContextManager[Path]]
IpswRosettaMounter = Callable[[Path, IpswImageTarget, Path], AbstractContextManager[Path]]

_UNSET_PEM_DB = object()


def _run_bytes_command(command: Sequence[str], *, timeout: float | None = None) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(command, capture_output=True, timeout=timeout)


def _default_popen(
    command: list[str],
    *,
    start_new_session: bool,
    stdout: int | IO[str],
    stderr: int,
    cwd: Path,
    env: dict[str, str],
) -> subprocess.Popen[bytes]:
    return subprocess.Popen(
        command,
        start_new_session=start_new_session,
        stdout=stdout,
        stderr=stderr,
        cwd=cwd,
        env=env,
    )


def _default_is_mount(path: Path) -> bool:
    return path.is_mount()


def kill_process_group(process: ManagedProcess) -> None:
    # All callers start a private session. Reap children too, including an
    # hdiutil process interrupted before ipsw installed its SIGINT handler.
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


@contextmanager
def managed_process(
    command: list[str],
    *,
    stdout: int | IO[str],
    stderr: int,
    cwd: Path,
    env: dict[str, str],
    popen: PopenFactory = _default_popen,
    kill_group: ProcessGroupKiller = kill_process_group,
) -> Generator[ManagedProcess, None, None]:
    process = popen(command, start_new_session=True, stdout=stdout, stderr=stderr, cwd=cwd, env=env)
    primary: BaseException | None = None

    try:
        yield process
    except BaseException as error:
        primary = error
        raise
    finally:
        try:
            if process.poll() is None:
                process.send_signal(signal.SIGINT)

                try:
                    process.communicate(timeout=_DETACH_TIMEOUT)
                except subprocess.TimeoutExpired:
                    logger.warning("IPSW process did not stop after SIGINT; killing its process group")

            kill_group(process)
            process.communicate(timeout=_DETACH_TIMEOUT)
        except BaseException as cleanup_error:
            error = IpswMountCleanupError(f"Cannot stop IPSW process; retaining its workspace: {cleanup_error}")

            if primary is not None:
                error.add_note(f"Process cleanup error: {cleanup_error}")
                raise error from primary

            raise error from cleanup_error


class _MountModel(BaseModel):
    model_config = ConfigDict(extra="ignore")


class MountEntity(_MountModel):
    mount_point: str | None = Field(None, alias="mount-point")
    device: str | None = Field(None, alias="dev-entry")


class MountedImage(_MountModel):
    image_path: str = Field(alias="image-path")
    entities: tuple[MountEntity, ...] = Field(alias="system-entities")


class MountInventory(_MountModel):
    images: tuple[MountedImage, ...]


def _inventory(run_command: TimedBytesCommandRunner) -> MountInventory:
    result = run_command(["hdiutil", "info", "-plist"], timeout=_DETACH_TIMEOUT)
    if result.returncode != 0:
        raise IpswMountCleanupError("Cannot inspect disk images to confirm detach")

    return MountInventory.model_validate(plistlib.loads(result.stdout))


def _inside(path: str, root: Path) -> bool:
    return Path(path).resolve().is_relative_to(root.resolve())


def _workspace_images(inventory: MountInventory, root: Path) -> tuple[MountedImage, ...]:
    return tuple(
        image
        for image in inventory.images
        if _inside(image.image_path, root)
        or any(entity.mount_point and _inside(entity.mount_point, root) for entity in image.entities)
    )


def ensure_detached(
    root: Path,
    *,
    run_command: TimedBytesCommandRunner = _run_bytes_command,
    is_mount: MountCheck = _default_is_mount,
) -> None:
    """Inspect by backing-file path too: acquisition may never report readiness.

    A killed ipsw process is not evidence of detach. Do not traverse root until
    all its disk images are absent from a fresh hdiutil inventory. Detach only
    images attached under this workspace, never global/stale images by basename.
    """
    try:
        images = _workspace_images(_inventory(run_command), root)
        for image in images:
            target = next((e.device for e in image.entities if e.device), None)
            if target is None:
                target = next((e.mount_point for e in image.entities if e.mount_point), None)
            if target is None:
                raise IpswMountCleanupError(f"Cannot identify attached device for {image.image_path}")

            result = run_command(["hdiutil", "detach", target], timeout=_DETACH_TIMEOUT)
            logger.info("IPSW detach target=%s returncode=%s", target, result.returncode)

        if _workspace_images(_inventory(run_command), root):
            raise IpswMountCleanupError(f"IPSW image still attached; retaining workspace {root}")

        # Do not walk the tree to find mount points; that could enter a live
        # volume. Our explicit mount location is an extra fail-closed check.
        if is_mount(root / "mount") or is_mount(root):
            raise IpswMountCleanupError(f"IPSW mount still active; retaining workspace {root}")
    except IpswMountCleanupError:
        raise
    except BaseException as error:
        # Cancellation during confirmation is not evidence of detach either.
        raise IpswMountCleanupError(f"Cannot confirm IPSW detach; retaining workspace {root}: {error}") from error

    logger.info("IPSW detach confirmed for %s", root)


@contextmanager
def image_workspace(
    root: Path,
    *,
    run_command: TimedBytesCommandRunner = _run_bytes_command,
    is_mount: MountCheck = _default_is_mount,
) -> Generator[Path, None, None]:
    """A fresh directory with no implicit/finalizer deletion of mounted inputs."""
    try:
        root.mkdir(parents=True)
    except FileExistsError as error:
        # We do not own an earlier run's resources. A normal source failure
        # would allow the runner to recursively delete a possibly live mount.
        raise IpswMountCleanupError(f"Refusing to reuse existing IPSW image workspace: {root}") from error

    primary: BaseException | None = None
    try:
        yield root
    except BaseException as error:
        primary = error
        raise
    finally:
        if not isinstance(primary, IpswMountCleanupError):
            try:
                ensure_detached(root, run_command=run_command, is_mount=is_mount)
            except IpswMountCleanupError as cleanup_error:
                if primary is not None:
                    cleanup_error.add_note(f"Original extraction failure: {primary}")
                    raise cleanup_error from primary

                raise

            try:
                shutil.rmtree(root)
            except OSError as error:
                # Detach succeeded: this is a source failure, not a live mount
                # emergency. Keep a preceding extraction exception primary.
                if primary is not None:
                    primary.add_note(f"Detached workspace cleanup also failed: {error}")
                else:
                    raise IpswExtractError(f"Failed to remove detached workspace {root}: {error}") from error


def _wait_for_sys_mount(
    process: ManagedProcess,
    log_path: Path,
    mount_point: Path,
    image: IpswImageTarget,
    *,
    monotonic: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> list[str]:
    """Wait for the expected mount point and return a bounded output preview.

    The caller owns the process and workspace, including cleanup on failure.
    Reading a regular file does not wait for ipsw to emit more output.
    """
    deadline = monotonic() + _MOUNT_READINESS_TIMEOUT_SECONDS
    recent: deque[str] = deque(maxlen=20)
    with log_path.open() as log_input:
        while True:
            if monotonic() >= deadline:
                raise IpswExtractTimeoutError(f"ipsw mount sys timed out for {image.member}")

            line = log_input.readline()
            if not line:
                if process.poll() is not None:
                    detail = summarize_ipsw_stderr("\n".join(recent)) or "no mount readiness reported"
                    raise IpswExtractError(f"ipsw mount sys failed for {image.member}: {detail}")

                sleep(0.05)
                continue

            recent.append(line.rstrip())
            match = _MOUNT_POINT_RE.match(strip_ansi(line))
            if not match:
                continue

            active = Path(match[1])
            if active.resolve() != mount_point.resolve():
                raise IpswExtractError(f"ipsw reported an unexpected mount point outside workspace: {active}")

            return list(recent)


@contextmanager
def mount_sys_image(
    ipsw_path: Path,
    image: IpswImageTarget,
    workspace_root: Path,
    *,
    pem_db_path: Path | None | object = _UNSET_PEM_DB,
    popen: PopenFactory = _default_popen,
    kill_group: ProcessGroupKiller = kill_process_group,
    run_command: TimedBytesCommandRunner = _run_bytes_command,
    is_mount: MountCheck = _default_is_mount,
    monotonic: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> Generator[Path, None, None]:
    """Mount one SystemOS/OS image inside a fail-closed private workspace."""
    resolved_pem_db = vendored_ipsw_pem_db_path() if pem_db_path is _UNSET_PEM_DB else pem_db_path
    assert resolved_pem_db is None or isinstance(resolved_pem_db, Path)

    with image_workspace(workspace_root, run_command=run_command, is_mount=is_mount):
        mount_point = workspace_root / "mount"
        temp_dir = workspace_root / "tmp"
        temp_dir.mkdir()
        command = [
            "ipsw",
            "mount",
            "sys",
            str(ipsw_path),
            "-V",
            "--mount-point",
            str(mount_point),
            *image.selector_args,
        ]

        if resolved_pem_db is not None:
            command.extend(["--pem-db", str(resolved_pem_db)])

        with sentry_sdk.start_span(
            attributes={"sentry.op": "subprocess.ipsw_mount"}, name=f"Mount {image.member}"
        ) as span:
            span.set_attribute("image", image.member)
            set_diagnostic(span, "selector", image.selector)
            # A regular file avoids both pipe backpressure and unbounded
            # readline during acquisition. Polling has a readiness deadline.
            log_path = workspace_root / "mount.log"
            with (
                log_path.open("w") as log_output,
                managed_process(
                    command,
                    stdout=log_output,
                    stderr=subprocess.STDOUT,
                    cwd=workspace_root,
                    env={**os.environ, "TMPDIR": str(temp_dir)},
                    popen=popen,
                    kill_group=kill_group,
                ) as process,
            ):
                preview = _wait_for_sys_mount(
                    process,
                    log_path,
                    mount_point,
                    image,
                    monotonic=monotonic,
                    sleep=sleep,
                )
                span.set_attribute("mount_output_preview", preview)
                logger.info("IPSW mounted image=%s selector=%s mount=%s", image.member, image.selector, mount_point)
                yield mount_point


@contextmanager
def mount_rosetta_image(
    ipsw_path: Path,
    image: IpswImageTarget,
    workspace_root: Path,
    *,
    run_command: TimedBytesCommandRunner = _run_bytes_command,
    is_mount: MountCheck = _default_is_mount,
) -> Generator[Path, None, None]:
    """Extract and attach an unencrypted RosettaOS DMG inside an isolated workspace."""
    with image_workspace(workspace_root, run_command=run_command, is_mount=is_mount) as root:
        dmg = root / Path(image.member).name
        extract_ipsw_member(ipsw_path, image.member, dmg)
        mount_point = root / "mount"
        mount_point.mkdir()

        command = ["hdiutil", "attach", "-readonly", "-nobrowse", "-mountpoint", str(mount_point), str(dmg)]
        result = run_command(command, timeout=_ROSETTA_ATTACH_TIMEOUT_SECONDS)
        if result.returncode != 0:
            raise IpswExtractError(f"hdiutil attach failed for {image.member}")

        yield mount_point


@contextmanager
def extraction_directory() -> Generator[Path, None, None]:
    """CLI owner: unlike TemporaryDirectory, retain the tree on unsafe detach."""
    root = Path(tempfile.mkdtemp(prefix="symx_ipsw_"))
    retain = False
    try:
        yield root
    except IpswMountCleanupError:
        retain = True
        logger.critical("Unsafe IPSW cleanup: worker stopped; workspace retained at %s", root)
        raise
    finally:
        if not retain:
            shutil.rmtree(root)
