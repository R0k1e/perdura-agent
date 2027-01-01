"""Context failures retain their native meaning at the shared application boundary."""

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from helpers.workspace_folders import workspace_folder_policy
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundarySourcePlane,
    BoundaryTraceContext,
    boundary_error_from_exception,
)
from perdura.app.context_actor_access import (
    ContextAccessDenied,
    ContextNotFoundError,
    ContextRuntimeUnavailableError,
)
from perdura.app.context_dashboard_queries import ContextDashboardQueries
from perdura.app.context_provisioning import ContextProvisioningService
from perdura.app.context_settings_use_cases import ContextSettingsRuntime
from perdura.app.context_use_cases import ContextUseCases
from perdura.contracts.public.problem import RemoteProblemKind
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.primitive.identities import ContextId, PrincipalId, RequestId


@pytest.mark.parametrize(
    ("error", "kind"),
    [
        (ContextAccessDenied("Denied"), RemoteProblemKind.FORBIDDEN),
        (ContextNotFoundError(ContextId("missing")), RemoteProblemKind.NOT_FOUND),
        (
            ContextRuntimeUnavailableError(ContextId("offline")),
            RemoteProblemKind.UNAVAILABLE,
        ),
        (ContextCommandRefused("Stale revision"), RemoteProblemKind.CONFLICT),
        (ValueError("Invalid argument"), RemoteProblemKind.VALIDATION),
    ],
)
def test_context_failures_are_not_generic_internal_errors(
    error: Exception, kind: RemoteProblemKind
) -> None:
    assert boundary_error_from_exception(error).kind is kind


def _call(principal: PrincipalId | None) -> BoundaryCallContext:
    return BoundaryCallContext(
        request_id=RequestId("request"),
        principal_id=principal,
        capabilities=frozenset(),
        source_plane=BoundarySourcePlane.DASHBOARD,
        trace_context=BoundaryTraceContext(),
    )


@pytest.mark.asyncio
async def test_missing_identity_refuses_before_querying_contexts() -> None:
    queries = MagicMock(spec=ContextDashboardQueries)
    service = ContextUseCases(
        queries,
        runtime=MagicMock(spec=ContextSettingsRuntime),
        provisioning=MagicMock(spec=ContextProvisioningService),
        folders=workspace_folder_policy(Path("/nonexistent-perdura-instance")),
    )
    result = await service.read(_call(None), service.queries.directory)
    assert result.failure().kind is RemoteProblemKind.UNAUTHENTICATED


@pytest.mark.asyncio
async def test_query_receives_authenticated_principal_and_retains_access_failure() -> (
    None
):
    queries = MagicMock(spec=ContextDashboardQueries)
    queries.detail = AsyncMock(side_effect=ContextAccessDenied("No source access"))
    service = ContextUseCases(
        queries,
        runtime=MagicMock(spec=ContextSettingsRuntime),
        provisioning=MagicMock(spec=ContextProvisioningService),
        folders=workspace_folder_policy(Path("/nonexistent-perdura-instance")),
    )
    principal = PrincipalId("user:reader")
    owner = ContextId("research")
    call = _call(principal)
    result = await service.read(call, service.queries.detail, owner)
    assert result.failure().kind is RemoteProblemKind.FORBIDDEN
