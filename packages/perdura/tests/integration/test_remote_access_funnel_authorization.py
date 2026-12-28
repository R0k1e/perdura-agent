from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundarySourcePlane,
    BoundaryTraceContext,
    MutationCallContext,
)
from perdura.app.backend_dashboard import BackendSurfaceService
from perdura.contracts.dashboard.backend import (
    DashboardRemoteAccessAction,
    DashboardRemoteAccessPhase,
    RemoteAccessReasonKind,
    RemoteLoginPhase,
)
from perdura.contracts.dashboard.instance_diagnostics import (
    DashboardRuntimeAccountUsageView,
    DashboardRuntimeDiagnosticsView,
)
from perdura.contracts.update_surface import ProductSurfaceKind
from perdura.infra.persistence.security.api_token import InstanceApiToken
from perdura.infra.transport.remote_access.login import RemoteLoginState
from perdura.infra.transport.remote_access.tailscale_funnel import (
    TailscaleFunnelController,
    TailscaleFunnelTarget,
)
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import PrincipalId, RequestId


class _ReadyLogin:
    def state(self) -> RemoteLoginState:
        return RemoteLoginState(phase=RemoteLoginPhase.READY)

    async def refresh(self) -> RemoteLoginState:
        return self.state()

    async def start_login(self, *, open_on_ready: bool = False) -> RemoteLoginState:
        return self.state()

    async def withdraw_open_wish(self) -> None:
        return None


@dataclass
class _ServerState:
    remote_listener: TailscaleFunnelController
    remote_login: _ReadyLogin


def _client_installed() -> bool:
    return True


async def _account_usage_view() -> DashboardRuntimeAccountUsageView:
    return DashboardRuntimeAccountUsageView()


def _call_context() -> BoundaryCallContext:
    return BoundaryCallContext(
        request_id=RequestId("remote-access-funnel-authorization"),
        principal_id=PrincipalId("local:operator"),
        capabilities=frozenset(),
        source_plane=BoundarySourcePlane.DASHBOARD,
        trace_context=BoundaryTraceContext(),
    )


def _mutation_context() -> MutationCallContext:
    return MutationCallContext(
        call=_call_context(),
        idempotency_key=IdempotencyKey("remote-access-funnel-enable"),
    )


async def _ready_origin(_url: str) -> bool:
    return True


@pytest.mark.anyio
async def test_enable_projects_funnel_authorization_instead_of_http_failure() -> None:
    async def command_runner(argv: tuple[str, ...]) -> tuple[int, str, str]:
        if argv == ("tailscale", "funnel", "status", "--json"):
            return 0, '{"Web": {}}', ""
        assert argv == (
            "tailscale",
            "funnel",
            "--yes",
            "--bg",
            "--https=8443",
            "http://127.0.0.1:8420",
        )
        return (
            124,
            "",
            "tailscale command timed out after 5.0s; "
            "authorize at https://login.tailscale.com/a/funnel",
        )

    state = _ServerState(
        remote_listener=TailscaleFunnelController(
            target=TailscaleFunnelTarget(port=8420),
            command_runner=command_runner,
            origin_probe=_ready_origin,
        ),
        remote_login=_ReadyLogin(),
    )
    service = BackendSurfaceService(
        server_state=state,
        client_installed=_client_installed,
        setup_remote_access_action=lambda: _completed(),
        diagnostics_reader=DashboardRuntimeDiagnosticsView,
        account_usage_reader=_account_usage_view,
    )

    result = await service.dashboard_enable_remote_access(
        _mutation_context(),
        local_url="http://127.0.0.1:8420/dashboard/ui",
    )

    access = result.unwrap()
    assert access.phase is DashboardRemoteAccessPhase.APPROVAL_REQUIRED
    assert access.authorization_url == "https://login.tailscale.com/a/funnel"
    assert access.mapping == "unknown"


@pytest.mark.anyio
async def test_enable_projects_funnel_command_failure_for_dashboard_retry() -> None:
    async def command_runner(argv: tuple[str, ...]) -> tuple[int, str, str]:
        if argv == ("tailscale", "funnel", "status", "--json"):
            return 0, '{"Web": {}}', ""
        return 1, "", "permission denied"

    state = _ServerState(
        remote_listener=TailscaleFunnelController(
            target=TailscaleFunnelTarget(port=8420),
            command_runner=command_runner,
            origin_probe=_ready_origin,
        ),
        remote_login=_ReadyLogin(),
    )
    service = BackendSurfaceService(
        server_state=state,
        client_installed=_client_installed,
        setup_remote_access_action=lambda: _completed(),
        diagnostics_reader=DashboardRuntimeDiagnosticsView,
        account_usage_reader=_account_usage_view,
    )

    result = await service.dashboard_enable_remote_access(
        _mutation_context(),
        local_url="http://127.0.0.1:8420/dashboard/ui",
    )

    access = result.unwrap()
    assert access.phase is DashboardRemoteAccessPhase.FAILED
    assert access.primary_action is DashboardRemoteAccessAction.ENABLE
    assert access.reason.kind is RemoteAccessReasonKind.FUNNEL_COMMAND_FAILED
    assert access.reason.detail == "permission denied"
    assert access.mapping == "unknown"
    assert access.guide == ()


