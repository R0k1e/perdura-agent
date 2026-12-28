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
        ({"BackendState": "Stopped"}, TailscaleAuthenticationState.NOT_RUNNING),
        (
            {"BackendState": "NeedsMachineAuth"},
            TailscaleAuthenticationState.NEEDS_LOGIN,
        ),
        ({"BackendState": "NoState"}, TailscaleAuthenticationState.NOT_RUNNING),
        ({"BackendState": "InUseOtherUser"}, TailscaleAuthenticationState.UNAVAILABLE),
        (
            {"BackendState": "Starting", "TailscaleIPs": []},
            TailscaleAuthenticationState.AUTHENTICATED,
        ),
        ({"BackendState": "Starting"}, TailscaleAuthenticationState.AUTHENTICATED),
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


async def _signed_in() -> TailscaleAuthenticationObservation:
    return TailscaleAuthenticationObservation(
        state=TailscaleAuthenticationState.AUTHENTICATED,
        login_name="alice@example.com",
    )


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
            status_reader=_signed_in,
        )
        waiting = await controller.start_login()
        terminal = await controller.wait_for_completion()

    assert waiting.phase is RemoteLoginPhase.WAITING
    assert terminal.phase is RemoteLoginPhase.READY
    assert terminal.login_name == "alice@example.com"
    assert process.closed is True


async def test_the_end_of_a_sign_in_keeps_the_account_a_read_already_found() -> None:
    authorized = anyio.Event()

    class Waiting(_FakeProcess):
        async def wait(self) -> int:
            await authorized.wait()
            return await super().wait()

    process = Waiting(["To authenticate, visit https://login.tailscale.com/a/abc"], 0)
    async with anyio.create_task_group() as task_group:
        controller = RemoteLoginController(
            task_group=task_group,
            process_factory=_factory(process),
            status_reader=_signed_in,
        )
        await controller.start_login()
        while_it_runs = await controller.refresh()
        authorized.set()

    assert while_it_runs.login_name == "alice@example.com"
    assert controller.state() == while_it_runs
    assert process.closed is True


async def test_completed_login_does_not_report_a_private_ip() -> None:
    process = _FakeProcess([], 0)
    async with anyio.create_task_group() as task_group:
        controller = RemoteLoginController(
            task_group=task_group,
            process_factory=_factory(process),
            status_reader=_signed_in,
        )
        state = await controller.start_login()
    assert state.phase is RemoteLoginPhase.READY


async def test_failed_login_keeps_process_output_as_verbatim_evidence() -> None:
    async def signed_out() -> TailscaleAuthenticationObservation:
        return TailscaleAuthenticationObservation(
            state=TailscaleAuthenticationState.NEEDS_LOGIN
        )

    process = _FakeProcess(["Access denied: checkprefs access denied"], 1)
    async with anyio.create_task_group() as task_group:
        controller = RemoteLoginController(
            task_group=task_group,
            process_factory=_factory(process),
            status_reader=signed_out,
        )
        state = await controller.start_login()
        assert await controller.refresh() == state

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


async def test_completed_login_enables_remote_access_once_even_if_refresh_observes_first() -> (
    None
):
    enabled: list[int] = []

    async def enable_access() -> None:
        enabled.append(1)

    async def authenticated() -> TailscaleAuthenticationObservation:
        return TailscaleAuthenticationObservation(
            state=TailscaleAuthenticationState.AUTHENTICATED,
            login_name="owner@example.test",
        )

    process = _FakeProcess(
        ["To authenticate, visit https://login.tailscale.com/a/abc"], 0
    )
    async with anyio.create_task_group() as task_group:
        controller = RemoteLoginController(
            task_group=task_group,
            process_factory=_factory(process),
            status_reader=authenticated,
            on_signed_in=enable_access,
        )
        waiting = await controller.start_login(open_on_ready=True)
        assert waiting.phase is RemoteLoginPhase.WAITING
        refreshed = await controller.refresh()
        terminal = await controller.wait_for_completion()

    assert refreshed.phase is RemoteLoginPhase.READY
    assert refreshed.login_name == "owner@example.test"
    assert terminal.phase is RemoteLoginPhase.READY
    assert len(enabled) == 1


