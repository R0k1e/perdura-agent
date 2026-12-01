from __future__ import annotations

from collections.abc import AsyncIterator

import pytest
from perdura.abi.plugin.gateway import (
    IMSetupContract,
    IMSetupSessionStartRequest,
    IMSetupSessionStatus,
)
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundarySourcePlane,
    BoundaryTraceContext,
    MutationCallContext,
)
from perdura.app.setup_dashboard_service import (
    IMProfileSnapshot,
    IMProfileUpsertRequest,
    SetupApplicationService,
    SetupDashboardPort,
)
from perdura.contracts.dashboard.plugins import IMSetupRequest, IMTestResponse
from perdura.contracts.dashboard.setup import (
    DashboardSetupStatusView,
    ProviderTestRequest,
    ProviderTestResponse,
    SetupCompletionRequest,
    SetupCompletionView,
    SetupConfigPatch,
    SetupConfigView,
)
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import OperationId, RequestId


class _AsyncSetupService:
    def __init__(self) -> None:
        self.applied: SetupConfigPatch | None = None
        self.completion_calls = 0

    def status(self) -> DashboardSetupStatusView:
        raise NotImplementedError

    def read_config(self) -> SetupConfigView:
        raise NotImplementedError

    def im_profiles(self) -> tuple[IMProfileSnapshot, ...]:
        return ()

    def im_contracts(self) -> tuple[IMSetupContract, ...]:
        raise NotImplementedError

    async def upsert_im_profile(
        self,
        request: IMProfileUpsertRequest,
        *,
        lifecycle_operation_id: OperationId | None = None,
        session_id: str | None = None,
        continuation_deadline_at: float | None = None,
    ) -> IMProfileSnapshot:
        del request, lifecycle_operation_id, session_id, continuation_deadline_at
        raise NotImplementedError

    async def start_gateway_session(
        self,
        request: IMSetupSessionStartRequest,
    ) -> IMSetupSessionStatus:
        raise NotImplementedError

    async def refresh_gateway_session(
        self,
        session_id: str,
    ) -> IMSetupSessionStatus:
        raise NotImplementedError

    def get_gateway_session(self, session_id: str) -> IMSetupSessionStatus:
        raise NotImplementedError

    def cancel_gateway_session(self, session_id: str) -> IMSetupSessionStatus:
        raise NotImplementedError

    def watch_gateway_session(
        self,
        session_id: str,
    ) -> AsyncIterator[IMSetupSessionStatus]:
        raise NotImplementedError

    async def apply_config(self, patch: SetupConfigPatch) -> SetupConfigView:
        self.applied = patch
        return SetupConfigView()

    async def complete(self, request: SetupCompletionRequest) -> SetupCompletionView:
        self.completion_calls += 1
        return SetupCompletionView(
            completed=True,
            phase="complete",
            message="The saved default model passed its inference check.",
        )

    async def test_im(
        self,
        request: IMSetupRequest,
    ) -> IMTestResponse:
        raise NotImplementedError

    async def test_provider(
        self,
        request: ProviderTestRequest,
    ) -> ProviderTestResponse:
        raise NotImplementedError


def test_setup_dashboard_port_is_the_single_public_setup_boundary() -> None:
    service: SetupDashboardPort = _AsyncSetupService()

    assert isinstance(service, _AsyncSetupService)


@pytest.mark.asyncio
async def test_write_setup_config_awaits_the_actor_backed_mutation() -> None:
    service = _AsyncSetupService()

    result = (
        await SetupApplicationService(service).dashboard_write_config(
            MutationCallContext(
                call=BoundaryCallContext(
                    request_id=RequestId("setup-test"),
                    principal_id=None,
                    capabilities=frozenset(),
                    source_plane=BoundarySourcePlane.DASHBOARD,
                    trace_context=BoundaryTraceContext(),
                ),
                idempotency_key=IdempotencyKey("setup-write"),
            ),
            SetupConfigPatch(),
        )
    ).unwrap()

    assert service.applied == SetupConfigPatch()
    assert result.model_dump(mode="json") == {"models": None}


@pytest.mark.asyncio
async def test_completion_returns_the_setup_result_without_creating_a_job() -> None:
    service = _AsyncSetupService()
    result = (
        await SetupApplicationService(service).dashboard_complete_setup(
            MutationCallContext(
                call=BoundaryCallContext(
                    request_id=RequestId("setup-complete"),
                    principal_id=None,
                    capabilities=frozenset(),
                    source_plane=BoundarySourcePlane.DASHBOARD,
                    trace_context=BoundaryTraceContext(),
                ),
                idempotency_key=IdempotencyKey("setup-complete"),
            ),
            SetupCompletionRequest(),
        )
    ).unwrap()

    assert result.completed is True
    assert service.completion_calls == 1
