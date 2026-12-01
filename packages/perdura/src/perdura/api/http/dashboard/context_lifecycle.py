"""Dashboard operator lifecycle reads and close requests for exact Contexts."""

from fastapi import APIRouter, Request
from perdura.abi.context import ContextControlAction
from perdura.api.http.boundary import invoke_application, request_call_context
from perdura.api.http.deps import ApplicationServicesDep, DashboardMutationContextDep
from perdura.api.http.response_docs import APPLICATION_PROBLEM_RESPONSES
from perdura.app.application_boundary import BoundarySourcePlane
from perdura.contracts.dashboard.context_control import (
    DashboardContextControlRequest,
    DashboardContextSchedulingView,
)
from perdura.contracts.dashboard.context_goal import DashboardContextGoalResult
from perdura.primitive.identities import ContextId

router = APIRouter(
    prefix="/ui-api/v1", tags=["contexts"], responses=APPLICATION_PROBLEM_RESPONSES
)


@router.get(
    "/contexts/{context_id}/result",
    response_model=DashboardContextGoalResult,
    operation_id="dashboard.context.result",
)
async def goal_result(
    request: Request, context_id: str, services: ApplicationServicesDep
) -> DashboardContextGoalResult:
    reading = await invoke_application(
        request,
        services.context_completion.goal_result(
            request_call_context(request, source_plane=BoundarySourcePlane.DASHBOARD),
            ContextId(context_id),
        ),
    )
    return DashboardContextGoalResult.model_validate(reading, from_attributes=True)


@router.get(
    "/contexts/{context_id}/state",
    response_model=DashboardContextSchedulingView,
    operation_id="dashboard.context.state",
)
async def scheduling(
    request: Request, context_id: str, services: ApplicationServicesDep
) -> DashboardContextSchedulingView:
    reading = await invoke_application(
        request,
        services.contexts.scheduling(
            request_call_context(request, source_plane=BoundarySourcePlane.DASHBOARD),
            ContextId(context_id),
        ),
    )
    return DashboardContextSchedulingView.model_validate(reading, from_attributes=True)


@router.post(
    "/contexts/{context_id}:pause",
    response_model=DashboardContextSchedulingView,
    operation_id="dashboard.context.pause",
)
async def pause_context(
    request: Request,
    context_id: str,
    body: DashboardContextControlRequest,
    services: ApplicationServicesDep,
    call: DashboardMutationContextDep,
) -> DashboardContextSchedulingView:
    reading = await invoke_application(
        request,
        services.contexts.control(
            call,
            ContextId(context_id),
            action=ContextControlAction.PAUSE,
            expected_revision=body.expected_revision,
        ),
    )
    return DashboardContextSchedulingView.model_validate(reading, from_attributes=True)


@router.post(
    "/contexts/{context_id}:resume",
    response_model=DashboardContextSchedulingView,
    operation_id="dashboard.context.resume",
)
async def resume_context(
    request: Request,
    context_id: str,
    body: DashboardContextControlRequest,
    services: ApplicationServicesDep,
    call: DashboardMutationContextDep,
) -> DashboardContextSchedulingView:
    reading = await invoke_application(
        request,
        services.contexts.control(
            call,
            ContextId(context_id),
            action=ContextControlAction.RESUME,
            expected_revision=body.expected_revision,
        ),
    )
    return DashboardContextSchedulingView.model_validate(reading, from_attributes=True)


@router.post(
    "/contexts/{context_id}:cancel",
    response_model=DashboardContextSchedulingView,
    operation_id="dashboard.context.cancel",
)
async def cancel_context(
    request: Request,
    context_id: str,
    body: DashboardContextControlRequest,
    services: ApplicationServicesDep,
    call: DashboardMutationContextDep,
) -> DashboardContextSchedulingView:
    reading = await invoke_application(
        request,
        services.contexts.control(
            call,
            ContextId(context_id),
            action=ContextControlAction.CANCEL,
            expected_revision=body.expected_revision,
        ),
    )
    return DashboardContextSchedulingView.model_validate(reading, from_attributes=True)


@router.post(
    "/contexts/{context_id}:retry",
    response_model=DashboardContextSchedulingView,
    operation_id="dashboard.context.retry",
)
async def retry_context(
    request: Request,
    context_id: str,
    body: DashboardContextControlRequest,
    services: ApplicationServicesDep,
    call: DashboardMutationContextDep,
) -> DashboardContextSchedulingView:
    reading = await invoke_application(
        request,
        services.contexts.control(
            call,
            ContextId(context_id),
            action=ContextControlAction.RETRY,
            expected_revision=body.expected_revision,
        ),
    )
    return DashboardContextSchedulingView.model_validate(reading, from_attributes=True)
