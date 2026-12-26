"""Test-only remote-access stub that forbids invoking or looking up real tailscale."""

from __future__ import annotations

import pytest
from anyio.abc import TaskGroup
from perdura.bootstrap import http_server as host_http_server
from perdura.infra.transport.remote_access import access as ra_access
from perdura.infra.transport.remote_access import command as ra_command
from perdura.infra.transport.remote_access.login import (
    LoginProcess,
    RemoteLoginController,
    TailscaleAuthenticationObservation,
    TailscaleAuthenticationState,
)
from perdura.infra.transport.remote_access.tailscale_funnel import (
    TailscaleFunnelController,
    TailscaleFunnelTarget,
)


class FailingLoginProcess:
    """Line-emitting LoginProcess double that exits non-zero."""

    def __init__(self, lines: list[str]) -> None:
        self._lines = list(lines)

    async def readline(self) -> str | None:
        return self._lines.pop(0) if self._lines else None

    async def wait(self) -> int:
        return 1

    async def aclose(self) -> None:
        return None


def block_real_tailscale(monkeypatch: pytest.MonkeyPatch) -> None:
    """Replace Host remote-access hooks with fakes and forbid real tailscale access."""

    def _forbid(*args: object, **kwargs: object) -> object:
        raise AssertionError(f"Real tailscale forbidden: {args!r} {kwargs!r}")

    async def _forbid_async(*args: object, **kwargs: object) -> object:
        raise AssertionError(f"Real tailscale forbidden: {args!r} {kwargs!r}")

    async def _forbid_login() -> LoginProcess:
        raise AssertionError("Real tailscale login process forbidden")

    async def _disabled_funnel(argv: tuple[str, ...]) -> tuple[int, str, str]:
        del argv
        return 0, '{"Web": {}}', ""

    async def _needs_login() -> TailscaleAuthenticationObservation:
        return TailscaleAuthenticationObservation(
            state=TailscaleAuthenticationState.NEEDS_LOGIN
        )

    def _fake_runtime(
        *, task_group: TaskGroup, port: int
    ) -> tuple[TailscaleFunnelController, RemoteLoginController]:
        listener = TailscaleFunnelController(
            target=TailscaleFunnelTarget(port=port), command_runner=_disabled_funnel
        )
        return listener, RemoteLoginController(
            task_group=task_group,
            process_factory=_forbid_login,
            status_reader=_needs_login,
            on_signed_in=listener.enable,
        )

    monkeypatch.setattr(host_http_server, "build_remote_access_runtime", _fake_runtime)
    monkeypatch.setattr(ra_access, "remote_access_client_installed", lambda: False)
    monkeypatch.setattr(ra_access, "command_path", _forbid)
    monkeypatch.setattr(ra_command, "run_tailscale_command", _forbid_async)
    monkeypatch.setattr(ra_command, "run_limited_command", _forbid_async)


__all__ = ["FailingLoginProcess", "block_real_tailscale"]
