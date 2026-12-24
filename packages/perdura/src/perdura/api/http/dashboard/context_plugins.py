"""Context Plugin documents and explicit local declaration mutations."""

from fastapi import APIRouter, Request
from perdura.api.http.boundary import invoke_application, request_call_context
from perdura.api.http.dashboard.inference_address import InferenceQueryAddress
from perdura.api.http.deps import ApplicationServicesDep, DashboardMutationContextDep
from perdura.api.http.response_docs import APPLICATION_PROBLEM_RESPONSES
from perdura.app.application_boundary import BoundarySourcePlane
from perdura.contracts.dashboard.context_plugins import (
    ContextPluginBindingRequest,
    ContextPluginConfigPatchRequest,
    DashboardContextPluginConfigView,
    DashboardContextPluginListView,
)
from perdura.primitive.identities import ContextId, PluginName

router = APIRouter(
    prefix="/ui-api/v1/contexts", responses=APPLICATION_PROBLEM_RESPONSES
)


@router.get(
    "/{context_id}/plugins",
    response_model=DashboardContextPluginListView,
    operation_id="dashboard.context_plugins",
)
async def context_plugins(
    request: Request,
    context_id: str,
    services: ApplicationServicesDep,
    inference_id: InferenceQueryAddress,
) -> DashboardContextPluginListView:
    call = request_call_context(request, source_plane=BoundarySourcePlane.DASHBOARD)
    return await invoke_application(
        request,
        services.context_plugins.list(call, ContextId(context_id), inference_id),
    )


@router.get(
    "/{context_id}/plugins/{name}/config",
    response_model=DashboardContextPluginConfigView,
    operation_id="dashboard.context_plugin_config",
)
async def context_plugin_config(
    request: Request,
    context_id: str,
    name: str,
    services: ApplicationServicesDep,
    inference_id: InferenceQueryAddress,
) -> DashboardContextPluginConfigView:
    call = request_call_context(request, source_plane=BoundarySourcePlane.DASHBOARD)
    return await invoke_application(
        request,
        services.context_plugins.read(
            call, ContextId(context_id), PluginName(name), inference_id
        ),
    )


@router.patch(
    "/{context_id}/plugins/{name}/config",
    response_model=DashboardContextPluginConfigView,
    operation_id="dashboard.patch_context_plugin_config",
)
async def patch_context_plugin_config(
    request: Request,
    context_id: str,
    name: str,
    body: ContextPluginConfigPatchRequest,
    services: ApplicationServicesDep,
    call: DashboardMutationContextDep,
) -> DashboardContextPluginConfigView:
    return await invoke_application(
        request,
        services.context_plugins.patch(
            call, ContextId(context_id), PluginName(name), body
        ),
    )


@router.patch(
    "/{context_id}/plugins/{name}/binding",
    response_model=DashboardContextPluginListView,
    operation_id="dashboard.patch_context_plugin_binding",
)
async def patch_context_plugin_binding(
    request: Request,
    context_id: str,
    name: str,
    body: ContextPluginBindingRequest,
    services: ApplicationServicesDep,
    call: DashboardMutationContextDep,
) -> DashboardContextPluginListView:
    return await invoke_application(
        request,
        services.context_plugins.binding(
            call, ContextId(context_id), PluginName(name), body
        ),
    )
