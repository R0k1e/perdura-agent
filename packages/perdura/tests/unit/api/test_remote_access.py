from __future__ import annotations

from collections.abc import Awaitable, Callable

import pytest
from perdura.bootstrap.http_server import listener_hosts
from perdura.contracts.dashboard.backend import (
    RemoteAccessReason,
    RemoteAccessReasonKind,
)
from perdura.infra.transport.remote_access.access import (
    format_remote_access_diagnostic,
    observe_remote_access,
    select_bind_host,
)
from perdura.infra.transport.remote_access.contracts import (
    ALL_INTERFACES_IPV4,
    LOCALHOST_IPV4,
    BindAccessScope,
)
from perdura.infra.transport.remote_access.login import (
    TailscaleAuthenticationObservation,
    TailscaleAuthenticationState,
)


def _answers(
    observation: TailscaleAuthenticationObservation,
) -> Callable[[], Awaitable[TailscaleAuthenticationObservation]]:
    async def read() -> TailscaleAuthenticationObservation:
        return observation

    return read


def _refuses_to_answer() -> Callable[[], Awaitable[TailscaleAuthenticationObservation]]:
    async def read() -> TailscaleAuthenticationObservation:
        raise AssertionError("the CLI must not be invoked when it is not installed")

    return read


@pytest.mark.parametrize(
    "primary_host", (LOCALHOST_IPV4, "100.88.12.34", ALL_INTERFACES_IPV4)
)
def test_uvicorn_is_always_loopback_only(primary_host: str) -> None:
    assert listener_hosts(primary_host) == (LOCALHOST_IPV4,)


def test_remote_required_does_not_change_uvicorn_bind_target() -> None:
    selection = select_bind_host(port=8000)
    assert selection.host == LOCALHOST_IPV4
    assert selection.scope is BindAccessScope.LOCAL_ONLY
    assert selection.warning == (
        "Uvicorn is loopback-only; remote access is provided by Funnel."
    )


def test_non_loopback_explicit_host_is_rejected() -> None:
    selection = select_bind_host(port=8123)
    assert selection.host == LOCALHOST_IPV4


async def test_a_daemon_that_answers_but_is_signed_out_says_so() -> None:
    """A running daemon nobody signed in to is not "remote access available".

    This is the state a fresh install leaves behind, and reporting it as ready
    is what told an operator everything was fine while nothing worked.
    """

    diagnostic = await observe_remote_access(
        command_probe=lambda _command: "/usr/bin/tailscale",
        status_reader=_answers(
            TailscaleAuthenticationObservation(
                state=TailscaleAuthenticationState.NEEDS_LOGIN
            )
        ),
    )

    assert diagnostic.reason.kind is RemoteAccessReasonKind.DEVICE_NOT_SIGNED_IN
    assert diagnostic.reason.detail is None
    assert diagnostic.guide == ("perdura remote-access login",)
    format_remote_access_diagnostic(diagnostic)


async def test_a_signed_in_daemon_is_reported_as_available() -> None:
    diagnostic = await observe_remote_access(
        command_probe=lambda _command: "/usr/bin/tailscale",
        status_reader=_answers(
            TailscaleAuthenticationObservation(
                state=TailscaleAuthenticationState.AUTHENTICATED,
                login_name="operator@example.com",
            )
        ),
    )

    assert diagnostic.reason.kind is RemoteAccessReasonKind.DAEMON_READY
    assert diagnostic.guide == ()


async def test_a_daemon_that_does_not_answer_is_reported_with_its_own_output() -> None:
    evidence = "failed to connect to local Tailscale daemon for /localapi/v0/status"
    diagnostic = await observe_remote_access(
        command_probe=lambda _command: "/usr/bin/tailscale",
        status_reader=_answers(
            TailscaleAuthenticationObservation(
                state=TailscaleAuthenticationState.UNAVAILABLE,
                detail=evidence,
            )
        ),
    )

    assert diagnostic.reason.kind is RemoteAccessReasonKind.DAEMON_NOT_RUNNING
    assert diagnostic.reason.detail == evidence
    assert diagnostic.guide == ("perdura remote-access setup",)


async def test_an_absent_client_is_concluded_without_invoking_anything() -> None:
    diagnostic = await observe_remote_access(
        command_probe=lambda _command: None,
        status_reader=_refuses_to_answer(),
    )

    assert diagnostic.reason.kind is RemoteAccessReasonKind.CLIENT_NOT_INSTALLED


async def test_format_remote_access_diagnostic_reports_prerequisite_readiness() -> None:
    diagnostic = await observe_remote_access(
        command_probe=lambda _command: "/usr/bin/tailscale",
        status_reader=_answers(
            TailscaleAuthenticationObservation(
                state=TailscaleAuthenticationState.AUTHENTICATED,
                login_name="operator@example.com",
            )
        ),
    )

    assert format_remote_access_diagnostic(diagnostic).startswith(
        "Remote access prerequisites ready:"
    )


def test_no_reason_of_remote_access_carries_a_credential() -> None:
    reason = RemoteAccessReason(
        kind=RemoteAccessReasonKind.FUNNEL_CLOSING_UNCONFIRMED,
        detail="access denied, auth_token=dummy-token",  # pragma: allowlist secret
    )

    assert reason.detail == "access denied, auth_token=[REDACTED]"
