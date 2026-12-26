"""Plugin gateway application authority."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import TYPE_CHECKING

from perdura.abi.plugin.gateway import (
    IMSetupContract,
    IMSetupSessionStartRequest,
    IMSetupSessionStatus,
    gateway_profile_id,
    im_profile_status,
)
from perdura.abi.plugin.gateway_profile_generation import GatewayProfileFailureKind
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundaryError,
    BoundaryProblem,
    MutationCallContext,
    NotFoundBoundaryError,
    ValidationBoundaryError,
    boundary_result,
)
from perdura.app.plugin.catalog import PluginCatalogRuntime, _require_package
from perdura.app.plugin_host.registry_contracts import PluginNotFoundError
from perdura.app.setup_dashboard_service import IMProfileSnapshot
from perdura.contracts.dashboard.plugins import (
    DashboardIMConnectionView,
    DashboardIMPresenceView,
    DashboardIMSetupSessionStatusView,
    DashboardIMTestResultView,
    IMSetupRequest,
    dashboard_im_presence_view,
    dashboard_im_setup_session_status_view,
    dashboard_im_test_result_view,
)
from returns.result import Failure, Result

if TYPE_CHECKING:
    from perdura.app.plugin.use_cases import PluginUseCases


async def _gateway_session_view_result(
    status: IMSetupSessionStatus,
) -> Result[DashboardIMSetupSessionStatusView, BoundaryError]:
    async def operation() -> DashboardIMSetupSessionStatusView:
        return dashboard_im_setup_session_status_view(status)

    return await boundary_result(operation)


async def dashboard_im_connections(
    self: PluginUseCases,
    context: BoundaryCallContext,
    runtime: PluginCatalogRuntime,
) -> Result[tuple[DashboardIMConnectionView, ...], BoundaryError]:
    del context

    async def operation() -> tuple[DashboardIMConnectionView, ...]:
        return self.im_connections(runtime)

    return await boundary_result(operation)


async def dashboard_im_presence(
    self: PluginUseCases,
    context: BoundaryCallContext,
) -> Result[tuple[DashboardIMPresenceView, ...], BoundaryError]:
    del context

    async def operation() -> tuple[DashboardIMPresenceView, ...]:
        return tuple(
            dashboard_im_presence_view(presence)
            for presence in self._setup.im_presence()
        )

    return await boundary_result(operation)


async def dashboard_im_contract(
    self: PluginUseCases,
    context: BoundaryCallContext,
    plugin_name: str,
) -> Result[IMSetupContract, BoundaryError]:
    del context

    async def operation() -> IMSetupContract:
        return self.im_contract(plugin_name)

    return await boundary_result(operation)


async def dashboard_start_im_session(
    self: PluginUseCases,
    context: MutationCallContext,
    plugin_name: str,
    request: IMSetupSessionStartRequest,
) -> Result[DashboardIMSetupSessionStatusView, BoundaryError]:
    try:
        _require_gateway_request_plugin(self, plugin_name, request.platform)
    except ValueError as error:
        return Failure(
            ValidationBoundaryError(problem=BoundaryProblem(message=str(error)))
        )

    async def operation() -> DashboardIMSetupSessionStatusView:
        status = await self._setup.start_gateway_session(request, operator_call=context)
        return dashboard_im_setup_session_status_view(status)

    return await boundary_result(operation)


async def dashboard_im_session(
    self: PluginUseCases,
    context: BoundaryCallContext,
    plugin_name: str,
    session_id: str,
) -> Result[DashboardIMSetupSessionStatusView, BoundaryError]:
    del context
    try:
        status = self._setup.get_gateway_session(session_id)
        _require_gateway_request_plugin(self, plugin_name, status.platform)
    except ValueError as error:
        return Failure(
            NotFoundBoundaryError(problem=BoundaryProblem(message=str(error)))
        )
    return await _gateway_session_view_result(status)


async def dashboard_refresh_im_session(
    self: PluginUseCases,
    context: MutationCallContext,
    plugin_name: str,
    session_id: str,
) -> Result[DashboardIMSetupSessionStatusView, BoundaryError]:
    try:
        current = self._setup.get_gateway_session(session_id)
        _require_gateway_request_plugin(self, plugin_name, current.platform)
        status = await self._setup.refresh_gateway_session(
            session_id, operator_call=context
        )
    except ValueError as error:
        return Failure(
            NotFoundBoundaryError(problem=BoundaryProblem(message=str(error)))
        )
    return await _gateway_session_view_result(status)


async def dashboard_watch_im_session(
    self: PluginUseCases,
    context: BoundaryCallContext,
    plugin_name: str,
    session_id: str,
) -> Result[AsyncIterator[DashboardIMSetupSessionStatusView], BoundaryError]:
    del context
    try:
        status = self._setup.get_gateway_session(session_id)
        _require_gateway_request_plugin(self, plugin_name, status.platform)
    except ValueError as error:
        return Failure(
            NotFoundBoundaryError(problem=BoundaryProblem(message=str(error)))
        )

    async def events() -> AsyncIterator[DashboardIMSetupSessionStatusView]:
        async for status in self._setup.watch_gateway_session(session_id):
            yield dashboard_im_setup_session_status_view(status)

    async def operation() -> AsyncIterator[DashboardIMSetupSessionStatusView]:
        return events()

    return await boundary_result(operation)


async def dashboard_test_im(
    self: PluginUseCases,
    context: MutationCallContext,
    plugin_name: str,
    request: IMSetupRequest,
) -> Result[DashboardIMTestResultView, BoundaryError]:
    del context
    try:
        _require_gateway_request_plugin(self, plugin_name, request.platform)
    except ValueError as error:
        return Failure(
            ValidationBoundaryError(problem=BoundaryProblem(message=str(error)))
        )

    async def operation() -> DashboardIMTestResultView:
        response = await self._setup.test_im(request)
        return dashboard_im_test_result_view(response)

    return await boundary_result(operation)


def _require_gateway_request_plugin(
    self: PluginUseCases,
    plugin_name: str,
    platform: str,
) -> None:
    _require_package(self, plugin_name)
    if platform != plugin_name:
        raise ValueError(
            "Plugin Gateway request crossed its route owner; "
            f"plugin_name={plugin_name!r} platform={platform!r}"
        )


def im_connections(
    self: PluginUseCases, runtime: PluginCatalogRuntime
) -> tuple[DashboardIMConnectionView, ...]:
    return tuple(
        self.gateway_connection_view(runtime, profile)
        for profile in self._setup.im_profiles()
    )


def gateway_connection_view(
    runtime: PluginCatalogRuntime, profile: IMProfileSnapshot
) -> DashboardIMConnectionView:
    profile_id = gateway_profile_id(profile.owner, profile.platform, profile.name)
    failure = runtime.state.gateways.runtime_failure(profile_id)
    ready_runtime = runtime.state.gateways.ready_runtime(profile_id)
    status = im_profile_status(
        failed=failure is not None,
        runtime_ready=ready_runtime is not None,
        configured=profile.configured,
    )
    if failure is not None:
        guide = (
            f"Install the {profile.platform} plugin dependencies from the Plugin "
            f"page or with `perdura plugin-deps install {profile.platform}`, "
            "then restart the Host."
            if failure.kind is GatewayProfileFailureKind.MISSING_DEPENDENCY
            else "Reconnect this profile after correcting the reported cause."
        )
        return DashboardIMConnectionView(
            connection_id=profile_id,
            platform=profile.platform,
            name=profile.name,
            enabled=profile.enabled,
            source=f"{profile.owner.scope.value}.message",
            status=status,
            generation_id=str(failure.generation_id),
            failure_stage=failure.stage.value,
            last_error_type=failure.error_type,
            last_error=failure.error_message,
            guide=guide,
            expires_at="",
        )
    return DashboardIMConnectionView(
        connection_id=profile_id,
        platform=profile.platform,
        name=profile.name,
        enabled=profile.enabled,
        source=f"{profile.owner.scope.value}.message",
        status=status,
        generation_id="" if ready_runtime is None else str(ready_runtime.generation_id),
        failure_stage="",
        last_error_type="",
        last_error="",
        guide="",
        expires_at="",
    )


def im_contract(self: PluginUseCases, plugin_name: str):
    _require_package(self, plugin_name)
    contract = next(
        (item for item in self._setup.im_contracts() if item.platform == plugin_name),
        None,
    )
    if contract is None:
        raise PluginNotFoundError(f"Gateway contract not found: {plugin_name}")
    return contract
