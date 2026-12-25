from __future__ import annotations

from dataclasses import dataclass

import pytest
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundarySourcePlane,
    BoundaryTraceContext,
)
from perdura.app.backend_dashboard import BackendSurfaceService
from perdura.contracts.dashboard.backend import (
    DashboardRemoteAccessPhase,
    RemoteAccessReasonKind,
    RemoteLoginPhase,
)
from perdura.contracts.dashboard.instance_diagnostics import (
    DashboardRuntimeAccountUsageView,
    DashboardRuntimeDiagnosticsView,
)
from perdura.contracts.update_surface import ProductSurfaceKind
from perdura.infra.transport.remote_access.login import RemoteLoginState
from perdura.infra.transport.remote_access.tailscale_funnel import TailscaleFunnelState
from perdura.primitive.identities import PrincipalId, RequestId


class _LiveLogin:
    def __init__(self) -> None:
        self.current = RemoteLoginState()
        self.tailscale_authenticated = False

    def state(self) -> RemoteLoginState:
        return self.current

    async def refresh(self) -> RemoteLoginState:
        if self.tailscale_authenticated:
            self.current = RemoteLoginState(
                phase=RemoteLoginPhase.READY,
                login_name="workstation-owner@example.com",
            )
        return self.current

    async def start_login(self, *, open_on_ready: bool = False) -> RemoteLoginState:
        self.current = RemoteLoginState(
            phase=RemoteLoginPhase.WAITING,
            login_url="https://login.tailscale.com/a/live-status",
        )
        return self.current

    async def withdraw_open_wish(self) -> None:
        return None


class _Listener:
    def state(self) -> TailscaleFunnelState:
        return TailscaleFunnelState()

    async def refresh(self) -> TailscaleFunnelState:
        return self.state()

    async def enable(self) -> TailscaleFunnelState:
        return TailscaleFunnelState(enabled=True)

    async def disable(self) -> TailscaleFunnelState:
        return TailscaleFunnelState()


@dataclass
class _ServerState:
    remote_listener: _Listener
    remote_login: _LiveLogin


def _client_installed() -> bool:
    return True


async def _account_usage_view() -> DashboardRuntimeAccountUsageView:
    return DashboardRuntimeAccountUsageView()


_LOCAL_OPERATOR = PrincipalId("local:operator")


def _context(
    principal_id: PrincipalId = _LOCAL_OPERATOR,
) -> BoundaryCallContext:
    return BoundaryCallContext(
        request_id=RequestId("remote-access-live-status"),
        principal_id=principal_id,
        capabilities=frozenset(),
        source_plane=BoundarySourcePlane.DASHBOARD,
        trace_context=BoundaryTraceContext(),
    )


@pytest.mark.anyio
async def test_dashboard_section_refreshes_external_tailscale_login_state() -> None:
    state = _ServerState(_Listener(), _LiveLogin())
    service = BackendSurfaceService(
        server_state=state,
        client_installed=_client_installed,
        setup_remote_access_action=lambda: _completed(),
        diagnostics_reader=DashboardRuntimeDiagnosticsView,
        account_usage_reader=_account_usage_view,
    )

    initial = await service.dashboard_section(
        _context(),
        local_url="http://127.0.0.1:8126/dashboard/ui",
        surface_kind=ProductSurfaceKind.WEB_BROWSER,
    )
    assert initial.unwrap().access.phase is DashboardRemoteAccessPhase.SIGNED_OUT

    state.remote_login.tailscale_authenticated = True
    refreshed = await service.dashboard_section(
        _context(),
        local_url="http://127.0.0.1:8126/dashboard/ui",
        surface_kind=ProductSurfaceKind.WEB_BROWSER,
    )
    access = refreshed.unwrap().access
    assert access.phase is DashboardRemoteAccessPhase.DISABLED
    assert access.primary_action == "enable"
    assert access.host_login_name == "workstation-owner@example.com"

    remote = await service.dashboard_section(
        _context(PrincipalId("tailscale:alice@example.com")),
        local_url="http://127.0.0.1:8126/dashboard/ui",
        surface_kind=ProductSurfaceKind.MOBILE_APP,
    )
    remote_access = remote.unwrap().access
    assert remote_access.phase is DashboardRemoteAccessPhase.DISABLED
    assert remote_access.primary_action is None
    assert remote_access.reason.kind is RemoteAccessReasonKind.DAEMON_READY
    # host_login_name is a read-only display fact, not a mutation capability:
    # unlike primary_action it is not suppressed for the remote principal.
    assert remote_access.host_login_name == "workstation-owner@example.com"


async def _completed() -> None:
    return None


pytestmark = pytest.mark.contract_family("runtime.host")
