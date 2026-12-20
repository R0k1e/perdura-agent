"""Operator diagnostics over the Dashboard plane."""

from collections.abc import Iterator
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import FileResponse
from perdura.api.http.boundary import invoke_application, request_call_context
from perdura.api.http.deps import ApplicationServicesDep
from perdura.api.http.response_docs import (
    APPLICATION_PROBLEM_RESPONSES,
    binary_download_documentation,
)
from perdura.app.application_boundary import BoundarySourcePlane
from perdura.contracts.dashboard.attention import DashboardAttentionListResponse
from perdura.contracts.dashboard.diagnostics import (
    DashboardContextObservabilityView,
    DashboardInferenceObservabilityView,
    DashboardSystemDiagnosticsView,
    DashboardUsageView,
)
from perdura.contracts.dashboard.observability import (
    DashboardTraceSpanListResponse,
    DashboardTraceSummaryListResponse,
)
from perdura.primitive.identities import ContextId, RunId

router = APIRouter(prefix="/ui-api/v1", responses=APPLICATION_PROBLEM_RESPONSES)


@router.get("/diagnostics/system", operation_id="dashboard.diagnostics_system")
async def system(
    request: Request, services: ApplicationServicesDep
) -> DashboardSystemDiagnosticsView:
    return await invoke_application(
        request,
        services.diagnostics.system(
            request_call_context(request, source_plane=BoundarySourcePlane.DASHBOARD)
        ),
    )


@router.get("/diagnostics/usage", operation_id="dashboard.diagnostics_usage")
async def usage(
    request: Request,
    services: ApplicationServicesDep,
    context_id: str | None = None,
    run_id: str | None = None,
) -> DashboardUsageView:
    return await invoke_application(
        request,
        services.diagnostics.usage(
            request_call_context(request, source_plane=BoundarySourcePlane.DASHBOARD),
            None if context_id is None else ContextId(context_id),
            None if run_id is None else RunId(run_id),
        ),
    )


@router.get("/diagnostics/attention", operation_id="dashboard.diagnostics_attention")
async def attention(
    request: Request,
    services: ApplicationServicesDep,
    context_id: str | None = None,
    run_id: str | None = None,
    limit: int = Query(default=50, ge=1, le=500),
) -> DashboardAttentionListResponse:
    return await invoke_application(
        request,
        services.diagnostics.attention(
            request_call_context(request, source_plane=BoundarySourcePlane.DASHBOARD),
            None if context_id is None else ContextId(context_id),
            None if run_id is None else RunId(run_id),
            limit,
        ),
    )


@router.get("/diagnostics/traces", operation_id="dashboard.diagnostics_traces")
async def traces(
    request: Request,
    services: ApplicationServicesDep,
    context_id: str | None = None,
    run_id: str | None = None,
    limit: int = Query(default=50, ge=1, le=500),
) -> DashboardTraceSummaryListResponse:
    return await invoke_application(
        request,
        services.diagnostics.traces(
            request_call_context(request, source_plane=BoundarySourcePlane.DASHBOARD),
            None if context_id is None else ContextId(context_id),
            None if run_id is None else RunId(run_id),
            limit,
        ),
    )


@router.get(
    "/diagnostics/traces/{trace_id}", operation_id="dashboard.diagnostics_trace"
)
async def trace(
    request: Request, trace_id: str, services: ApplicationServicesDep
) -> DashboardTraceSpanListResponse:
    return await invoke_application(
        request,
        services.diagnostics.trace(
            request_call_context(request, source_plane=BoundarySourcePlane.DASHBOARD),
            trace_id,
        ),
    )


@router.get(
    "/contexts/{context_id}/observability",
    operation_id="dashboard.context_observability",
)
async def context(
    request: Request, context_id: str, services: ApplicationServicesDep
) -> DashboardContextObservabilityView:
    return await invoke_application(
        request,
        services.diagnostics.context(
            request_call_context(request, source_plane=BoundarySourcePlane.DASHBOARD),
            ContextId(context_id),
        ),
    )


@router.get(
    "/contexts/{context_id}/inferences/{run_id}/observability",
    operation_id="dashboard.inference_observability",
)
async def run(
    request: Request, context_id: str, run_id: str, services: ApplicationServicesDep
) -> DashboardInferenceObservabilityView:
    return await invoke_application(
        request,
        services.diagnostics.run(
            request_call_context(request, source_plane=BoundarySourcePlane.DASHBOARD),
            ContextId(context_id),
            RunId(run_id),
        ),
    )


def _diagnosis_output() -> Iterator[Path]:
    with TemporaryDirectory(prefix="perdura-run-diagnosis-") as directory:
        yield Path(directory) / "perdura-run-diagnosis.zip"


@router.get(
    "/contexts/{context_id}/inferences/{run_id}/diagnosis",
    operation_id="dashboard.inference_diagnosis",
    response_class=FileResponse,
    responses=binary_download_documentation(
        media_type="application/zip",
        description="Redacted diagnostic archive for the Run.",
        headers={"Content-Disposition": "Download filename."},
    ),
)
async def run_diagnosis(
    request: Request,
    context_id: str,
    run_id: str,
    services: ApplicationServicesDep,
    output: Annotated[Path, Depends(_diagnosis_output)],
) -> FileResponse:
    call = request_call_context(request, source_plane=BoundarySourcePlane.DASHBOARD)
    await invoke_application(
        request,
        services.diagnostics.export_run(
            call, ContextId(context_id), RunId(run_id), output
        ),
    )
    return FileResponse(
        output,
        media_type="application/zip",
        filename=output.name,
        headers={"Cache-Control": "no-store"},
    )
