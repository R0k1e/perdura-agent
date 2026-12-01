"""Native operator history on the Dashboard plane."""

from fastapi import APIRouter, Query, Request
from perdura.abi.notice.message_history import MessageHistoryPage
from perdura.api.http.boundary import invoke_application, request_call_context
from perdura.api.http.deps import ApplicationServicesDep
from perdura.api.http.response_docs import APPLICATION_PROBLEM_RESPONSES
from perdura.app.application_boundary import BoundarySourcePlane
from perdura.app.message_history import MAX_HISTORY_PAGE_SIZE
from perdura.primitive.identities import ContextId, LogPosition

router = APIRouter(prefix="/ui-api/v1", responses=APPLICATION_PROBLEM_RESPONSES)


@router.get(
    "/contexts/{context_id}/history/messages",
    response_model=MessageHistoryPage,
    operation_id="dashboard.context_message_history",
)
async def context_history(
    request: Request,
    context_id: str,
    services: ApplicationServicesDep,
    after_position: int = Query(default=0, ge=0),
    limit: int = Query(default=50, ge=1, le=MAX_HISTORY_PAGE_SIZE),
) -> MessageHistoryPage:
    call = request_call_context(request, source_plane=BoundarySourcePlane.DASHBOARD)
    return await invoke_application(
        request,
        services.history.context(
            call, ContextId(context_id), after=LogPosition(after_position), limit=limit
        ),
    )


@router.get(
    "/instance/history/messages",
    response_model=MessageHistoryPage,
    operation_id="dashboard.instance_message_history",
)
async def instance_history(
    request: Request,
    services: ApplicationServicesDep,
    after_position: int = Query(default=0, ge=0),
    limit: int = Query(default=50, ge=1, le=MAX_HISTORY_PAGE_SIZE),
) -> MessageHistoryPage:
    call = request_call_context(request, source_plane=BoundarySourcePlane.DASHBOARD)
    return await invoke_application(
        request,
        services.history.instance(call, after=LogPosition(after_position), limit=limit),
    )
