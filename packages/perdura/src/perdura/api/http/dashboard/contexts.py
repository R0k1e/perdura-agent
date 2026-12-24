"""Dashboard transport for native Context and invocation projections."""

from typing import Annotated

from fastapi import APIRouter, Query, Request, Response
from perdura.api.http.boundary import invoke_application, request_call_context
from perdura.api.http.dashboard.inference_address import InferenceQueryAddress
from perdura.api.http.deps import ApplicationServicesDep, DashboardMutationContextDep
from perdura.api.http.response_docs import APPLICATION_PROBLEM_RESPONSES
from perdura.app.application_boundary import BoundarySourcePlane
from perdura.contracts.dashboard.context_metadata import (
    DashboardContextMetadataPatchRequest,
    DashboardContextMetadataView,
)
from perdura.contracts.dashboard.contexts import (
    DashboardApplicationListView,
    DashboardAttentionView,
    DashboardContextApplicationListView,
    DashboardContextCreateRequest,
    DashboardContextDetailView,
    DashboardContextProgressView,
    DashboardContextResultDetailView,
    DashboardContextResultListView,
    DashboardContextSummaryView,
    DashboardMarkSeenRequest,
    DashboardPersonalContextView,
    DashboardSeenView,
    DashboardWorkspaceResultListView,
)
from perdura.contracts.dashboard.deliveries import DashboardDeliveryPage
from perdura.contracts.dashboard.inferences import (
    DashboardInferenceDetailView,
    DashboardInferenceListView,
)
from perdura.contracts.dashboard.receipts import (
    DashboardItemReceipt,
    DashboardReceiptPeriod,
    DashboardWorkspaceReceipts,
)
from perdura.contracts.dashboard.result_page import DashboardResultPage
from perdura.contracts.dashboard.work_items import (
    DashboardContextWorkItemDetailView,
    DashboardPersonalDelegationView,
)
from perdura.primitive.identities import (
    ContextId,
    InferenceAddress,
    MessageId,
    WorkItemId,
)

router = APIRouter(prefix="/ui-api/v1", responses=APPLICATION_PROBLEM_RESPONSES)


@router.get(
    "/personal/delegations",
    response_model=tuple[DashboardPersonalDelegationView, ...],
    operation_id="dashboard.personal_delegations",
)
async def personal_delegations(
    request: Request,
    application: ApplicationServicesDep,
    request_message_id: Annotated[list[str], Query(min_length=1, max_length=80)],
) -> tuple[DashboardPersonalDelegationView, ...]:
    call = request_call_context(request, source_plane=BoundarySourcePlane.DASHBOARD)
    return await invoke_application(
        request,
        application.contexts.read(
            call,
            application.contexts.queries.personal_delegations,
            frozenset(MessageId(identity) for identity in request_message_id),
        ),
    )


@router.post(
    "/personal/delegations/{context_id}/{work_item_id}:cancel",
    status_code=204,
    operation_id="dashboard.cancel_personal_delegation",
)
async def cancel_personal_delegation(
    request: Request,
    context_id: str,
    work_item_id: str,
    request_message_id: Annotated[str, Query(min_length=1)],
    application: ApplicationServicesDep,
    call: DashboardMutationContextDep,
) -> Response:
    await invoke_application(
        request,
        application.contexts.cancel_personal_delegation(
            call,
            ContextId(context_id),
            MessageId(request_message_id),
            WorkItemId(work_item_id),
        ),
    )
    return Response(status_code=204)


@router.get(
    "/contexts/{context_id}/work-items/{work_item_id}",
    response_model=DashboardContextWorkItemDetailView,
    operation_id="dashboard.context_work_item",
)
async def dashboard_context_work_item(
    request: Request,
    context_id: str,
    work_item_id: str,
    application: ApplicationServicesDep,
) -> DashboardContextWorkItemDetailView:
    call = request_call_context(request, source_plane=BoundarySourcePlane.DASHBOARD)
    return await invoke_application(
        request,
        application.contexts.read(
            call,
            application.contexts.queries.work_item,
            ContextId(context_id),
            WorkItemId(work_item_id),
        ),
    )


@router.get(
    "/receipts/period",
    response_model=DashboardReceiptPeriod,
    operation_id="dashboard.receipts_period",
)
async def dashboard_receipts_period(
    request: Request,
    application: ApplicationServicesDep,
    since: float,
    until: float,
    day_starts: Annotated[list[float] | None, Query(max_length=43)] = None,
) -> DashboardReceiptPeriod:
    call = request_call_context(request, source_plane=BoundarySourcePlane.DASHBOARD)
    return await invoke_application(
        request,
        application.contexts.read(
            call,
            application.contexts.queries.receipts_period,
            since=since,
            until=until,
            day_starts=tuple(day_starts or ()),
        ),
    )