async def test_login_without_open_wish_or_after_withdrawal_opens_nothing() -> None:
    enabled: list[int] = []

    async def enable_access() -> None:
        enabled.append(1)

    process_a = _FakeProcess(
        ["To authenticate, visit https://login.tailscale.com/a/one"], 0
    )
    async with anyio.create_task_group() as task_group:
        controller = RemoteLoginController(
            task_group=task_group,
            process_factory=_factory(process_a),
            on_signed_in=enable_access,
        )
        # Sign-in started without open_on_ready opens nothing.
        await controller.start_login()
        terminal = await controller.wait_for_completion()
    assert terminal.phase is RemoteLoginPhase.READY
    assert enabled == []

    # Failed sign-in followed by a second start without wish leaves no old wish.
    processes = [
        _FakeProcess(["denied"], 1),
        _FakeProcess(["To authenticate, visit https://login.tailscale.com/a/two"], 0),
    ]

    async def next_process() -> LoginProcess:
        return processes.pop(0)

    async with anyio.create_task_group() as task_group:
        controller = RemoteLoginController(
            task_group=task_group,
            process_factory=next_process,
            on_signed_in=enable_access,
        )
        failed = await controller.start_login(open_on_ready=True)
        assert failed.phase is RemoteLoginPhase.FAILED
        await controller.start_login(open_on_ready=False)
        terminal = await controller.wait_for_completion()
    assert terminal.phase is RemoteLoginPhase.READY
    assert enabled == []

    # Withdrawing while waiting stops completion from opening access.
    release = anyio.Event()

    class _HeldProcess:
        def __init__(self) -> None:
            self._emitted = False

        async def readline(self) -> str | None:
            if not self._emitted:
                self._emitted = True
                return "To authenticate, visit https://login.tailscale.com/a/three"
            await release.wait()
            return None

        async def wait(self) -> int:
            return 0

        async def aclose(self) -> None:
            return None

    async with anyio.create_task_group() as task_group:
        controller = RemoteLoginController(
            task_group=task_group,
            process_factory=_factory(_HeldProcess()),
            on_signed_in=enable_access,
        )
        waiting = await controller.start_login(open_on_ready=True)
        assert waiting.phase is RemoteLoginPhase.WAITING
        await controller.withdraw_open_wish()
        release.set()
        terminal = await controller.wait_for_completion()
    assert terminal.phase is RemoteLoginPhase.READY
    assert enabled == []


async def test_failed_enable_during_refresh_records_enable_failure_and_persists_until_cleared() -> (
    None
):
    async def broken_enable() -> None:
        raise RuntimeError("tailscale funnel rejected")

    async def authenticated() -> TailscaleAuthenticationObservation:
        return TailscaleAuthenticationObservation(
            state=TailscaleAuthenticationState.AUTHENTICATED,
            login_name="owner@example.test",
        )

    process = _FakeProcess(
        ["To authenticate, visit https://login.tailscale.com/a/err"], 0
    )
    async with anyio.create_task_group() as task_group:
        controller = RemoteLoginController(
            task_group=task_group,
            process_factory=_factory(process),
            status_reader=authenticated,
            on_signed_in=broken_enable,
        )
        await controller.start_login(open_on_ready=True)
        first = await controller.refresh()
        second = await controller.refresh()
        await controller.wait_for_completion()

    assert first.phase is RemoteLoginPhase.READY
    assert first.enable_failure is not None
    assert first.enable_failure.kind is RemoteAccessReasonKind.FUNNEL_COMMAND_FAILED
    assert first.enable_failure.detail == "tailscale funnel rejected"
    assert second.enable_failure == first.enable_failure
    await controller.withdraw_open_wish()
    assert controller.state().enable_failure is None


async def test_a_withdrawal_counts_while_a_read_finds_the_sign_in_finished() -> None:
    reading, signed_in, withdrawing = anyio.Event(), anyio.Event(), anyio.Event()
    opened: list[int] = []

    class _WaitingProcess(_FakeProcess):
        async def readline(self) -> str | None:
            return await super().readline() or await anyio.sleep_forever()

    async def read_status() -> TailscaleAuthenticationObservation:
        reading.set()
        await signed_in.wait()
        return await _signed_in()

    async def enable_access() -> None:
        opened.append(1)

    async with anyio.create_task_group() as task_group:
        controller = RemoteLoginController(
            task_group=task_group,
            process_factory=_factory(
                _WaitingProcess(["visit https://login.tailscale.com/a/one"], 0)
            ),
            status_reader=read_status,
            on_signed_in=enable_access,
        )
        await controller.start_login(open_on_ready=True)
        task_group.start_soon(controller.refresh)
        await reading.wait()

        async def withdraw() -> None:
            await controller.withdraw_open_wish()
            withdrawing.set()

        task_group.start_soon(withdraw)
        await anyio.wait_all_tasks_blocked()
        signed_in.set()
        await withdrawing.wait()
        assert controller.state().phase is RemoteLoginPhase.READY
        task_group.cancel_scope.cancel()

    assert opened == []
