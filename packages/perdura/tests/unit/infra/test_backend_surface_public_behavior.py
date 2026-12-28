from __future__ import annotations

from dataclasses import dataclass

import pytest
from perdura.app.backend_dashboard import BackendSurfaceService
from perdura.contracts.dashboard.backend import (
    BackendAccessView,
    DashboardRemoteAccessAction,
    DashboardRemoteAccessPhase,
    FunnelMapping,
    RemoteAccessReason,
    RemoteAccessReasonKind,
    RemoteLoginPhase,
    remote_access_diagnostic,
)
from perdura.contracts.dashboard.instance_diagnostics import (
    DashboardRuntimeAccountUsageView,
    DashboardRuntimeDiagnosticsView,
)
from perdura.infra.transport.remote_access.login import RemoteLoginState
from perdura.infra.transport.remote_access.tailscale_funnel import TailscaleFunnelState

_LOCAL_URL = "http://127.0.0.1:8126/dashboard/ui"
_VIEW_ARGS = {"local_url": _LOCAL_URL}
_READ_VIEW_ARGS = {"actions_allowed": True, **_VIEW_ARGS}

_DAEMON_EVIDENCE = "failed to connect to local Tailscale service; is Tailscale running?"
_SERVE_EVIDENCE = (
    "Failed to connect to local Tailscale daemon for /localapi/v0/serve-config; "
    "not running? Error: dial unix /var/run/tailscale/tailscaled.sock: connect: no such file or directory"
)

_IDLE_LISTENER = TailscaleFunnelState()
_IDLE_LOGIN = RemoteLoginState()
_READY_LOGIN = RemoteLoginState(phase=RemoteLoginPhase.READY)
_UNREACHABLE_LOGIN = RemoteLoginState(
    phase=RemoteLoginPhase.UNAVAILABLE,
    failure=RemoteAccessReason(
        kind=RemoteAccessReasonKind.DAEMON_NOT_RUNNING,
        detail=_DAEMON_EVIDENCE,
    ),
)
_STALE_SERVE_FAILURE = TailscaleFunnelState(
    has_history=True,
    mapping=FunnelMapping.UNKNOWN,
    failure=RemoteAccessReason(
        kind=RemoteAccessReasonKind.FUNNEL_STATUS_UNAVAILABLE,
        detail=_SERVE_EVIDENCE,
    ),
)


class _Listener:
    def __init__(
        self,
        state: TailscaleFunnelState,
        observed: TailscaleFunnelState | None = None,
    ) -> None:
        self.current = state
        self._observed = observed

    def state(self) -> TailscaleFunnelState:
        return self.current

    async def refresh(self) -> TailscaleFunnelState:
        if self._observed is not None:
            self.current = self._observed
        return self.current

    def want_open(self) -> None:
        return None

    async def enable(self) -> TailscaleFunnelState:
        self.current = TailscaleFunnelState(
            mapping=FunnelMapping.OPEN,
            enabled=True,
            remote_url="https://host.tailnet.ts.net/dashboard/ui",
        )
        return self.current

    async def disable(self) -> TailscaleFunnelState:
        self.current = TailscaleFunnelState()
        return self.current


class _Login:
    def __init__(self, state: RemoteLoginState) -> None:
        self.current = state

    def state(self) -> RemoteLoginState:
        return self.current

    async def refresh(self) -> RemoteLoginState:
        return self.current

    async def start_login(self, *, open_on_ready: bool = False) -> RemoteLoginState:
        self.current = RemoteLoginState(
            phase=RemoteLoginPhase.WAITING,
            login_url="https://login.tailscale.com/example",
        )
        return self.current

    async def withdraw_open_wish(self) -> None:
        return None


@dataclass
class _ServerState:
    remote_listener: _Listener
    remote_login: _Login


@dataclass
class _ClientProbe:
    installed: bool

    def __call__(self) -> bool:
        return self.installed


async def _setup_remote_access() -> None:
    return None


async def _account_usage_view() -> DashboardRuntimeAccountUsageView:
    return DashboardRuntimeAccountUsageView()


def _service(
    *,
    listener: TailscaleFunnelState,
    login: RemoteLoginState,
    client_installed: bool = True,
    listener_observes: TailscaleFunnelState | None = None,
) -> tuple[BackendSurfaceService, _ServerState, _ClientProbe]:
    state = _ServerState(_Listener(listener, listener_observes), _Login(login))
    probe = _ClientProbe(client_installed)
    service = BackendSurfaceService(
        server_state=state,
        client_installed=probe,
        setup_remote_access_action=_setup_remote_access,
        diagnostics_reader=DashboardRuntimeDiagnosticsView,
        account_usage_reader=_account_usage_view,
    )
    return service, state, probe