@router.get(
    "/contexts/{context_id}/receipts",
    response_model=DashboardWorkspaceReceipts,
    operation_id="dashboard.workspace_receipts",
)
async def dashboard_workspace_receipts(
    request: Request,
    context_id: str,
    application: ApplicationServicesDep,
    since: float | None = None,
    until: float | None = None,
    include_open: bool = False,
) -> DashboardWorkspaceReceipts:
    call = request_call_context(request, source_plane=BoundarySourcePlane.DASHBOARD)
    return await invoke_application(
        request,
        application.contexts.read(
            call,
            application.contexts.queries.workspace_receipts,
            ContextId(context_id),
            since=since,
            until=until,
            include_open=include_open,
        ),
    )


@router.get(
    "/contexts/{context_id}/receipts/{work_item_id}",
    response_model=DashboardItemReceipt,
    operation_id="dashboard.item_receipt",
)
async def dashboard_item_receipt(
    request: Request,
    context_id: str,
    work_item_id: str,
    application: ApplicationServicesDep,
) -> DashboardItemReceipt:
    call = request_call_context(request, source_plane=BoundarySourcePlane.DASHBOARD)
    return await invoke_application(
        request,
        application.contexts.read(
            call,
            application.contexts.queries.item_receipt,
            ContextId(context_id),
            WorkItemId(work_item_id),
        ),
    )


@router.get("/attention", response_model=DashboardAttentionView)
async def dashboard_attention(
    request: Request, application: ApplicationServicesDep
) -> DashboardAttentionView:
    call = request_call_context(request, source_plane=BoundarySourcePlane.DASHBOARD)
    return await invoke_application(
        request, application.contexts.read(call, application.contexts.queries.attention)
    )


@router.get(
    "/deliveries",
    response_model=DashboardDeliveryPage,
    operation_id="dashboard.deliveries",
)
async def dashboard_deliveries(
    request: Request,
    application: ApplicationServicesDep,
    since: Annotated[float | None, Query(ge=0, allow_inf_nan=False)] = None,
    until: Annotated[float | None, Query(ge=0, allow_inf_nan=False)] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 20,
    cursor: str | None = None,
) -> DashboardDeliveryPage:
    call = request_call_context(request, source_plane=BoundarySourcePlane.DASHBOARD)
    return await invoke_application(
        request,
        application.contexts.read(
            call,
            application.contexts.queries.deliveries,
            since=since,
            until=until,
            limit=limit,
            cursor=cursor,
        ),
    )


@router.get(
    "/results",
    response_model=DashboardResultPage,
    operation_id="dashboard.results",
)
async def dashboard_results(
    request: Request,
    application: ApplicationServicesDep,
    q: Annotated[str | None, Query(max_length=200)] = None,
    context_id: str | None = None,
    include_archived: bool = False,
    limit: Annotated[int, Query(ge=1, le=100)] = 30,
    cursor: str | None = None,
) -> DashboardResultPage:
    call = request_call_context(request, source_plane=BoundarySourcePlane.DASHBOARD)
    return await invoke_application(
        request,
        application.contexts.read(
            call,
            application.contexts.queries.result_page,
            query=q,
            context_id=None if context_id is None else ContextId(context_id),
            include_archived=include_archived,
            limit=limit,
            cursor=cursor,
        ),
    )


@router.post(
    "/contexts/{context_id}/seen",
    response_model=DashboardSeenView,
    operation_id="dashboard.context_seen",
)
async def mark_context_seen(
    request: Request,
    context_id: str,
    body: DashboardMarkSeenRequest,
    application: ApplicationServicesDep,
    call: DashboardMutationContextDep,
) -> DashboardSeenView:
    return await invoke_application(
        request, application.contexts.mark_seen(call, ContextId(context_id), body)
    )


@router.get(
    "/applications",
    response_model=DashboardApplicationListView,
    operation_id="dashboard.workspace_applications",
)
async def dashboard_workspace_applications(
    request: Request, application: ApplicationServicesDep
) -> DashboardApplicationListView:
    call = request_call_context(request, source_plane=BoundarySourcePlane.DASHBOARD)
    return await invoke_application(
        request,
        application.contexts.read(
            call, application.contexts.queries.workspace_applications
        ),
    )


@router.get(
    "/contexts/{context_id}/summary",
    response_model=DashboardContextSummaryView,
    operation_id="dashboard.context_summary",
)
async def dashboard_context_summary(
    request: Request, context_id: str, application: ApplicationServicesDep
) -> DashboardContextSummaryView:
    call = request_call_context(request, source_plane=BoundarySourcePlane.DASHBOARD)
    return await invoke_application(
        request,
        application.contexts.read(
            call, application.contexts.queries.summary, ContextId(context_id)
        ),
    )


@router.get(
    "/contexts/{context_id}/progress", response_model=DashboardContextProgressView
)
async def dashboard_context_progress(
    request: Request, context_id: str, application: ApplicationServicesDep
) -> DashboardContextProgressView:
    call = request_call_context(request, source_plane=BoundarySourcePlane.DASHBOARD)
    return await invoke_application(
        request,
        application.contexts.read(
            call, application.contexts.queries.progress, ContextId(context_id)
        ),
    )


