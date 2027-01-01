from __future__ import annotations

from dataclasses import dataclass

import anyio
import pytest
from anyio.lowlevel import checkpoint
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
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


class _HeldLogin(_LiveLogin):
    """Each check waits until the test lets it end."""

    def __init__(self) -> None:
        super().__init__()
        self.checks = 0
        self._start, self.started = anyio.create_memory_object_stream[int](10)
        self.gates = [anyio.Event() for _ in range(3)]

    async def refresh(self) -> RemoteLoginState:
        check = self.checks
        self.checks += 1
        await self._start.send(check)
        await self.gates[check].wait()
        return await super().refresh()


def _held_service(login: _HeldLogin) -> BackendSurfaceService:
    return BackendSurfaceService(
        server_state=_ServerState(_Listener(), login),
        client_installed=_client_installed,
        setup_remote_access_action=_completed,
        diagnostics_reader=DashboardRuntimeDiagnosticsView,
        account_usage_reader=_account_usage_view,
    )


@pytest.mark.anyio
async def test_requests_that_meet_a_running_check_take_its_answer() -> None:
    login = _HeldLogin()
    service = _held_service(login)
    seen: list[str | None] = []

    async def look() -> None:
        section = await service.dashboard_section(
            _context(), local_url="", surface_kind=ProductSurfaceKind.WEB_BROWSER
        )
        seen.append(section.unwrap().access.host_login_name)

    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        async with anyio.create_task_group() as pages:
            pages.start_soon(look)
            await login.started.receive()
            for _ in range(3):
                pages.start_soon(look)
            await checkpoint()
            login.tailscale_authenticated = True
            login.gates[0].set()
        assert seen == ["workstation-owner@example.com"] * 4
        assert login.checks == 1

        login.gates[1].set()
        await look()
    assert login.checks == 2


@pytest.mark.anyio
async def test_a_page_that_leaves_does_not_take_the_check_from_the_others() -> None:
    login = _HeldLogin()
    service = _held_service(login)
    seen: list[DashboardRemoteAccessPhase] = []

    async def look() -> None:
        section = await service.dashboard_section(
            _context(), local_url="", surface_kind=ProductSurfaceKind.WEB_BROWSER
        )
        seen.append(section.unwrap().access.phase)

    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        async with (
            anyio.create_task_group() as others,
            anyio.create_task_group() as page,
        ):
            page.start_soon(look)
            await login.started.receive()
            others.start_soon(look)
            others.start_soon(look)
            await checkpoint()
            page.cancel_scope.cancel()
            login.gates[1].set()
    assert seen == [DashboardRemoteAccessPhase.SIGNED_OUT] * 2
    assert login.checks == 2


@pytest.mark.anyio
async def test_an_action_does_not_take_the_answer_of_an_earlier_check() -> None:
    login = _HeldLogin()
    service = _held_service(login)

    async def look() -> None:
        await service.dashboard_section(
            _context(), local_url="", surface_kind=ProductSurfaceKind.WEB_BROWSER
        )

    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        async with anyio.create_task_group() as page:
            page.start_soon(look)
            await login.started.receive()
            login.gates[1].set()
            await service.disable_remote_access(local_url="")
            assert login.checks == 2
            login.gates[0].set()