def _view(
    *,
    listener: TailscaleFunnelState = _IDLE_LISTENER,
    login: RemoteLoginState = _IDLE_LOGIN,
    client_installed: bool = True,
) -> BackendAccessView:
    service, _state, _probe = _service(
        listener=listener, login=login, client_installed=client_installed
    )
    return service.read_access_view(**_READ_VIEW_ARGS)


@pytest.mark.parametrize(
    ("listener", "login", "client_installed", "phase", "kind", "detail", "action"),
    [
        pytest.param(
            TailscaleFunnelState(),
            RemoteLoginState(),
            False,
            DashboardRemoteAccessPhase.UNAVAILABLE,
            RemoteAccessReasonKind.CLIENT_NOT_INSTALLED,
            None,
            None,
            id="unavailable-client-missing",
        ),
        pytest.param(
            TailscaleFunnelState(),
            _UNREACHABLE_LOGIN,
            True,
            DashboardRemoteAccessPhase.UNAVAILABLE,
            RemoteAccessReasonKind.DAEMON_NOT_RUNNING,
            _DAEMON_EVIDENCE,
            DashboardRemoteAccessAction.SETUP,
            id="unavailable-daemon-stopped",
        ),
        pytest.param(
            _STALE_SERVE_FAILURE,
            _UNREACHABLE_LOGIN,
            True,
            DashboardRemoteAccessPhase.UNAVAILABLE,
            RemoteAccessReasonKind.DAEMON_NOT_RUNNING,
            _DAEMON_EVIDENCE,
            DashboardRemoteAccessAction.SETUP,
            id="unavailable-daemon-stopped-with-a-recorded-serve-failure",
        ),
        pytest.param(
            TailscaleFunnelState(),
            RemoteLoginState(),
            True,
            DashboardRemoteAccessPhase.SIGNED_OUT,
            RemoteAccessReasonKind.DEVICE_NOT_SIGNED_IN,
            None,
            DashboardRemoteAccessAction.LOGIN,
            id="signed-out",
        ),
        pytest.param(
            TailscaleFunnelState(),
            _READY_LOGIN,
            True,
            DashboardRemoteAccessPhase.DISABLED,
            RemoteAccessReasonKind.DAEMON_READY,
            None,
            DashboardRemoteAccessAction.ENABLE,
            id="disabled",
        ),
        pytest.param(
            TailscaleFunnelState(
                mapping=FunnelMapping.UNKNOWN,
                authorization_url="https://login.tailscale.com/a/serve",
            ),
            _READY_LOGIN,
            True,
            DashboardRemoteAccessPhase.APPROVAL_REQUIRED,
            RemoteAccessReasonKind.FUNNEL_AUTHORIZATION_REQUIRED,
            None,
            DashboardRemoteAccessAction.ENABLE,
            id="approval-required-serve",
        ),
        pytest.param(
            TailscaleFunnelState(),
            RemoteLoginState(
                phase=RemoteLoginPhase.WAITING,
                login_url="https://login.tailscale.com/a/device",
            ),
            True,
            DashboardRemoteAccessPhase.APPROVAL_REQUIRED,
            RemoteAccessReasonKind.DEVICE_AUTHORIZATION_REQUIRED,
            None,
            None,
            id="approval-required-device",
        ),
        pytest.param(
            TailscaleFunnelState(
                mapping=FunnelMapping.OPEN,
                enabled=True,
                remote_url="https://host.tailnet.ts.net/dashboard/ui",
            ),
            _READY_LOGIN,
            True,
            DashboardRemoteAccessPhase.ENABLED,
            RemoteAccessReasonKind.DAEMON_READY,
            None,
            DashboardRemoteAccessAction.DISABLE,
            id="enabled",
        ),
        pytest.param(
            TailscaleFunnelState(
                mapping=FunnelMapping.UNKNOWN,
                failure=RemoteAccessReason(
                    kind=RemoteAccessReasonKind.FUNNEL_PORT_CONFLICT
                ),
            ),
            _READY_LOGIN,
            True,
            DashboardRemoteAccessPhase.CONFLICT,
            RemoteAccessReasonKind.FUNNEL_PORT_CONFLICT,
            None,
            None,
            id="conflict",
        ),
        pytest.param(
            TailscaleFunnelState(
                mapping=FunnelMapping.UNKNOWN,
                failure=RemoteAccessReason(
                    kind=RemoteAccessReasonKind.FUNNEL_COMMAND_FAILED,
                    detail="Access denied: checkprefs access denied",
                ),
            ),
            _READY_LOGIN,
            True,
            DashboardRemoteAccessPhase.FAILED,
            RemoteAccessReasonKind.FUNNEL_COMMAND_FAILED,
            "Access denied: checkprefs access denied",
            DashboardRemoteAccessAction.ENABLE,
            id="failed-listener",
        ),
        pytest.param(
            TailscaleFunnelState(),
            RemoteLoginState(
                phase=RemoteLoginPhase.FAILED,
                failure=RemoteAccessReason(
                    kind=RemoteAccessReasonKind.LOGIN_FAILED,
                    detail="Access denied: checkprefs access denied",
                ),
            ),
            True,
            DashboardRemoteAccessPhase.FAILED,
            RemoteAccessReasonKind.LOGIN_FAILED,
            "Access denied: checkprefs access denied",
            DashboardRemoteAccessAction.LOGIN,
            id="failed-login",
        ),
    ],
)
def test_every_phase_projects_a_structured_reason_and_action(
    listener: TailscaleFunnelState,
    login: RemoteLoginState,
    client_installed: bool,
    phase: DashboardRemoteAccessPhase,
    kind: RemoteAccessReasonKind,
    detail: str | None,
    action: DashboardRemoteAccessAction | None,
) -> None:
    view = _view(listener=listener, login=login, client_installed=client_installed)

    assert view.phase is phase
    assert view.reason.kind is kind
    assert view.reason.detail == detail
    assert view.primary_action is action
    # The next step always belongs to the reason actually being reported, never
    # to some other observation's conclusion.
    assert view.guide == remote_access_diagnostic(view.reason).guide