@router.post(
    "/contexts",
    response_model=DashboardContextDetailView,
    operation_id="dashboard.context_create",
)
async def dashboard_context_create(
    request: Request,
    body: DashboardContextCreateRequest,
    application: ApplicationServicesDep,
    call: DashboardMutationContextDep,
) -> DashboardContextDetailView:
    return await invoke_application(request, application.contexts.create(call, body))


@router.get("/personal-context", response_model=DashboardPersonalContextView)
async def dashboard_personal_context(
    request: Request, application: ApplicationServicesDep
) -> DashboardPersonalContextView:
    call = request_call_context(request, source_plane=BoundarySourcePlane.DASHBOARD)
    return await invoke_application(
        request, application.contexts.read(call, application.contexts.queries.personal)
    )


@router.get("/contexts/{context_id}", response_model=DashboardContextDetailView)
async def dashboard_context(
    request: Request, context_id: str, application: ApplicationServicesDep
) -> DashboardContextDetailView:
    call = request_call_context(request, source_plane=BoundarySourcePlane.DASHBOARD)
    return await invoke_application(
        request,
        application.contexts.read(
            call, application.contexts.queries.detail, ContextId(context_id)
        ),
    )


@router.get(
    "/contexts/{context_id}/applications",
    response_model=DashboardContextApplicationListView,
)
async def dashboard_context_applications(
    request: Request,
    context_id: str,
    application: ApplicationServicesDep,
    inference_id: InferenceQueryAddress,
) -> DashboardContextApplicationListView:
    call = request_call_context(request, source_plane=BoundarySourcePlane.DASHBOARD)
    return await invoke_application(
        request,
        application.contexts.read(
            call,
            application.contexts.queries.applications,
            ContextId(context_id),
            inference_id,
        ),
    )


@router.get(
    "/contexts/{context_id}/inferences", response_model=DashboardInferenceListView
)
async def dashboard_context_inferences(
    request: Request, context_id: str, application: ApplicationServicesDep
) -> DashboardInferenceListView:
    call = request_call_context(request, source_plane=BoundarySourcePlane.DASHBOARD)
    return await invoke_application(
        request,
        application.contexts.read(
            call, application.contexts.queries.inferences, ContextId(context_id)
        ),
    )


@router.get(
    "/contexts/{context_id}/inferences/{inference_id}",
    response_model=DashboardInferenceDetailView,
)
async def dashboard_context_inference(
    request: Request,
    context_id: str,
    inference_id: str,
    application: ApplicationServicesDep,
) -> DashboardInferenceDetailView:
    call = request_call_context(request, source_plane=BoundarySourcePlane.DASHBOARD)
    return await invoke_application(
        request,
        application.contexts.read(
            call,
            application.contexts.queries.inference,
            ContextId(context_id),
            InferenceAddress(inference_id),
        ),
    )


@router.get(
    "/contexts/{context_id}/results", response_model=DashboardContextResultListView
)
async def dashboard_context_results(
    request: Request, context_id: str, application: ApplicationServicesDep
) -> DashboardContextResultListView:
    call = request_call_context(request, source_plane=BoundarySourcePlane.DASHBOARD)
    return await invoke_application(
        request,
        application.contexts.read(
            call, application.contexts.queries.results, ContextId(context_id)
        ),
    )


@router.get(
    "/contexts/{context_id}/workspace-results",
    response_model=DashboardWorkspaceResultListView,
)
async def dashboard_workspace_results(
    request: Request, context_id: str, application: ApplicationServicesDep
) -> DashboardWorkspaceResultListView:
    call = request_call_context(request, source_plane=BoundarySourcePlane.DASHBOARD)
    return await invoke_application(
        request,
        application.contexts.read(
            call, application.contexts.queries.workspace_results, ContextId(context_id)
        ),
    )


@router.get(
    "/contexts/{context_id}/results/{result_id}",
    response_model=DashboardContextResultDetailView,
)
async def dashboard_context_result(
    request: Request,
    context_id: str,
    result_id: str,
    application: ApplicationServicesDep,
) -> DashboardContextResultDetailView:
    call = request_call_context(request, source_plane=BoundarySourcePlane.DASHBOARD)
    return await invoke_application(
        request,
        application.contexts.read(
            call,
            application.contexts.queries.result,
            ContextId(context_id),
            MessageId(result_id),
        ),
    )


@router.patch(
    "/contexts/{context_id}",
    response_model=DashboardContextMetadataView,
    operation_id="dashboard.context_metadata_patch",
)
async def patch_context_metadata(
    request: Request,
    context_id: str,
    body: DashboardContextMetadataPatchRequest,
    application: ApplicationServicesDep,
    call: DashboardMutationContextDep,
) -> DashboardContextMetadataView:
    reading = await invoke_application(
        request, application.contexts.patch_metadata(call, ContextId(context_id), body)
    )
    return DashboardContextMetadataView.model_validate(reading, from_attributes=True)