async def _completed() -> None:
    return None


@pytest.mark.anyio
async def test_enable_preserves_serve_on_443_and_publishes_8443_qr(
    tmp_path: Path,
) -> None:
    host = "phone.example.ts.net"
    web = {f"{host}:443": {"Handlers": {"/": {"Proxy": "http://127.0.0.1:8420"}}}}
    allowed: dict[str, bool] = {}
    probes: list[str] = []

    async def command_runner(argv: tuple[str, ...]) -> tuple[int, str, str]:
        if argv == ("tailscale", "funnel", "status", "--json"):
            return 0, json.dumps({"Web": web, "AllowFunnel": allowed}), ""
        assert argv == (
            "tailscale",
            "funnel",
            "--yes",
            "--bg",
            "--https=8443",
            "http://127.0.0.1:8765",
        )
        web[f"{host}:8443"] = {"Handlers": {"/": {"Proxy": "http://127.0.0.1:8765"}}}
        allowed[f"{host}:8443"] = True
        return 0, "", ""

    async def origin_probe(url: str) -> bool:
        probes.append(url)
        return True

    token = InstanceApiToken(tmp_path / "instance")
    token.ensure()
    state = _ServerState(
        remote_listener=TailscaleFunnelController(
            target=TailscaleFunnelTarget(port=8765),
            command_runner=command_runner,
            origin_probe=origin_probe,
        ),
        remote_login=_ReadyLogin(),
    )
    service = BackendSurfaceService(
        server_state=state,
        client_installed=_client_installed,
        setup_remote_access_action=_completed,
        diagnostics_reader=DashboardRuntimeDiagnosticsView,
        account_usage_reader=_account_usage_view,
        pairing=token,
    )
    result = await service.dashboard_enable_remote_access(
        _mutation_context(), local_url="http://127.0.0.1:8765/dashboard/ui"
    )
    access = result.unwrap()
    assert access.phase is DashboardRemoteAccessPhase.ENABLED
    assert access.remote_url == f"https://{host}:8443/dashboard/ui"
    assert access.pairing is not None
    qr = urlsplit(access.pairing.dashboard_url)
    assert (qr.scheme, qr.netloc, qr.path) == ("https", f"{host}:8443", "/dashboard/ui")
    pairing = token.current_pairing()
    assert pairing is not None
    assert qr.fragment == f"code={pairing[0]}"
    probes_after_enable = list(probes)
    for _ in range(3):
        section = await service.dashboard_section(
            _call_context(),
            local_url="http://127.0.0.1:8765/dashboard/ui",
            surface_kind=ProductSurfaceKind.WEB_BROWSER,
        )
        assert section.unwrap().access.pairing is not None
    assert probes == probes_after_enable
    assert probes
    assert set(probes) == {f"https://{host}:8443"}
    assert web[f"{host}:443"] == {"Handlers": {"/": {"Proxy": "http://127.0.0.1:8420"}}}


@pytest.mark.anyio
async def test_dashboard_names_8443_occupant_and_refuses_takeover() -> None:
    host = "phone.example.ts.net"
    occupant = "http://127.0.0.1:9999"

    async def command_runner(argv: tuple[str, ...]) -> tuple[int, str, str]:
        assert argv == ("tailscale", "funnel", "status", "--json")
        return (
            0,
            json.dumps(
                {"Web": {f"{host}:8443": {"Handlers": {"/": {"Proxy": occupant}}}}}
            ),
            "",
        )

    state = _ServerState(
        remote_listener=TailscaleFunnelController(
            target=TailscaleFunnelTarget(port=8765),
            command_runner=command_runner,
            origin_probe=_ready_origin,
        ),
        remote_login=_ReadyLogin(),
    )
    service = BackendSurfaceService(
        server_state=state,
        client_installed=_client_installed,
        setup_remote_access_action=_completed,
        diagnostics_reader=DashboardRuntimeDiagnosticsView,
        account_usage_reader=_account_usage_view,
    )
    result = await service.dashboard_section(
        _call_context(),
        local_url="http://127.0.0.1:8765/dashboard/ui",
        surface_kind=ProductSurfaceKind.DESKTOP_APP,
    )
    access = result.unwrap().access
    assert access.phase is DashboardRemoteAccessPhase.CONFLICT
    assert access.reason.kind is RemoteAccessReasonKind.FUNNEL_PORT_CONFLICT
    assert access.reason.detail == f"HTTPS port 8443: {occupant}"
    assert access.mapping == "closed"
    assert access.remote_url is None
    assert access.pairing is None
    for action in (
        service.dashboard_enable_remote_access,
        service.dashboard_disable_remote_access,
    ):
        refused = await action(
            _mutation_context(), local_url="http://127.0.0.1:8765/dashboard/ui"
        )
        assert refused.unwrap().phase is DashboardRemoteAccessPhase.CONFLICT
        assert refused.unwrap().reason == access.reason