def test_a_recorded_serve_failure_never_outranks_an_unreachable_daemon() -> None:
    view = _view(listener=_STALE_SERVE_FAILURE, login=_UNREACHABLE_LOGIN)

    assert view.reason.kind is RemoteAccessReasonKind.DAEMON_NOT_RUNNING
    assert view.reason.detail == _DAEMON_EVIDENCE
    assert view.guide == ("perdura remote-access setup",)


@pytest.mark.parametrize("installed", [False, True])
def test_a_known_stop_outranks_a_stale_closing(installed: bool) -> None:
    view = _view(
        listener=TailscaleFunnelState(
            mapping=FunnelMapping.OPEN,
            failure=RemoteAccessReason(
                kind=RemoteAccessReasonKind.FUNNEL_CLOSING_UNCONFIRMED
            ),
        ),
        login=_UNREACHABLE_LOGIN,
        client_installed=installed,
    )
    assert view.phase is DashboardRemoteAccessPhase.UNAVAILABLE
    assert view.reason.kind is (
        RemoteAccessReasonKind.DAEMON_NOT_RUNNING
        if installed
        else RemoteAccessReasonKind.CLIENT_NOT_INSTALLED
    )


@pytest.mark.parametrize(
    ("listener", "login", "mapping", "action"),
    [
        (
            TailscaleFunnelState(),
            _READY_LOGIN,
            FunnelMapping.CLOSED,
            DashboardRemoteAccessAction.ENABLE,
        ),
        (
            TailscaleFunnelState(
                mapping=FunnelMapping.OPEN,
                remote_url="https://host.example.ts.net:8443/dashboard/ui",
                failure=RemoteAccessReason(
                    kind=RemoteAccessReasonKind.FUNNEL_ORIGIN_NOT_READY
                ),
            ),
            _READY_LOGIN,
            FunnelMapping.OPEN,
            DashboardRemoteAccessAction.DISABLE,
        ),
        (
            TailscaleFunnelState(
                mapping=FunnelMapping.OPEN,
                remote_url="https://host.example.ts.net:8443/dashboard/ui",
                failure=RemoteAccessReason(
                    kind=RemoteAccessReasonKind.FUNNEL_ORIGIN_TIMEOUT
                ),
            ),
            _READY_LOGIN,
            FunnelMapping.OPEN,
            DashboardRemoteAccessAction.ENABLE,
        ),
        (
            TailscaleFunnelState(
                mapping=FunnelMapping.UNKNOWN,
                authorization_url="https://login.tailscale.com/a/serve",
            ),
            _READY_LOGIN,
            FunnelMapping.UNKNOWN,
            DashboardRemoteAccessAction.ENABLE,
        ),
        (
            TailscaleFunnelState(
                mapping=FunnelMapping.UNKNOWN,
                failure=RemoteAccessReason(
                    kind=RemoteAccessReasonKind.FUNNEL_PORT_CONFLICT
                ),
            ),
            _READY_LOGIN,
            FunnelMapping.UNKNOWN,
            None,
        ),
        (
            TailscaleFunnelState(
                mapping=FunnelMapping.UNKNOWN,
                failure=RemoteAccessReason(
                    kind=RemoteAccessReasonKind.FUNNEL_COMMAND_FAILED
                ),
            ),
            _READY_LOGIN,
            FunnelMapping.UNKNOWN,
            DashboardRemoteAccessAction.ENABLE,
        ),
        (
            _STALE_SERVE_FAILURE,
            _READY_LOGIN,
            FunnelMapping.UNKNOWN,
            DashboardRemoteAccessAction.DISABLE,
        ),
        (
            _STALE_SERVE_FAILURE,
            _UNREACHABLE_LOGIN,
            FunnelMapping.CLOSED,
            DashboardRemoteAccessAction.SETUP,
        ),
        (
            _STALE_SERVE_FAILURE,
            _IDLE_LOGIN,
            FunnelMapping.UNKNOWN,
            DashboardRemoteAccessAction.DISABLE,
        ),
        (
            TailscaleFunnelState(
                mapping=FunnelMapping.OPEN,
                remote_url="https://host.example.ts.net:8443/dashboard/ui",
                failure=RemoteAccessReason(
                    kind=RemoteAccessReasonKind.FUNNEL_ORIGIN_TIMEOUT
                ),
            ),
            _IDLE_LOGIN,
            FunnelMapping.OPEN,
            DashboardRemoteAccessAction.ENABLE,
        ),
    ],
)
def test_mapping_is_independent_of_readiness_and_next_action(
    listener, login, mapping, action
):
    view = _view(listener=listener, login=login)
    assert view.primary_action is action
    assert view.model_dump()["mapping"] == mapping


