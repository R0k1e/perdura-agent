"""CodeRuns, Inference turns and the namespace of one Context."""

from fastapi import APIRouter, Query, Request
from perdura.api.http.boundary import invoke_application, request_call_context
from perdura.api.http.dashboard.inference_address import InferenceQueryAddress
from perdura.api.http.deps import ApplicationServicesDep
from perdura.api.http.response_docs import APPLICATION_PROBLEM_RESPONSES
from perdura.app.application_boundary import BoundaryCallContext, BoundarySourcePlane
from perdura.contracts.dashboard.code_runs import (
    DashboardCodeRunDetailView,
    DashboardCodeRunPage,
    DashboardCodeRunPromptView,
    DashboardNamespaceView,
)
from perdura.contracts.dashboard.inferences import (
    DashboardInferenceRequestPage,
    DashboardInferenceRequestView,
    DashboardInferenceTurnPage,
)
from perdura.primitive.identities import ContextId, InferenceAddress, MessageId

router = APIRouter(
    prefix="/ui-api/v1/contexts/{context_id}", responses=APPLICATION_PROBLEM_RESPONSES
)


def _call(request: Request) -> BoundaryCallContext:
    return request_call_context(request, source_plane=BoundarySourcePlane.DASHBOARD)


@router.get(
    "/code-runs",
    response_model=DashboardCodeRunPage,
    operation_id="dashboard.context_code_runs",
)
async def code_runs(
    request: Request,
    context_id: str,
    services: ApplicationServicesDep,
    inference_id: InferenceQueryAddress,
    after: int | None = Query(default=None, ge=0),
    limit: int = Query(default=100, ge=1, le=500),
) -> DashboardCodeRunPage:
    """The CodeRuns of a Context by number, or the ones one Inference submitted."""

    return await invoke_application(
        request,
        services.code_runs.list_code_runs(
            _call(request),
            ContextId(context_id),
            inference_id=inference_id,
            after=after,
            limit=limit,
        ),
    )


@router.get(
    "/code-runs/{code_run_id}",
    response_model=DashboardCodeRunDetailView,
    operation_id="dashboard.context_code_run",
)
async def code_run(
    request: Request,
    context_id: str,
    code_run_id: str,
    services: ApplicationServicesDep,
) -> DashboardCodeRunDetailView:
    return await invoke_application(
        request,
        services.code_runs.detail(_call(request), ContextId(context_id), code_run_id),
    )


@router.get(
    "/code-runs/{code_run_id}/prompt",
    response_model=DashboardCodeRunPromptView,
    operation_id="dashboard.context_code_run_prompt",
)
async def code_run_prompt(
    request: Request,
    context_id: str,
    code_run_id: str,
    services: ApplicationServicesDep,
) -> DashboardCodeRunPromptView:
    return await invoke_application(
        request,
        services.code_runs.prompt(_call(request), ContextId(context_id), code_run_id),
    )


@router.get(
    "/namespace",
    response_model=DashboardNamespaceView,
    operation_id="dashboard.context_namespace",
)
async def namespace(
    request: Request,
    context_id: str,
    services: ApplicationServicesDep,
    code_run_id: str | None = None,
) -> DashboardNamespaceView:
    return await invoke_application(
        request,
        services.code_runs.namespace(
            _call(request), ContextId(context_id), code_run_id=code_run_id
        ),
    )


@router.get(
    "/inferences/{inference_id}/turns",
    response_model=DashboardInferenceTurnPage,
    operation_id="dashboard.inference_turns",
)
async def inference_turns(
    request: Request,
    context_id: str,
    inference_id: str,
    services: ApplicationServicesDep,
    after: int | None = Query(default=None, ge=0),
    limit: int = Query(default=50, ge=1, le=500),
) -> DashboardInferenceTurnPage:
    return await invoke_application(
        request,
        services.code_runs.turns(
            _call(request),
            ContextId(context_id),
            InferenceAddress(inference_id),
            after=after,
            limit=limit,
        ),
    )


@router.get(
    "/inferences/{inference_id}/requests",
    response_model=DashboardInferenceRequestPage,
    operation_id="dashboard.inference_requests",
)
async def inference_requests(
    request: Request,
    context_id: str,
    inference_id: str,
    services: ApplicationServicesDep,
    before: str | None = None,
    limit: int = Query(default=50, ge=1, le=500),
) -> DashboardInferenceRequestPage:
    """The requests one Inference sent to its model, read from the raw records."""

    return await invoke_application(
        request,
        services.code_runs.requests(
            _call(request),
            ContextId(context_id),
            InferenceAddress(inference_id),
            before=None if before is None else MessageId(before),
            limit=limit,
        ),
    )


@router.get(
    "/inferences/{inference_id}/requests/{request_id}",
    response_model=DashboardInferenceRequestView,
    operation_id="dashboard.inference_request",
)
async def inference_request(
    request: Request,
    context_id: str,
    inference_id: str,
    request_id: str,
    services: ApplicationServicesDep,
) -> DashboardInferenceRequestView:
    """What the model received in one request."""

    return await invoke_application(
        request,
        services.code_runs.request(
            _call(request),
            ContextId(context_id),
            InferenceAddress(inference_id),
            MessageId(request_id),
        ),
    )
