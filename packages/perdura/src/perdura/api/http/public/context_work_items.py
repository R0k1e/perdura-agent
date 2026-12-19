"""Public delegation of a task to a Context, and the read of its WorkItem."""

from fastapi import APIRouter, Request
from perdura.api.http.boundary import invoke_application, request_call_context
from perdura.api.http.deps import ApplicationServicesDep, PublicMutationContextDep
from perdura.api.http.response_docs import APPLICATION_PROBLEM_RESPONSES
from perdura.app.application_boundary import BoundarySourcePlane
from perdura.contracts.public.work_items import (
    WorkItemDelegated,
    WorkItemDelegateRequest,
    WorkItemResultView,
)
from perdura.primitive.identities import ContextId, WorkItemId

router = APIRouter(
    prefix="/api/v1", tags=["work_items"], responses=APPLICATION_PROBLEM_RESPONSES
)


@router.post(
    "/contexts/{context_id}/work-items",
    response_model=WorkItemDelegated,
    operation_id="work_items.delegate",
)
async def delegate_work_item(
    request: Request,
    context_id: str,
    body: WorkItemDelegateRequest,
    services: ApplicationServicesDep,
    call: PublicMutationContextDep,
) -> WorkItemDelegated:
    return await invoke_application(
        request, services.work_items.delegate(call, ContextId(context_id), body)
    )


@router.get(
    "/contexts/{context_id}/work-items/{work_item_id}",
    response_model=WorkItemResultView,
    operation_id="work_items.get",
)
async def get_work_item(
    request: Request,
    context_id: str,
    work_item_id: str,
    services: ApplicationServicesDep,
    wait: bool = False,
) -> WorkItemResultView:
    return await invoke_application(
        request,
        services.work_items.get(
            request_call_context(request, source_plane=BoundarySourcePlane.PUBLIC),
            ContextId(context_id),
            WorkItemId(work_item_id),
            wait=wait,
        ),
    )