def test_port_conflict_is_derived_from_reason_kind_not_from_error_text() -> None:
    conflict_without_the_word = _view(
        listener=TailscaleFunnelState(
            failure=RemoteAccessReason(kind=RemoteAccessReasonKind.FUNNEL_PORT_CONFLICT)
        ),
        login=_READY_LOGIN,
    )
    failure_naming_the_word = _view(
        listener=TailscaleFunnelState(
            failure=RemoteAccessReason(
                kind=RemoteAccessReasonKind.FUNNEL_COMMAND_FAILED,
                detail="HTTPS port 443 is occupied by another process",
            )
        ),
        login=_READY_LOGIN,
    )

    assert conflict_without_the_word.phase is DashboardRemoteAccessPhase.CONFLICT
    assert failure_naming_the_word.phase is DashboardRemoteAccessPhase.FAILED
    assert failure_naming_the_word.primary_action is DashboardRemoteAccessAction.ENABLE


def test_external_process_output_reaches_the_view_verbatim() -> None:
    evidence = (
        "tailscale up exited with code 1: Access denied: checkprefs access denied"
    )
    view = _view(
        login=RemoteLoginState(
            phase=RemoteLoginPhase.FAILED,
            failure=RemoteAccessReason(
                kind=RemoteAccessReasonKind.LOGIN_FAILED, detail=evidence
            ),
        )
    )

    assert view.reason.detail == evidence


def test_failed_login_without_recorded_evidence_still_carries_a_kind() -> None:
    view = _view(login=RemoteLoginState(phase=RemoteLoginPhase.FAILED))

    assert view.phase is DashboardRemoteAccessPhase.FAILED
    assert view.reason.kind is RemoteAccessReasonKind.LOGIN_FAILED
    assert view.reason.detail is None


def test_unreachable_daemon_without_recorded_evidence_still_carries_a_kind() -> None:
    view = _view(login=RemoteLoginState(phase=RemoteLoginPhase.UNAVAILABLE))

    assert view.phase is DashboardRemoteAccessPhase.UNAVAILABLE
    assert view.reason.kind is RemoteAccessReasonKind.DAEMON_NOT_RUNNING
    assert view.reason.detail is None
    assert view.primary_action is DashboardRemoteAccessAction.SETUP


def test_actions_are_withheld_from_a_non_operator_principal() -> None:
    service, _state, _probe = _service(
        listener=TailscaleFunnelState(
            mapping=FunnelMapping.OPEN,
            enabled=True,
            remote_url="https://host.tailnet.ts.net/dashboard/ui",
        ),
        login=_READY_LOGIN,
    )

    view = service.read_access_view(actions_allowed=False, **_VIEW_ARGS)

    assert view.phase is DashboardRemoteAccessPhase.ENABLED
    assert view.primary_action is None


