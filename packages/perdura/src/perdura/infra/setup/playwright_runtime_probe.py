"""Bounded readiness probe for the installed Playwright Chromium runtime."""

from __future__ import annotations

import importlib
import importlib.util
import json
import os
import platform
import subprocess
import sys
import threading
from concurrent.futures import Future
from contextlib import AbstractAsyncContextManager, AbstractContextManager
from enum import StrEnum
from hashlib import sha256
from importlib.metadata import PackageNotFoundError, distribution, version
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING, Protocol

from perdura.infra.plugin.python_dependencies import install_command_for
from perdura.infra.process.launch_backstop import LAUNCH_BACKSTOP_SECONDS
from pydantic import BaseModel, ConfigDict, ValidationError

if TYPE_CHECKING:
    from playwright.async_api import Playwright as AsyncPlaywright
    from playwright.sync_api import Playwright as SyncPlaywright

BROWSER_PLUGIN_NAME = "tool-browser"
CHROMIUM_INSTALL_ACTION = install_command_for(BROWSER_PLUGIN_NAME)


def _playwright_api(name: str) -> ModuleType:
    """One Playwright API module, imported on first use; the package is optional."""

    return importlib.import_module(f"playwright.{name}")


def sync_playwright() -> AbstractContextManager[SyncPlaywright]:
    """Playwright's sync driver, imported on first use."""

    return _playwright_api("sync_api").sync_playwright()


def async_playwright() -> AbstractAsyncContextManager[AsyncPlaywright]:
    """Playwright's async driver, imported on first use."""

    return _playwright_api("async_api").async_playwright()


def playwright_installed() -> bool:
    """Whether the Playwright package is importable; the Plugin installs it on demand."""

    return importlib.util.find_spec("playwright") is not None


def _playwright_errors() -> tuple[type[Exception], ...]:
    error = _playwright_api("sync_api").Error
    return (error,)


def _not_installed_result() -> PlaywrightProbeResult:
    return PlaywrightProbeResult(
        status=PlaywrightProbeStatus.FAILED,
        package_version="not-installed",
        executable_path="",
        reason=(
            "The Python package 'playwright' is not installed. Operator action: "
            f"{CHROMIUM_INSTALL_ACTION}"
        ),
    )


class PlaywrightProbeStatus(StrEnum):
    OK = "ok"
    FAILED = "failed"


class PlaywrightProbeResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    status: PlaywrightProbeStatus
    package_version: str
    executable_path: str
    reason: str | None


class PlaywrightRuntimeProbe(Protocol):
    def probe(self) -> PlaywrightProbeResult: ...


_probe_lock = threading.Lock()
_successful_probes: dict[str, PlaywrightProbeResult] = {}
_inflight_probes: dict[str, Future[PlaywrightProbeResult]] = {}


def _stat_identity(path: Path) -> tuple[object, ...] | None:
    try:
        resolved = path.resolve(strict=True)
        status = resolved.stat()
    except OSError:
        return None
    return (
        str(resolved),
        status.st_dev,
        status.st_ino,
        status.st_mode,
        status.st_size,
        status.st_mtime_ns,
        status.st_ctime_ns,
    )


def _file_identity(path: Path) -> tuple[object, ...]:
    """Stat identity, or a content hash when the file cannot be stated."""

    identity = _stat_identity(path)
    if identity is not None:
        return ("stat", *identity)
    return ("content", str(path), sha256(path.read_bytes()).hexdigest())


# The environment a launch's outcome can depend on: what steers Playwright
# itself, and what steers the dynamic loader that starts Chromium. Other
# variables, such as HOME or TMPDIR, do not decide whether the browser starts.
_LAUNCH_ENVIRONMENT_PREFIXES = ("PLAYWRIGHT_", "LD_", "DYLD_")


def _launch_environment() -> tuple[tuple[str, str], ...]:
    return tuple(
        sorted(
            (name, value)
            for name, value in os.environ.items()
            if name.startswith(_LAUNCH_ENVIRONMENT_PREFIXES)
        )
    )


def _runtime_identity(executable: Path) -> str:
    package = distribution("playwright")
    package_root = Path(str(package.locate_file("playwright")))
    identity = (
        package.version,
        str(package_root.resolve()),
        package.read_text("RECORD"),
        _file_identity(Path(sys.executable)),
        platform.system(),
        platform.machine(),
        platform.release(),
        _file_identity(executable),
        _launch_environment(),
    )
    return sha256(repr(identity).encode()).hexdigest()


