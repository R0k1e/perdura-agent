from __future__ import annotations

import os
from pathlib import Path

import anyio
import pytest
from perdura.contracts.dashboard.backend import (
    RemoteAccessReasonKind,
    RemoteLoginPhase,
)
from perdura.infra.transport.remote_access.login import (
    TAILSCALE_UP_ARGV,
    LoginProcess,
    RemoteLoginController,
    TailscaleAuthenticationObservation,
    TailscaleAuthenticationState,
    extract_tailscale_authorization_url,
    parse_tailscale_authentication_state,
    parse_tailscale_login_name,
    read_tailscale_authentication_state,
)


class _FakeProcess:
    def __init__(self, lines: list[str], returncode: int) -> None:
        self._lines = list(lines)
        self._returncode = returncode
        self.closed = False

    async def readline(self) -> str | None:
        if self._lines:
            return self._lines.pop(0)
        return None

    async def wait(self) -> int:
        return self._returncode

    async def aclose(self) -> None:
        self.closed = True


def _factory(process: LoginProcess):
    async def _make() -> LoginProcess:
        return process

    return _make


def test_login_argv_has_no_sudo() -> None:
    assert TAILSCALE_UP_ARGV == ("tailscale", "up")


def test_extract_tailscale_authorization_url_accepts_only_tailscale() -> None:
    assert extract_tailscale_authorization_url("https://login.tailscale.com/a/abc") == (
        "https://login.tailscale.com/a/abc"
    )
    assert extract_tailscale_authorization_url("https://example.com/a/abc") is None


# Tailscale cmd/tailscale/cli/diag.go in v1.60.0, v1.80.0 and main.
# The no-process diagnostic is specific to main. The library format is from
# client/tailscale/localclient.go in both releases and client/local/local.go on main.
@pytest.mark.parametrize(
    ("message", "expected"),
    [
        (
            "failed to connect to local Tailscale service; is Tailscale running?",
            TailscaleAuthenticationState.NOT_RUNNING,
        ),
        (
            "failed to connect to local tailscaled; it doesn't appear to be running (sudo systemctl start tailscaled ?)",
            TailscaleAuthenticationState.NOT_RUNNING,
        ),
        (
            "failed to connect to local tailscaled process; it doesn't appear to be running",
            TailscaleAuthenticationState.NOT_RUNNING,
        ),
        (
            "failed to connect to local tailscaled process; is the Tailscale service running?",
            TailscaleAuthenticationState.NOT_RUNNING,
        ),
        (
            "failed to connect to local tailscaled (no tailscaled process found): permission denied",
            TailscaleAuthenticationState.NOT_RUNNING,
        ),
        (
            "failed to connect to local tailscaled (which appears to be running as tailscaled, pid 42). Got error: permission denied",
            TailscaleAuthenticationState.UNAVAILABLE,
        ),
        (
            "Failed to connect to local Tailscale daemon for /localapi/v0/status; not running? Error: dial unix /var/run/tailscale/tailscaled.sock: connect: no such file or directory",
            TailscaleAuthenticationState.NOT_RUNNING,
        ),
        (
            "failed to connect to local Tailscaled process and failed to enumerate processes while looking for it",
            TailscaleAuthenticationState.NOT_RUNNING,
        ),
        (
            "error: failed to connect to local Tailscale service",
            TailscaleAuthenticationState.UNAVAILABLE,
        ),
    ],
)
async def test_daemon_diagnostics(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    message: str,
    expected: TailscaleAuthenticationState,
) -> None:
    cli = tmp_path / "tailscale"
    cli.write_text('#!/bin/sh\nprintf "%s\\n" "$DIAGNOSTIC" >&2\nexit 1\n')
    cli.chmod(0o755)
    monkeypatch.setenv("PATH", os.pathsep.join((str(tmp_path), os.environ["PATH"])))
    monkeypatch.setenv("DIAGNOSTIC", message)
    observed = await read_tailscale_authentication_state()
    assert observed.state is expected
    assert observed.detail == message


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        (
            {"BackendState": "Running", "TailscaleIPs": ["100.64.0.1"]},
            TailscaleAuthenticationState.AUTHENTICATED,
        ),
        (
            {"BackendState": "NeedsLogin", "TailscaleIPs": []},
            TailscaleAuthenticationState.NEEDS_LOGIN,
        ),
        (
            {"BackendState": "Running", "TailscaleIPs": []},
            TailscaleAuthenticationState.NEEDS_LOGIN,
        ),
        (
            {"BackendState": "Stopped"},
            TailscaleAuthenticationState.NOT_RUNNING,
        ),
        ({"BackendState": "NoState"}, TailscaleAuthenticationState.NOT_RUNNING),
        ({"BackendState": "InUseOtherUser"}, TailscaleAuthenticationState.UNAVAILABLE),
        (
            {"BackendState": "NeedsMachineAuth"},
            TailscaleAuthenticationState.NEEDS_LOGIN,
        ),
        (
            {"BackendState": "Starting", "TailscaleIPs": []},
            TailscaleAuthenticationState.AUTHENTICATED,
        ),
        (
            {"BackendState": "unexpected", "TailscaleIPs": []},
            TailscaleAuthenticationState.MALFORMED,
        ),
        (
            {"BackendState": [], "TailscaleIPs": []},
            TailscaleAuthenticationState.MALFORMED,
        ),
        (
            {"BackendState": "Running", "TailscaleIPs": 42},
            TailscaleAuthenticationState.MALFORMED,
        ),
    ],
)
def test_parse_tailscale_authentication_state(
    payload: dict[str, object],
    expected: TailscaleAuthenticationState,
) -> None:
    assert parse_tailscale_authentication_state(payload) is expected


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        (
            {
                "Self": {"UserID": 1001},
                "User": {"1001": {"LoginName": "alice@example.com"}},
            },
            "alice@example.com",
        ),
        ({"User": {"1001": {"LoginName": "alice@example.com"}}}, None),
        ({"Self": "not-a-mapping"}, None),
        ({"Self": {}}, None),
        ({"Self": {"UserID": "1001"}}, None),
        ({"Self": {"UserID": 1001}}, None),
        ({"Self": {"UserID": 1001}, "User": ["not", "a", "mapping"]}, None),
        ({"Self": {"UserID": 1001}, "User": {}}, None),
        ({"Self": {"UserID": 1001}, "User": {"1001": "not-a-mapping"}}, None),
        ({"Self": {"UserID": 1001}, "User": {"1001": {}}}, None),
        (
            {"Self": {"UserID": 1001}, "User": {"1001": {"LoginName": 42}}},
            None,
        ),
        (
            {"Self": {"UserID": 1001}, "User": {"1001": {"LoginName": ""}}},
            None,
        ),
    ],
)
def test_parse_tailscale_login_name(
    payload: dict[str, object],
    expected: str | None,
) -> None:
    assert parse_tailscale_login_name(payload) == expected


