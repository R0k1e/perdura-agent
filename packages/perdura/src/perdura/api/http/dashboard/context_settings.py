"""Native Context settings, with frozen Run configuration reads."""

from fastapi import APIRouter, Request
from perdura.api.http.boundary import invoke_application, request_call_context
from perdura.api.http.deps import ApplicationServicesDep, DashboardMutationContextDep
from perdura.api.http.response_docs import APPLICATION_PROBLEM_RESPONSES
from perdura.app.application_boundary import BoundarySourcePlane
from perdura.app.context_settings_use_cases import (
    ContextSecretDecisionRequest,
    ContextSettingsPatchRequest,
)
from perdura.contracts.dashboard.context_permissions import (
    ContextPermissionsPatchRequest,
    DashboardContextPermissionsView,
    DashboardPermissionObjectCatalogView,
)
from perdura.contracts.dashboard.context_resources import (
    ContextResourceGrantsPatchRequest,
    DashboardContextResourceGrantsView,
)
from perdura.contracts.dashboard.scopes import DashboardScopedSettingsDocumentView
from perdura.contracts.dashboard.task_permissions import (
    DashboardRevokeTaskPermissionRequest,
    DashboardTaskPermissionRevokeReceipt,
)
from perdura.primitive.identities import ContextId, InferenceAddress, SecretName

router = APIRouter(
    prefix="/ui-api/v1/contexts", responses=APPLICATION_PROBLEM_RESPONSES
)


@router.get(
    "/{context_id}/settings", response_model=DashboardScopedSettingsDocumentView
)
async def read_context_scoped_settings_endpoint(
    request: Request, context_id: str, services: ApplicationServicesDep
) -> DashboardScopedSettingsDocumentView:
    call = request_call_context(request, source_plane=BoundarySourcePlane.DASHBOARD)
    return await invoke_application(
        request, services.context_settings.read(call, ContextId(context_id))
    )


@router.get(
    "/{context_id}/inferences/{inference_id}/settings",
    response_model=DashboardScopedSettingsDocumentView,
)
async def read_inference_scoped_settings_endpoint(
    request: Request,
    context_id: str,
    inference_id: str,
    services: ApplicationServicesDep,
) -> DashboardScopedSettingsDocumentView:
    call = request_call_context(request, source_plane=BoundarySourcePlane.DASHBOARD)
    return await invoke_application(
        request,
        services.context_settings.read(
            call, ContextId(context_id), InferenceAddress(inference_id)
        ),
    )


@router.patch(
    "/{context_id}/settings", response_model=DashboardScopedSettingsDocumentView
)
async def patch_context_scoped_settings_endpoint(
    request: Request,
    context_id: str,
    body: ContextSettingsPatchRequest,
    services: ApplicationServicesDep,
    call: DashboardMutationContextDep,
) -> DashboardScopedSettingsDocumentView:
    return await invoke_application(
        request, services.context_settings.patch(call, ContextId(context_id), body)
    )


@router.patch(
    "/{context_id}/secrets/{key}", response_model=DashboardScopedSettingsDocumentView
)
async def decide_context_secret_endpoint(
    request: Request,
    context_id: str,
    key: str,
    body: ContextSecretDecisionRequest,
    services: ApplicationServicesDep,
    call: DashboardMutationContextDep,
) -> DashboardScopedSettingsDocumentView:
    return await invoke_application(
        request,
        services.context_settings.decide_secret(
            call, ContextId(context_id), SecretName(key), body
        ),
    )


@router.get(
    "/{context_id}/permissions/objects",
    response_model=DashboardPermissionObjectCatalogView,
    operation_id="dashboard.permission_objects",
)
async def read_permission_objects_endpoint(
    request: Request, context_id: str, services: ApplicationServicesDep
) -> DashboardPermissionObjectCatalogView:
    call = request_call_context(request, source_plane=BoundarySourcePlane.DASHBOARD)
    return await invoke_application(
        request,
        services.context_settings.permission_objects(call, ContextId(context_id)),
    )


@router.get("/{context_id}/permissions", response_model=DashboardContextPermissionsView)
async def read_context_permissions_endpoint(
    request: Request, context_id: str, services: ApplicationServicesDep
) -> DashboardContextPermissionsView:
    call = request_call_context(request, source_plane=BoundarySourcePlane.DASHBOARD)
    return await invoke_application(
        request, services.context_settings.permissions(call, ContextId(context_id))
    )


@router.get(
    "/{context_id}/resource-grants",
    response_model=DashboardContextResourceGrantsView,
    operation_id="dashboard.context_resource_grants",
)
async def read_context_resource_grants_endpoint(
    request: Request,
    context_id: str,
    services: ApplicationServicesDep,
) -> DashboardContextResourceGrantsView:
    call = request_call_context(request, source_plane=BoundarySourcePlane.DASHBOARD)
    return await invoke_application(
        request, services.context_settings.resource_grants(call, ContextId(context_id))
    )


@router.patch(
    "/{context_id}/resource-grants",
    response_model=DashboardContextResourceGrantsView,
    operation_id="dashboard.patch_context_resource_grants",
)
async def patch_context_resource_grants_endpoint(
    request: Request,
    context_id: str,
    body: ContextResourceGrantsPatchRequest,
    services: ApplicationServicesDep,
    call: DashboardMutationContextDep,
) -> DashboardContextResourceGrantsView:
    return await invoke_application(
        request,
        services.context_settings.patch_resource_grants(
            call, ContextId(context_id), body
        ),
    )


@router.get(
    "/{context_id}/inferences/{inference_id}/permissions",
    response_model=DashboardContextPermissionsView,
)
async def read_inference_permissions_endpoint(
    request: Request,
    context_id: str,
    inference_id: str,
    services: ApplicationServicesDep,
) -> DashboardContextPermissionsView:
    call = request_call_context(request, source_plane=BoundarySourcePlane.DASHBOARD)
    return await invoke_application(
        request,
        services.context_settings.permissions(
            call, ContextId(context_id), InferenceAddress(inference_id)
        ),
    )


@router.patch(
    "/{context_id}/permissions", response_model=DashboardContextPermissionsView
)
async def patch_context_permissions_endpoint(
    request: Request,
    context_id: str,
    body: ContextPermissionsPatchRequest,
    services: ApplicationServicesDep,
    call: DashboardMutationContextDep,
) -> DashboardContextPermissionsView:
    return await invoke_application(
        request,
        services.context_settings.patch_permissions(call, ContextId(context_id), body),
    )


@router.post(
    "/{context_id}/task-permissions/revoke",
    response_model=DashboardTaskPermissionRevokeReceipt,
    operation_id="dashboard.revoke_task_permission",
)
async def revoke_context_task_permission_endpoint(
    request: Request,
    context_id: str,
    body: DashboardRevokeTaskPermissionRequest,
    services: ApplicationServicesDep,
    call: DashboardMutationContextDep,
) -> DashboardTaskPermissionRevokeReceipt:
    receipt = await invoke_application(
        request,
        services.context_settings.revoke_task_permission(
            call, ContextId(context_id), body.entry
        ),
    )
    return DashboardTaskPermissionRevokeReceipt(
        context_id=receipt.context_id,
        entry=receipt.entry,
        revoked=receipt.revoked,
    )
