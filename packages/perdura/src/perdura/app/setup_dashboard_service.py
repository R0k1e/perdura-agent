from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Protocol

from perdura.abi.plugin.gateway import (
    IMSetupContract,
    IMSetupSessionStartRequest,
    IMSetupSessionStatus,
)
from perdura.abi.plugin.im_presence import IMConnectionPresence
from perdura.abi.plugin.im_profile import IMProfileUpsertRequest
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundaryError,
    BoundaryProblem,
    ConflictBoundaryError,
    MutationCallContext,
    ValidationBoundaryError,
    boundary_result,
)
from perdura.app.messaging_credential_admission import VerifiedMessagingProfile
from perdura.app.operator_im_setup import OperatorIMSetupAdmission
from perdura.contracts.dashboard.plugins import IMSetupRequest, IMTestResponse
from perdura.contracts.dashboard.setup import (
    DashboardSetupConfigView,
    DashboardSetupStatusView,
    ProviderTestRequest,
    ProviderTestResponse,
    SetupCompletionRequest,
    SetupCompletionView,
    SetupConfigPatch,
    SetupConfigView,
    dashboard_setup_config_view,
)
from perdura.kernel.instance.setup import SetupConfigurationChanged
from perdura.primitive.identities import OperationId
from pydantic import BaseModel, ConfigDict, Field
from returns.result import Failure, Result, Success


class IMProfileSnapshot(BaseModel):
    """Persisted IM profile state exposed by the setup application port."""

    model_config = ConfigDict(frozen=True)

    owner: IMProfileOwner

    platform: str
    name: str
    enabled: bool
    configured: bool
    fields: dict[str, str] = Field(default_factory=dict)
    secret_refs: dict[str, str] = Field(default_factory=dict)


class IMPresenceSource(Protocol):
    def presence(self) -> tuple[IMConnectionPresence, ...]: ...


class SetupDashboardPort(Protocol):
    def status(self) -> DashboardSetupStatusView: ...

    def read_config(self) -> SetupConfigView: ...

    def im_profiles(self) -> tuple[IMProfileSnapshot, ...]: ...

    def im_contracts(self) -> tuple[IMSetupContract, ...]: ...

    def im_presence(self) -> tuple[IMConnectionPresence, ...]: ...

    async def upsert_im_profile(
        self,
        request: IMProfileUpsertRequest,
        *,
        lifecycle_operation_id: OperationId | None = None,
        session_id: str | None = None,
        continuation_deadline_at: float | None = None,
        authenticated_profile: VerifiedMessagingProfile | None = None,
        operator_admission: OperatorIMSetupAdmission | None = None,
    ) -> IMProfileSnapshot: ...

    async def start_gateway_session(
        self,
        request: IMSetupSessionStartRequest,
        *,
        operator_call: MutationCallContext | None = None,
    ) -> IMSetupSessionStatus: ...

    async def refresh_gateway_session(
        self, session_id: str, *, operator_call: MutationCallContext | None = None
    ) -> IMSetupSessionStatus: ...

    def get_gateway_session(self, session_id: str) -> IMSetupSessionStatus: ...

    def cancel_gateway_session(self, session_id: str) -> IMSetupSessionStatus: ...

    def watch_gateway_session(
        self, session_id: str
    ) -> AsyncIterator[IMSetupSessionStatus]: ...

    async def apply_config(self, patch: SetupConfigPatch) -> SetupConfigView: ...

    async def complete(
        self, request: SetupCompletionRequest
    ) -> SetupCompletionView: ...

    async def test_im(self, request: IMSetupRequest) -> IMTestResponse: ...

    async def test_provider(
        self, request: ProviderTestRequest
    ) -> ProviderTestResponse: ...


class SetupApplicationServicePort(Protocol):
    async def dashboard_status(
        self, context: BoundaryCallContext
    ) -> Result[DashboardSetupStatusView, BoundaryError]: ...

    async def dashboard_config(
        self, context: BoundaryCallContext
    ) -> Result[DashboardSetupConfigView, BoundaryError]: ...

    async def dashboard_write_config(
        self, context: MutationCallContext, patch: SetupConfigPatch
    ) -> Result[DashboardSetupConfigView, BoundaryError]: ...

    async def dashboard_complete_setup(
        self, context: MutationCallContext, request: SetupCompletionRequest
    ) -> Result[SetupCompletionView, BoundaryError]: ...

    async def dashboard_test_provider(
        self, context: MutationCallContext, request: ProviderTestRequest
    ) -> Result[ProviderTestResponse, BoundaryError]: ...


class SetupApplicationService:
    """Single dashboard boundary over the setup mechanism port."""

    def __init__(self, setup: SetupDashboardPort) -> None:
        self._setup = setup

    async def dashboard_status(
        self, context: BoundaryCallContext
    ) -> Result[DashboardSetupStatusView, BoundaryError]:
        del context

        async def operation() -> DashboardSetupStatusView:
            return self._setup.status()

        return await boundary_result(operation)

    async def dashboard_config(
        self, context: BoundaryCallContext
    ) -> Result[DashboardSetupConfigView, BoundaryError]:
        del context

        async def operation() -> DashboardSetupConfigView:
            return dashboard_setup_config_view(self._setup.read_config())

        return await boundary_result(operation)

    async def dashboard_write_config(
        self,
        context: MutationCallContext,
        patch: SetupConfigPatch,
    ) -> Result[DashboardSetupConfigView, BoundaryError]:
        del context
        try:
            config = await self._setup.apply_config(patch)
        except ValueError as error:
            return Failure(
                ValidationBoundaryError(problem=BoundaryProblem(message=str(error)))
            )

        async def operation() -> DashboardSetupConfigView:
            return dashboard_setup_config_view(config)

        return await boundary_result(operation)

    async def dashboard_complete_setup(
        self,
        context: MutationCallContext,
        request: SetupCompletionRequest,
    ) -> Result[SetupCompletionView, BoundaryError]:
        del context
        try:
            result = await self._setup.complete(request)
        except SetupConfigurationChanged:
            return Failure(
                ConflictBoundaryError(
                    problem=BoundaryProblem(
                        message="The default model configuration changed during verification. Retry setup completion."
                    )
                )
            )
        except ValueError as error:
            return Failure(
                ValidationBoundaryError(problem=BoundaryProblem(message=str(error)))
            )
        return Success(result)

    async def dashboard_test_provider(
        self,
        context: MutationCallContext,
        request: ProviderTestRequest,
    ) -> Result[ProviderTestResponse, BoundaryError]:
        del context
        return await boundary_result(lambda: self._setup.test_provider(request))


__all__ = [
    "SetupApplicationService",
    "SetupApplicationServicePort",
    "SetupDashboardPort",
]
