"""Dashboard transport for bounded canonical Context activity."""

from typing import Annotated

from fastapi import APIRouter, Query, Request
from perdura.abi.plugin.events import SubscriptionId
from perdura.api.http.boundary import invoke_application, request_call_context
from perdura.api.http.deps import ApplicationServicesDep
from perdura.api.http.response_docs import APPLICATION_PROBLEM_RESPONSES
from perdura.app.application_boundary import BoundarySourcePlane
from perdura.contracts.dashboard.activity import (
    DashboardGlobalActivityPage,
    DashboardGlobalActivityQuery,
    DashboardWorkActivityFilter,
    DashboardWorkActivityPage,
)
from perdura.primitive.identities import ContextId, WorkItemId

router = APIRouter(prefix="/ui-api/v1", responses=APPLICATION_PROBLEM_RESPONSES)


@router.get(
    "/contexts/{context_id}/activity",
    response_model=DashboardWorkActivityPage,
    operation_id="dashboard.context_activity",
)
async def dashboard_context_activity(
    request: Request,
    context_id: str,
    application: ApplicationServicesDep,
    filter: DashboardWorkActivityFilter = DashboardWorkActivityFilter.WORK,
    work_item_id: Annotated[str | None, Query(min_length=1)] = None,
    event_id: Annotated[str | None, Query(min_length=1)] = None,
    since: Annotated[float | None, Query(ge=0, allow_inf_nan=False)] = None,
    until: Annotated[float | None, Query(ge=0, allow_inf_nan=False)] = None,
    limit: Annotated[int, Query(ge=1, le=1000)] = 50,
    cursor: str | None = None,
) -> DashboardWorkActivityPage:
    call = request_call_context(request, source_plane=BoundarySourcePlane.DASHBOARD)
    return await invoke_application(
        request,
        application.activity.page(
            call,
            ContextId(context_id),
            filter=filter,
            work_item_id=None if work_item_id is None else WorkItemId(work_item_id),
            event_id=None if event_id is None else SubscriptionId(event_id),
            since=since,
            until=until,
            limit=limit,
            cursor=cursor,
        ),
    )


@router.post(
    "/activity/query",
    response_model=DashboardGlobalActivityPage,
    operation_id="dashboard.activity_query",
)
async def dashboard_activity_query(
    request: Request,
    body: DashboardGlobalActivityQuery,
    application: ApplicationServicesDep,
) -> DashboardGlobalActivityPage:
    call = request_call_context(request, source_plane=BoundarySourcePlane.DASHBOARD)
    return await invoke_application(
        request,
        application.activity.global_page(
            call,
            workspace_id=body.workspace_id,
            filter=body.filter,
            since=body.since,
            until=body.until,
            limit=body.limit,
            cursor=body.cursor,
        ),
    )
