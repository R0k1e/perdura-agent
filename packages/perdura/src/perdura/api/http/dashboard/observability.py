"""Operator diagnostics over the Dashboard plane."""

from collections.abc import Iterator
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import FileResponse
from perdura.api.http.boundary import invoke_application, request_call_context
from perdura.api.http.dashboard.inference_address import InferenceQueryAddress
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
    DashboardInstanceUsageView,
    DashboardResourceReportView,
    DashboardTraceSpanListResponse,
    DashboardTraceSummaryListResponse,
)
from perdura.primitive.identities import ContextId, InferenceAddress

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
    inference_id: InferenceQueryAddress,
    context_id: str | None = None,
) -> DashboardUsageView:
    return await invoke_application(
        request,
        services.diagnostics.usage(
            request_call_context(request, source_plane=BoundarySourcePlane.DASHBOARD),
            None if context_id is None else ContextId(context_id),
            inference_id,
        ),
    )


@router.get("/diagnostics/attention", operation_id="dashboard.diagnostics_attention")
async def attention(
    request: Request,
    services: ApplicationServicesDep,
    inference_id: InferenceQueryAddress,
    context_id: str | None = None,
    limit: int = Query(default=50, ge=1, le=500),
) -> DashboardAttentionListResponse:
    return await invoke_application(
        request,
        services.diagnostics.attention(
            request_call_context(request, source_plane=BoundarySourcePlane.DASHBOARD),
            None if context_id is None else ContextId(context_id),
            inference_id,
            limit,
        ),
    )


@router.get("/diagnostics/traces", operation_id="dashboard.diagnostics_traces")
async def traces(
    request: Request,
    services: ApplicationServicesDep,
    inference_id: InferenceQueryAddress,
    context_id: str | None = None,
    limit: int = Query(default=50, ge=1, le=500),
) -> DashboardTraceSummaryListResponse:
    return await invoke_application(
        request,
        services.diagnostics.traces(
            request_call_context(request, source_plane=BoundarySourcePlane.DASHBOARD),
            None if context_id is None else ContextId(context_id),
            inference_id,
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
    request: Request,
    context_id: str,
    services: ApplicationServicesDep,
    after: int | None = Query(default=None, ge=0),
    limit: int = Query(default=200, ge=1, le=500),
) -> DashboardContextObservabilityView:
    return await invoke_application(
        request,
        services.diagnostics.context(
            request_call_context(request, source_plane=BoundarySourcePlane.DASHBOARD),
            ContextId(context_id),
            after=after,
            limit=limit,
        ),
    )


@router.get(
    "/contexts/{context_id}/inferences/{inference_id}/observability",
    operation_id="dashboard.inference_observability",
)
async def run(
    request: Request,
    context_id: str,
    inference_id: str,
    services: ApplicationServicesDep,
    after: int | None = Query(default=None, ge=0),
    limit: int = Query(default=200, ge=1, le=500),
) -> DashboardInferenceObservabilityView:
    return await invoke_application(
        request,
        services.diagnostics.inference(
            request_call_context(request, source_plane=BoundarySourcePlane.DASHBOARD),
            ContextId(context_id),
            InferenceAddress(inference_id),
            after=after,
            limit=limit,
        ),
    )


@router.get("/observability/usage", operation_id="dashboard.observability_usage")
async def instance_usage(
    request: Request,
    services: ApplicationServicesDep,
    context_id: str | None = None,
    since: float | None = Query(default=None, ge=0),
) -> DashboardInstanceUsageView:
    return await invoke_application(
        request,
        services.diagnostics.instance_usage(
            request_call_context(request, source_plane=BoundarySourcePlane.DASHBOARD),
            None if context_id is None else ContextId(context_id),
            since,
        ),
    )


@router.get(
    "/observability/resources", operation_id="dashboard.observability_resources"
)
async def resources(
    request: Request,
    services: ApplicationServicesDep,
    since: float | None = Query(default=None, ge=0),
) -> DashboardResourceReportView:
    return await invoke_application(
        request,
        services.diagnostics.resources(
            request_call_context(request, source_plane=BoundarySourcePlane.DASHBOARD),
            since,
        ),
    )


def _diagnosis_output() -> Iterator[Path]:
    with TemporaryDirectory(prefix="perdura-inference-diagnosis-") as directory:
        yield Path(directory) / "perdura-inference-diagnosis.zip"


@router.get(
    "/contexts/{context_id}/inferences/{inference_id}/diagnosis",
    operation_id="dashboard.inference_diagnosis",
    response_class=FileResponse,
    responses=binary_download_documentation(
        media_type="application/zip",
        description="Redacted diagnostic archive for the Inference.",
        headers={"Content-Disposition": "Download filename."},
    ),
)
async def inference_diagnosis(
    request: Request,
    context_id: str,
    inference_id: str,
    services: ApplicationServicesDep,
    output: Annotated[Path, Depends(_diagnosis_output)],
) -> FileResponse:
    call = request_call_context(request, source_plane=BoundarySourcePlane.DASHBOARD)
    await invoke_application(
        request,
        services.diagnostics.export_inference(
            call, ContextId(context_id), InferenceAddress(inference_id), output
        ),
    )
    return FileResponse(
        output,
        media_type="application/zip",
        filename=output.name,
        headers={"Cache-Control": "no-store"},
    )
