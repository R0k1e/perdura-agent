"""Operator sharing over explicit Context exports and shallow references."""

from fastapi import APIRouter, Request
from perdura.abi.context_reference import ExportedResource
from perdura.api.http.boundary import invoke_application, request_call_context
from perdura.api.http.deps import ApplicationServicesDep, DashboardMutationContextDep
from perdura.api.http.response_docs import APPLICATION_PROBLEM_RESPONSES
from perdura.app.application_boundary import BoundarySourcePlane
from perdura.contracts.dashboard.context_exports import (
    AttachContextReferenceRequest,
    DashboardContextExportsView,
    DashboardContextReferenceView,
    PublishContextExportRequest,
)
from perdura.primitive.identities import ContextId, MessageId

router = APIRouter(
    prefix="/ui-api/v1/contexts", responses=APPLICATION_PROBLEM_RESPONSES
)


@router.get(
    "/{context_id}/exports",
    response_model=DashboardContextExportsView,
    operation_id="dashboard.context_exports",
)
async def read_context_exports(
    request: Request, context_id: str, services: ApplicationServicesDep
) -> DashboardContextExportsView:
    call = request_call_context(request, source_plane=BoundarySourcePlane.DASHBOARD)
    return await invoke_application(
        request, services.context_exports.read(call, ContextId(context_id))
    )


@router.post(
    "/{context_id}/exports",
    response_model=DashboardContextExportsView,
    operation_id="dashboard.publish_context_export",
)
async def publish_context_export(
    request: Request,
    context_id: str,
    body: PublishContextExportRequest,
    services: ApplicationServicesDep,
    call: DashboardMutationContextDep,
) -> DashboardContextExportsView:
    return await invoke_application(
        request, services.context_exports.publish(call, ContextId(context_id), body)
    )


@router.post(
    "/{context_id}/references",
    response_model=DashboardContextReferenceView,
    operation_id="dashboard.attach_context_reference",
)
async def attach_context_reference(
    request: Request,
    context_id: str,
    body: AttachContextReferenceRequest,
    services: ApplicationServicesDep,
    call: DashboardMutationContextDep,
) -> DashboardContextReferenceView:
    return await invoke_application(
        request, services.context_exports.attach(call, ContextId(context_id), body)
    )


@router.delete(
    "/{context_id}/references/{reference_id}",
    response_model=DashboardContextExportsView,
    operation_id="dashboard.unlink_context_reference",
)
async def unlink_context_reference(
    request: Request,
    context_id: str,
    reference_id: str,
    services: ApplicationServicesDep,
    call: DashboardMutationContextDep,
) -> DashboardContextExportsView:
    return await invoke_application(
        request,
        services.context_exports.unlink(
            call, ContextId(context_id), MessageId(reference_id)
        ),
    )


@router.get(
    "/{context_id}/references/{reference_id}",
    response_model=ExportedResource,
    operation_id="dashboard.preview_context_reference",
)
async def preview_context_reference(
    request: Request,
    context_id: str,
    reference_id: str,
    services: ApplicationServicesDep,
) -> ExportedResource:
    call = request_call_context(request, source_plane=BoundarySourcePlane.DASHBOARD)
    return await invoke_application(
        request,
        services.context_exports.preview(
            call, ContextId(context_id), MessageId(reference_id)
        ),
    )
