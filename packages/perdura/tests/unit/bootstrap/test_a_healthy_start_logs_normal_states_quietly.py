"""Absent optional capabilities are normal states; a failed requested one is not."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from loguru import logger
from perdura.bootstrap.host_runtime_services import log_browser_module_state
from perdura.bootstrap.http_server import log_bind_selection
from perdura.contracts.dashboard.backend import RemoteLoginPhase
from perdura.infra.setup.playwright_runtime_probe import (
    PlaywrightProbeResult,
    PlaywrightProbeStatus,
)
from perdura.infra.transport.remote_access import access
from perdura.infra.transport.remote_access.access import (
    log_remote_access_prerequisite,
    select_bind_host,
)
from perdura.infra.transport.remote_access.login import RemoteLoginState

_NOISY = {"WARNING", "ERROR", "CRITICAL"}


@pytest.fixture
def levels() -> Iterator[list[str]]:
    seen: list[str] = []
    sink = logger.add(lambda message: seen.append(message.record["level"].name))
    try:
        yield seen
    finally:
        logger.remove(sink)


def _browser(path: str, status: PlaywrightProbeStatus) -> PlaywrightProbeResult:
    return PlaywrightProbeResult(
        status=status, package_version="1", executable_path=path, reason="why"
    )


def test_loopback_only_listener_is_informational(levels: list[str]) -> None:
    log_bind_selection(select_bind_host(port=8123))

    assert levels
    assert not _NOISY & set(levels)


def test_an_absent_remote_access_client_is_one_informational_line(
    levels: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(access, "remote_access_client_installed", lambda: False)

    log_remote_access_prerequisite(RemoteLoginState())

    assert levels == ["INFO"]


def test_an_installed_client_that_is_not_running_is_still_a_warning(
    levels: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(access, "remote_access_client_installed", lambda: True)

    log_remote_access_prerequisite(RemoteLoginState(phase=RemoteLoginPhase.UNAVAILABLE))

    assert levels == ["WARNING"]


def test_a_browser_that_was_never_installed_is_one_informational_line(
    levels: list[str], tmp_path: Path
) -> None:
    absent = _browser(str(tmp_path / "chrome"), PlaywrightProbeStatus.FAILED)

    log_browser_module_state(absent)

    assert levels == ["INFO"]


@pytest.mark.parametrize("path", ["", "present"])
def test_a_browser_that_is_installed_but_unusable_is_a_warning(
    levels: list[str], tmp_path: Path, path: str
) -> None:
    executable = tmp_path / "chrome"
    executable.write_text("", encoding="utf-8")
    broken = _browser(str(executable) if path else "", PlaywrightProbeStatus.FAILED)

    log_browser_module_state(broken)

    assert levels == ["WARNING"]


def test_a_ready_browser_is_one_informational_line(
    levels: list[str], tmp_path: Path
) -> None:
    log_browser_module_state(_browser(str(tmp_path), PlaywrightProbeStatus.OK))

    assert levels == ["INFO"]
