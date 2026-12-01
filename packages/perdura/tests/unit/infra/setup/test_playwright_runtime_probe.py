"""Probe reuse is observable through subprocess launches and browser identity."""

from __future__ import annotations

import subprocess
import sys
from importlib.metadata import version
from pathlib import Path

import pytest
from perdura.infra.process.launch_backstop import LAUNCH_BACKSTOP_SECONDS
from perdura.infra.setup import playwright_runtime_probe as probes
from perdura.infra.setup.playwright_runtime_probe import (
    PlaywrightProbeResult,
    PlaywrightProbeStatus,
    SubprocessPlaywrightRuntimeProbe,
)


class _PlaywrightContext:
    def __init__(self, executable: Path) -> None:
        self.chromium = type("Chromium", (), {"executable_path": str(executable)})()

    def __enter__(self) -> _PlaywrightContext:
        return self

    def __exit__(self, *args: object) -> None:
        del args


@pytest.fixture
def runtime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    executable = tmp_path / "chromium"
    executable.write_bytes(b"chromium")
    # Each test owns a distinct launch identity; no cache reset is needed.
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", str(tmp_path))
    monkeypatch.setattr(
        probes, "sync_playwright", lambda: _PlaywrightContext(executable)
    )
    result = PlaywrightProbeResult(
        status=PlaywrightProbeStatus.OK,
        package_version=version("playwright"),
        executable_path=str(executable),
        reason=None,
    )
    launches: list[object] = []

    def launch(*args, **kwargs):
        launches.append(args)
        return subprocess.CompletedProcess(args, 0, result.model_dump_json(), "")

    monkeypatch.setattr(probes.subprocess, "run", launch)
    return executable, result, launches


def test_runtime_identity_does_not_read_chromium_or_interpreter_bytes(
    runtime, monkeypatch: pytest.MonkeyPatch
) -> None:
    executable, result, launches = runtime
    original = Path.read_bytes
    forbidden = {executable.resolve(), Path(sys.executable).resolve()}

    def tracked_read(self: Path) -> bytes:
        if self.resolve() in forbidden:
            raise AssertionError(f"content identity read path={self}")
        return original(self)

    monkeypatch.setattr(Path, "read_bytes", tracked_read)
    probe = SubprocessPlaywrightRuntimeProbe(reuse_success=True)
    assert probe.probe() == result
    assert probe.probe() == result
    assert len(launches) == 1


def test_successful_probe_reuse_does_not_launch_again(
    runtime, monkeypatch: pytest.MonkeyPatch
) -> None:
    executable, result, launches = runtime
    probe = SubprocessPlaywrightRuntimeProbe(reuse_success=True)
    assert probe.probe() == result

    def unexpected_driver():
        raise AssertionError("reuse must not start the Playwright driver")

    monkeypatch.setattr(probes, "sync_playwright", unexpected_driver)
    assert probe.probe() == result
    assert len(launches) == 1


def test_a_later_host_with_another_home_reuses_the_launch_until_playwright_changes(
    runtime, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    executable, result, launches = runtime

    def a_host_starts(home: str) -> PlaywrightProbeResult:
        monkeypatch.setenv("HOME", str(tmp_path / home))
        monkeypatch.setenv("TMPDIR", str(tmp_path / home / "tmp"))
        return SubprocessPlaywrightRuntimeProbe(reuse_success=True).probe()

    assert a_host_starts("first") == result
    assert a_host_starts("second") == result
    assert len(launches) == 1
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", str(tmp_path / "browsers"))
    assert a_host_starts("third") == result
    assert len(launches) == 2


# Past the probe's former fixed 60 s wait, within the shared launch backstop.
_LATE_ANSWER_SECONDS = 90.0


def _answers_after(
    seconds: float, answer: subprocess.CompletedProcess[str]
) -> tuple[list[float | None], object]:
    """A probe child that answers `seconds` after launch, judged by the wait it is given."""

    waits: list[float | None] = []

    def run(args, **kwargs):
        timeout = kwargs.get("timeout")
        waits.append(timeout)
        if timeout is not None and timeout < seconds:
            raise subprocess.TimeoutExpired(args, timeout)
        return answer

    return waits, run


def test_a_browser_probe_that_answers_late_still_proves_the_browser(
    runtime, monkeypatch: pytest.MonkeyPatch
) -> None:
    executable, result, _launches = runtime
    del executable
    waits, run = _answers_after(
        _LATE_ANSWER_SECONDS,
        subprocess.CompletedProcess((), 0, result.model_dump_json(), ""),
    )
    monkeypatch.setattr(probes.subprocess, "run", run)

    assert SubprocessPlaywrightRuntimeProbe().probe() == result
    assert waits == [LAUNCH_BACKSTOP_SECONDS]


def test_a_browser_probe_silent_past_the_backstop_fails_the_probe(
    runtime, monkeypatch: pytest.MonkeyPatch
) -> None:
    del runtime
    _waits, run = _answers_after(
        LAUNCH_BACKSTOP_SECONDS * 2,
        subprocess.CompletedProcess((), 0, "", ""),
    )
    monkeypatch.setattr(probes.subprocess, "run", run)

    failed = SubprocessPlaywrightRuntimeProbe().probe()

    assert failed.status is PlaywrightProbeStatus.FAILED
    assert failed.reason