def test_setup_is_withheld_from_a_non_operator_principal() -> None:
    service, _state, _probe = _service(
        listener=_STALE_SERVE_FAILURE,
        login=_UNREACHABLE_LOGIN,
    )

    view = service.read_access_view(actions_allowed=False, **_VIEW_ARGS)

    assert view.phase is DashboardRemoteAccessPhase.UNAVAILABLE
    assert view.reason.kind is RemoteAccessReasonKind.DAEMON_NOT_RUNNING
    assert view.primary_action is None


@pytest.mark.anyio
async def test_a_refresh_retakes_the_serve_observation_even_when_unreachable() -> None:
    """A dead daemon must not leave a remembered Serve URL behind.

    The transport authority reads that URL per request without refreshing it,
    so the observation has to be re-taken here or the host keeps admitting an
    authority that no longer exists.
    """

    service, state, _probe = _service(
        listener=TailscaleFunnelState(
            mapping=FunnelMapping.OPEN,
            enabled=True,
            remote_url="https://host.tailnet.ts.net/dashboard/ui",
        ),
        login=_UNREACHABLE_LOGIN,
        listener_observes=_STALE_SERVE_FAILURE,
    )

    view = await service.refresh_access_view(actions_allowed=True, **_VIEW_ARGS)

    assert state.remote_listener.state().remote_url is None
    assert view.phase is DashboardRemoteAccessPhase.UNAVAILABLE
    assert view.remote_url is None


@pytest.mark.anyio
async def test_backend_access_public_state_transitions() -> None:
    service, state, probe = _service(
        listener=TailscaleFunnelState(),
        login=RemoteLoginState(),
    )
    initial = service.read_access_view(**_READ_VIEW_ARGS)
    assert initial.phase is DashboardRemoteAccessPhase.SIGNED_OUT
    assert initial.reason.kind is RemoteAccessReasonKind.DEVICE_NOT_SIGNED_IN
    assert initial.guide == ("perdura remote-access login",)
    assert initial.primary_action is DashboardRemoteAccessAction.LOGIN
    assert initial.host_login_name is None

    setup = await service.setup_remote_access(**_VIEW_ARGS)
    assert setup.phase is DashboardRemoteAccessPhase.APPROVAL_REQUIRED
    assert setup.authorization_url is not None

    waiting = await service.start_remote_access_login(**_VIEW_ARGS)
    assert waiting.phase is DashboardRemoteAccessPhase.APPROVAL_REQUIRED
    assert waiting.authorization_url is not None

    state.remote_login.current = RemoteLoginState(
        phase=RemoteLoginPhase.READY, login_name="alice@example.com"
    )
    enabled = await service.enable_remote_access(**_VIEW_ARGS)
    assert enabled.phase is DashboardRemoteAccessPhase.ENABLED
    assert enabled.primary_action is DashboardRemoteAccessAction.DISABLE
    assert enabled.host_login_name == "alice@example.com"

    disabled = await service.disable_remote_access(**_VIEW_ARGS)
    assert disabled.phase is DashboardRemoteAccessPhase.DISABLED
    assert disabled.primary_action is DashboardRemoteAccessAction.ENABLE
    assert state.remote_listener.state().remote_url is None
    assert disabled.host_login_name == "alice@example.com"

    state.remote_listener.current = TailscaleFunnelState(
        failure=RemoteAccessReason(kind=RemoteAccessReasonKind.FUNNEL_PORT_CONFLICT)
    )
    conflict = service.read_access_view(**_READ_VIEW_ARGS)
    assert conflict.phase is DashboardRemoteAccessPhase.CONFLICT

    state.remote_login.current = _UNREACHABLE_LOGIN
    unavailable = service.read_access_view(**_READ_VIEW_ARGS)
    assert unavailable.phase is DashboardRemoteAccessPhase.UNAVAILABLE
    assert unavailable.primary_action is DashboardRemoteAccessAction.SETUP
    assert unavailable.guide == ("perdura remote-access setup",)

    probe.installed = False
    uninstalled = service.read_access_view(**_READ_VIEW_ARGS)
    assert uninstalled.phase is DashboardRemoteAccessPhase.UNAVAILABLE
    assert uninstalled.reason.kind is RemoteAccessReasonKind.CLIENT_NOT_INSTALLED
    assert uninstalled.primary_action is None
