"""Public operator lifecycle reads and close requests for exact Contexts."""

from fastapi import APIRouter, Request
from perdura.abi.context import ContextControlAction
from perdura.api.http.boundary import invoke_application, request_call_context
from perdura.api.http.deps import ApplicationServicesDep, PublicMutationContextDep
from perdura.api.http.response_docs import APPLICATION_PROBLEM_RESPONSES
from perdura.app.application_boundary import BoundarySourcePlane
from perdura.contracts.public.context_completion import ContextCompletionReport
from perdura.contracts.public.context_control import (
    PublicContextControlRequest,
    PublicContextSchedulingView,
)
from perdura.contracts.public.context_creation import (
    ContextCreated,
    ContextCreateRequest,
)
from perdura.contracts.public.context_goal import ContextGoalResult
from perdura.contracts.public.context_list import (
    PublicContextListItem,
    PublicContextListView,
)
from perdura.contracts.public.context_metadata import (
    ContextMetadataPatchRequest,
    ContextMetadataView,
)
from perdura.primitive.identities import ContextId

router = APIRouter(
    prefix="/api/v1", tags=["contexts"], responses=APPLICATION_PROBLEM_RESPONSES
)


@router.post("/contexts", response_model=ContextCreated, operation_id="contexts.create")
async def create_context(
    request: Request,
    body: ContextCreateRequest,
    services: ApplicationServicesDep,
    call: PublicMutationContextDep,
) -> ContextCreated:
    return await invoke_application(
        request, services.context_creation.create(call, body)
    )


@router.get(
    "/contexts", response_model=PublicContextListView, operation_id="contexts.list"
)
async def list_contexts(
    request: Request, services: ApplicationServicesDep
) -> PublicContextListView:
    reading = await invoke_application(
        request,
        services.context_lifecycle.list_contexts(
            request_call_context(request, source_plane=BoundarySourcePlane.PUBLIC)
        ),
    )
    return PublicContextListView(
        items=tuple(
            PublicContextListItem.model_validate(item, from_attributes=True)
            for item in reading.items
        )
    )


@router.get(
    "/contexts/{context_id}/completion",
    response_model=ContextCompletionReport,
    operation_id="contexts.completion",
)
async def context_completion(
    request: Request,
    context_id: str,
    services: ApplicationServicesDep,
    wait_for_result: bool = False,
) -> ContextCompletionReport:
    return await invoke_application(
        request,
        services.context_completion.observe(
            request_call_context(request, source_plane=BoundarySourcePlane.PUBLIC),
            ContextId(context_id),
            wait_for_result=wait_for_result,
        ),
    )


@router.get(
    "/contexts/{context_id}/result",
    response_model=ContextGoalResult,
    operation_id="contexts.result",
)
async def goal_result(
    request: Request,
    context_id: str,
    services: ApplicationServicesDep,
    wait_for_result: bool = False,
) -> ContextGoalResult:
    reading = await invoke_application(
        request,
        services.context_completion.goal_result(
            request_call_context(request, source_plane=BoundarySourcePlane.PUBLIC),
            ContextId(context_id),
            wait_for_result=wait_for_result,
        ),
    )

    return ContextGoalResult.model_validate(reading, from_attributes=True)


@router.patch(
    "/contexts/{context_id}",
    response_model=ContextMetadataView,
    operation_id="contexts.patch_metadata",
)
async def patch_context_metadata(
    request: Request,
    context_id: str,
    body: ContextMetadataPatchRequest,
    services: ApplicationServicesDep,
    call: PublicMutationContextDep,
) -> ContextMetadataView:
    reading = await invoke_application(
        request, services.contexts.patch_metadata(call, ContextId(context_id), body)
    )
    return ContextMetadataView.model_validate(reading, from_attributes=True)


@router.get(
    "/contexts/{context_id}/state",
    response_model=PublicContextSchedulingView,
    operation_id="contexts.state",
)
async def scheduling(
    request: Request, context_id: str, services: ApplicationServicesDep
) -> PublicContextSchedulingView:
    reading = await invoke_application(
        request,
        services.contexts.scheduling(
            request_call_context(request, source_plane=BoundarySourcePlane.PUBLIC),
            ContextId(context_id),
        ),
    )
    return PublicContextSchedulingView.model_validate(reading, from_attributes=True)


@router.post(
    "/contexts/{context_id}:pause",
    response_model=PublicContextSchedulingView,
    operation_id="contexts.pause",
)
async def pause_context(
    request: Request,
    context_id: str,
    body: PublicContextControlRequest,
    services: ApplicationServicesDep,
    call: PublicMutationContextDep,
) -> PublicContextSchedulingView:
    reading = await invoke_application(
        request,
        services.contexts.control(
            call,
            ContextId(context_id),
            action=ContextControlAction.PAUSE,
            expected_revision=body.expected_revision,
        ),
    )
    return PublicContextSchedulingView.model_validate(reading, from_attributes=True)


@router.post(
    "/contexts/{context_id}:resume",
    response_model=PublicContextSchedulingView,
    operation_id="contexts.resume",
)
async def resume_context(
    request: Request,
    context_id: str,
    body: PublicContextControlRequest,
    services: ApplicationServicesDep,
    call: PublicMutationContextDep,
) -> PublicContextSchedulingView:
    reading = await invoke_application(
        request,
        services.contexts.control(
            call,
            ContextId(context_id),
            action=ContextControlAction.RESUME,
            expected_revision=body.expected_revision,
        ),
    )
    return PublicContextSchedulingView.model_validate(reading, from_attributes=True)


@router.post(
    "/contexts/{context_id}:cancel",
    response_model=PublicContextSchedulingView,
    operation_id="contexts.cancel",
)
async def cancel_context(
    request: Request,
    context_id: str,
    body: PublicContextControlRequest,
    services: ApplicationServicesDep,
    call: PublicMutationContextDep,
) -> PublicContextSchedulingView:
    reading = await invoke_application(
        request,
        services.contexts.control(
            call,
            ContextId(context_id),
            action=ContextControlAction.CANCEL,
            expected_revision=body.expected_revision,
        ),
    )
    return PublicContextSchedulingView.model_validate(reading, from_attributes=True)
