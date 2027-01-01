"""Every reason carries the next step that resolves that same reason."""

from __future__ import annotations

import pytest
from perdura.contracts.dashboard.backend import (
    RemoteAccessReason,
    RemoteAccessReasonKind,
    RemoteLoginPhase,
    remote_access_diagnostic,
    remote_access_prerequisite_reason,
)

# A reason resolves without a shell command when its next step is a link the
# surface already renders, a control on the surface itself, or an upgrade.
_COMMANDLESS_KINDS = frozenset(
    {
        RemoteAccessReasonKind.FUNNEL_AUTHORIZATION_REQUIRED,
        RemoteAccessReasonKind.DEVICE_AUTHORIZATION_REQUIRED,
        RemoteAccessReasonKind.FUNNEL_STATUS_MALFORMED,
        RemoteAccessReasonKind.FUNNEL_STATUS_UNAVAILABLE,
        RemoteAccessReasonKind.FUNNEL_COMMAND_FAILED,
        RemoteAccessReasonKind.FUNNEL_PORT_CONFLICT,
        RemoteAccessReasonKind.FUNNEL_ORIGIN_NOT_READY,
        RemoteAccessReasonKind.FUNNEL_ORIGIN_TIMEOUT,
        RemoteAccessReasonKind.FUNNEL_CLOSING_UNCONFIRMED,
        RemoteAccessReasonKind.LOGIN_START_FAILED,
        RemoteAccessReasonKind.LOGIN_FAILED,
        RemoteAccessReasonKind.DAEMON_READY,
    }
)


@pytest.mark.parametrize("kind", tuple(RemoteAccessReasonKind))
def test_every_reason_kind_has_a_next_step(kind: RemoteAccessReasonKind) -> None:
    diagnostic = remote_access_diagnostic(RemoteAccessReason(kind=kind))

    assert diagnostic.reason.kind is kind
    if kind in _COMMANDLESS_KINDS:
        assert diagnostic.guide == ()
        return
    assert len(diagnostic.guide) == 1
    assert diagnostic.guide[0].strip() == diagnostic.guide[0]
    assert diagnostic.guide[0] != ""


@pytest.mark.parametrize("kind", tuple(RemoteAccessReasonKind))
def test_a_reason_carries_its_evidence_into_the_diagnostic(
    kind: RemoteAccessReasonKind,
) -> None:
    evidence = "verbatim output from the external tool"

    diagnostic = remote_access_diagnostic(
        RemoteAccessReason(kind=kind, detail=evidence)
    )

    assert diagnostic.reason.detail == evidence


def test_an_absent_client_outranks_every_daemon_observation() -> None:
    reason = remote_access_prerequisite_reason(
        client_installed=False,
        login_phase=RemoteLoginPhase.READY,
        login_failure=None,
    )

    assert reason is not None
    assert reason.kind is RemoteAccessReasonKind.CLIENT_NOT_INSTALLED


def test_an_unreachable_daemon_is_reported_with_its_recorded_failure() -> None:
    recorded = RemoteAccessReason(
        kind=RemoteAccessReasonKind.DAEMON_NOT_RUNNING,
        detail="failed to connect to local Tailscale service; is Tailscale running?",
    )

    reason = remote_access_prerequisite_reason(
        client_installed=True,
        login_phase=RemoteLoginPhase.UNAVAILABLE,
        login_failure=recorded,
    )

    assert reason == recorded


@pytest.mark.parametrize(
    "login_phase",
    tuple(
        phase for phase in RemoteLoginPhase if phase is not RemoteLoginPhase.UNAVAILABLE
    ),
)
def test_a_reachable_daemon_leaves_the_prerequisites_met(
    login_phase: RemoteLoginPhase,
) -> None:
    assert (
        remote_access_prerequisite_reason(
            client_installed=True,
            login_phase=login_phase,
            login_failure=None,
        )
        is None
    )