async def test_refresh_observes_external_tailscale_authentication() -> None:
    observed = TailscaleAuthenticationObservation(
        state=TailscaleAuthenticationState.NEEDS_LOGIN
    )

    async def read_status() -> TailscaleAuthenticationObservation:
        return observed

    async with anyio.create_task_group() as task_group:
        controller = RemoteLoginController(
            task_group=task_group,
            status_reader=read_status,
        )
        signed_out = await controller.refresh()
        assert signed_out.phase is RemoteLoginPhase.IDLE

        observed = TailscaleAuthenticationObservation(
            state=TailscaleAuthenticationState.AUTHENTICATED,
            login_name="alice@example.com",
        )
        ready = await controller.refresh()
        assert ready.phase is RemoteLoginPhase.READY
        assert ready.login_name == "alice@example.com"
        task_group.cancel_scope.cancel()


async def test_login_waits_for_authorization_without_enabling_a_socket_listener() -> (
    None
):
    process = _FakeProcess(
        ["To authenticate, visit https://login.tailscale.com/a/abc"], 0
    )
    async with anyio.create_task_group() as task_group:
        controller = RemoteLoginController(
            task_group=task_group,
            process_factory=_factory(process),
        )
        state = await controller.start_login()
        assert state.phase is RemoteLoginPhase.WAITING
        assert state.login_url == "https://login.tailscale.com/a/abc"
        task_group.cancel_scope.cancel()


async def test_login_completion_is_event_driven_and_returns_ready_state() -> None:
    process = _FakeProcess(
        ["To authenticate, visit https://login.tailscale.com/a/abc"], 0
    )
    async with anyio.create_task_group() as task_group:
        controller = RemoteLoginController(
            task_group=task_group,
            process_factory=_factory(process),
        )
        waiting = await controller.start_login()
        terminal = await controller.wait_for_completion()

    assert waiting.phase is RemoteLoginPhase.WAITING
    assert terminal.phase is RemoteLoginPhase.READY
    assert process.closed is True


async def test_completed_login_does_not_report_a_private_ip() -> None:
    process = _FakeProcess([], 0)
    async with anyio.create_task_group() as task_group:
        controller = RemoteLoginController(
            task_group=task_group,
            process_factory=_factory(process),
        )
        state = await controller.start_login()
    assert state.phase is RemoteLoginPhase.READY


async def test_failed_login_keeps_process_output_as_verbatim_evidence() -> None:
    process = _FakeProcess(["Access denied: checkprefs access denied"], 1)
    async with anyio.create_task_group() as task_group:
        controller = RemoteLoginController(
            task_group=task_group,
            process_factory=_factory(process),
        )
        state = await controller.start_login()

    assert state.phase is RemoteLoginPhase.FAILED
    assert state.failure is not None
    assert state.failure.kind is RemoteAccessReasonKind.LOGIN_FAILED
    assert state.failure.detail == "Access denied: checkprefs access denied"


async def test_unstartable_login_reports_its_own_kind() -> None:
    async def _refuse() -> LoginProcess:
        raise PermissionError(13, "Permission denied")

    async with anyio.create_task_group() as task_group:
        controller = RemoteLoginController(
            task_group=task_group,
            process_factory=_refuse,
        )
        state = await controller.start_login()
        task_group.cancel_scope.cancel()

    assert state.phase is RemoteLoginPhase.FAILED
    assert state.failure is not None
    assert state.failure.kind is RemoteAccessReasonKind.LOGIN_START_FAILED
    assert state.failure.detail is not None
    assert "Permission denied" in state.failure.detail