class SubprocessPlaywrightRuntimeProbe:
    def __init__(self, *, reuse_success: bool = False) -> None:
        self._reuse_success = reuse_success

    def probe(self) -> PlaywrightProbeResult:
        if not playwright_installed():
            return _not_installed_result()
        if not self._reuse_success:
            return self._launch()
        remembered = _remembered_success()
        if remembered is not None:
            return remembered
        try:
            with sync_playwright() as playwright:
                executable = Path(playwright.chromium.executable_path)
            identity = _runtime_identity(executable)
        except (OSError, ValueError, PackageNotFoundError, *_playwright_errors()):
            return self._launch()
        with _probe_lock:
            remembered = _successful_probes.get(identity)
            if remembered is not None:
                return remembered
            inflight = _inflight_probes.get(identity)
            owns_attempt = inflight is None
            if inflight is None:
                inflight = Future()
                _inflight_probes[identity] = inflight
        if not owns_attempt:
            return inflight.result()
        try:
            result = self._launch()
            if result.status is PlaywrightProbeStatus.OK:
                try:
                    unchanged = identity == _runtime_identity(executable)
                except (
                    OSError,
                    ValueError,
                    PackageNotFoundError,
                    *_playwright_errors(),
                ):
                    unchanged = False
                if (
                    unchanged
                    and Path(result.executable_path) == executable
                    and result.package_version == _installed_package_version()
                ):
                    with _probe_lock:
                        _successful_probes[identity] = result
            inflight.set_result(result)
            return result
        except BaseException as error:
            inflight.set_exception(error)
            raise
        finally:
            with _probe_lock:
                del _inflight_probes[identity]

    def _launch(self) -> PlaywrightProbeResult:
        # The child answers when the machine lets Chromium start; only a child
        # alive and silent past the shared launch backstop fails the probe.
        try:
            completed = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "perdura.infra.setup.playwright_runtime_probe",
                    "--launch",
                ],
                check=False,
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=LAUNCH_BACKSTOP_SECONDS,
            )
        except subprocess.TimeoutExpired:
            return PlaywrightProbeResult(
                status=PlaywrightProbeStatus.FAILED,
                package_version=_installed_package_version(),
                executable_path="",
                reason=(
                    "The Chromium launch probe neither answered nor exited within "
                    f"{LAUNCH_BACKSTOP_SECONDS!r} seconds; awaited='probe result'."
                ),
            )
        if completed.returncode != 0:
            return PlaywrightProbeResult(
                status=PlaywrightProbeStatus.FAILED,
                package_version=_installed_package_version(),
                executable_path="",
                reason=completed.stderr.strip() or "Playwright probe process failed.",
            )
        try:
            return PlaywrightProbeResult.model_validate_json(completed.stdout)
        except ValidationError as error:
            return PlaywrightProbeResult(
                status=PlaywrightProbeStatus.FAILED,
                package_version=_installed_package_version(),
                executable_path="",
                reason=(
                    "SubprocessPlaywrightRuntimeProbe.probe: child returned invalid "
                    f"JSON; stdout={completed.stdout!r} error={error}"
                ),
            )


def _remembered_success() -> PlaywrightProbeResult | None:
    """Reuse a prior success whose executable and package identity still match."""

    with _probe_lock:
        snapshot = tuple(_successful_probes.items())
    for identity, result in snapshot:
        try:
            current = _runtime_identity(Path(result.executable_path))
        except (OSError, ValueError, PackageNotFoundError, *_playwright_errors()):
            continue
        if current == identity:
            return result
    return None


def _installed_package_version() -> str:
    try:
        return version("playwright")
    except PackageNotFoundError:
        return "not-installed"


def chromium_executable_readiness(executable_path: Path) -> PlaywrightProbeResult:
    """Whether the Chromium build the installed Playwright release pins exists.

    `executable_path` is the one the release itself reports, so it already
    encodes the pinned revision; nothing here names a revision. The check does
    not launch the browser.
    """

    if executable_path.exists():
        return PlaywrightProbeResult(
            status=PlaywrightProbeStatus.OK,
            package_version=_installed_package_version(),
            executable_path=str(executable_path),
            reason=None,
        )
    return PlaywrightProbeResult(
        status=PlaywrightProbeStatus.FAILED,
        package_version=_installed_package_version(),
        executable_path=str(executable_path),
        reason=(
            f"Chromium executable is absent at {executable_path}; the installed "
            f"Playwright {_installed_package_version()} needs the Chromium revision "
            f"its release pins. Operator action: {CHROMIUM_INSTALL_ACTION}"
        ),
    )


async def probe_chromium_executable() -> PlaywrightProbeResult:
    """The non-launching readiness check, for a caller inside a running loop."""

    if not playwright_installed():
        return _not_installed_result()
    try:
        async with async_playwright() as playwright:
            executable_path = Path(playwright.chromium.executable_path)
    except Exception as error:
        return PlaywrightProbeResult(
            status=PlaywrightProbeStatus.FAILED,
            package_version=_installed_package_version(),
            executable_path="",
            reason=(
                "Playwright driver did not report a Chromium executable; "
                f"reason={type(error).__name__}: {error}"
            ),
        )
    return chromium_executable_readiness(executable_path)


def _launch_report() -> PlaywrightProbeResult:
    with sync_playwright() as playwright:
        readiness = chromium_executable_readiness(
            Path(playwright.chromium.executable_path)
        )
        if readiness.status is PlaywrightProbeStatus.FAILED:
            return readiness
        # No launch figure of its own (0 lifts Playwright's): the Host bounds
        # this whole probe by the shared launch backstop.
        browser = playwright.chromium.launch(headless=True, timeout=0)
        browser.close()
    return readiness


def main() -> int:
    if sys.argv[1:] != ["--launch"]:
        print(
            "playwright_runtime_probe.main: expected exactly --launch; "
            f"arguments={sys.argv[1:]!r}",
            file=sys.stderr,
        )
        return 2
    try:
        report = _launch_report()
    except Exception as error:
        print(
            "playwright_runtime_probe.main: Chromium launch failed; "
            f"package_version={_installed_package_version()!r} "
            f"reason={type(error).__name__}: {error}",
            file=sys.stderr,
        )
        return 1
    print(json.dumps(report.model_dump(mode="json")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = [
    "BROWSER_PLUGIN_NAME",
    "CHROMIUM_INSTALL_ACTION",
    "PlaywrightProbeResult",
    "PlaywrightProbeStatus",
    "PlaywrightRuntimeProbe",
    "SubprocessPlaywrightRuntimeProbe",
    "chromium_executable_readiness",
    "playwright_installed",
    "probe_chromium_executable",
]
