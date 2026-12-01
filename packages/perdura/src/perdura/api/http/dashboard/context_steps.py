"""Exact Context and Run Step inspection on the Dashboard plane."""

from fastapi import APIRouter, Query, Request
from perdura.api.http.boundary import invoke_application, request_call_context
from perdura.api.http.deps import ApplicationServicesDep
from perdura.api.http.response_docs import APPLICATION_PROBLEM_RESPONSES
from perdura.app.application_boundary import BoundarySourcePlane
from perdura.contracts.dashboard.steps import (
    DashboardContextStepPage,
    DashboardRunStepDetailView,
    DashboardRunStepPage,
    DashboardRunStepView,
    DashboardStepFileChangesView,
    DashboardStepFullContextView,
)
from perdura.primitive.identities import ContextId, RunId, StepId

router = APIRouter(
    prefix="/ui-api/v1/contexts/{context_id}/runs/{run_id}/steps",
    responses=APPLICATION_PROBLEM_RESPONSES,
)


workspace_steps_router = APIRouter(
    prefix="/ui-api/v1/contexts/{context_id}/steps",
    responses=APPLICATION_PROBLEM_RESPONSES,
)


@workspace_steps_router.get(
    "",
    response_model=DashboardContextStepPage,
    operation_id="dashboard.context_workspace_steps",
)
async def workspace_steps(
    request: Request,
    context_id: str,
    services: ApplicationServicesDep,
    after_seq: int | None = Query(default=None, ge=0),
    limit: int = Query(default=100, ge=1, le=500),
) -> DashboardContextStepPage:
    call = request_call_context(request, source_plane=BoundarySourcePlane.DASHBOARD)
    return await invoke_application(
        request,
        services.steps.list_context_steps(
            call, ContextId(context_id), after_seq=after_seq, limit=limit
        ),
    )


@router.get(
    "", response_model=DashboardRunStepPage, operation_id="dashboard.context_steps"
)
async def steps(
    request: Request,
    context_id: str,
    run_id: str,
    services: ApplicationServicesDep,
    after: str | None = None,
    limit: int = Query(default=100, ge=1, le=500),
) -> DashboardRunStepPage:
    call = request_call_context(request, source_plane=BoundarySourcePlane.DASHBOARD)
    return await invoke_application(
        request,
        services.steps.list_steps(
            call,
            ContextId(context_id),
            RunId(run_id),
            after=None if after is None else StepId(after),
            limit=limit,
        ),
    )


@router.get(
    "/{step_id}",
    response_model=DashboardRunStepView,
    operation_id="dashboard.context_step",
)
async def step(
    request: Request,
    context_id: str,
    run_id: str,
    step_id: str,
    services: ApplicationServicesDep,
) -> DashboardRunStepView:
    call = request_call_context(request, source_plane=BoundarySourcePlane.DASHBOARD)
    return await invoke_application(
        request,
        services.steps.summary(
            call, ContextId(context_id), RunId(run_id), StepId(step_id)
        ),
    )


@router.get(
    "/{step_id}/detail",
    response_model=DashboardRunStepDetailView,
    operation_id="dashboard.context_step_detail",
)
async def detail(
    request: Request,
    context_id: str,
    run_id: str,
    step_id: str,
    services: ApplicationServicesDep,
) -> DashboardRunStepDetailView:
    call = request_call_context(request, source_plane=BoundarySourcePlane.DASHBOARD)
    return await invoke_application(
        request,
        services.steps.detail(
            call, ContextId(context_id), RunId(run_id), StepId(step_id)
        ),
    )


@router.get(
    "/{step_id}/full-context",
    response_model=DashboardStepFullContextView,
    operation_id="dashboard.context_step_full_context",
)
async def full_context(
    request: Request,
    context_id: str,
    run_id: str,
    step_id: str,
    services: ApplicationServicesDep,
) -> DashboardStepFullContextView:
    call = request_call_context(request, source_plane=BoundarySourcePlane.DASHBOARD)
    return await invoke_application(
        request,
        services.steps.full_context(
            call, ContextId(context_id), RunId(run_id), StepId(step_id)
        ),
    )


@router.get(
    "/{step_id}/file-changes",
    response_model=DashboardStepFileChangesView,
    operation_id="dashboard.context_step_file_changes",
)
async def file_changes(
    request: Request,
    context_id: str,
    run_id: str,
    step_id: str,
    services: ApplicationServicesDep,
) -> DashboardStepFileChangesView:
    call = request_call_context(request, source_plane=BoundarySourcePlane.DASHBOARD)
    return await invoke_application(
        request,
        services.steps.file_changes(
            call, ContextId(context_id), RunId(run_id), StepId(step_id)
        ),
    )
