"""Public task permission listing and revocation transport."""

from __future__ import annotations

from fastapi import APIRouter, Request
from perdura.api.http.boundary import invoke_application, request_call_context
from perdura.api.http.deps import ApplicationServicesDep, PublicMutationContextDep
from perdura.api.http.response_docs import APPLICATION_PROBLEM_RESPONSES
from perdura.app.application_boundary import BoundarySourcePlane
from perdura.contracts.public.task_permissions import (
    PublicContextTaskPermissions,
    PublicTaskPermissionItem,
    PublicTaskPermissionsView,
    PublicTaskPermissionUnavailableContext,
    RevokeTaskPermissionRequest,
    TaskPermissionRevokeReceipt,
)
from perdura.primitive.identities import ContextId

router = APIRouter(
    prefix="/api/v1", tags=["permissions"], responses=APPLICATION_PROBLEM_RESPONSES
)


@router.get(
    "/task-permissions",
    response_model=PublicTaskPermissionsView,
    operation_id="permissions.list_task_permissions",
)
async def list_task_permissions(
    request: Request,
    services: ApplicationServicesDep,
) -> PublicTaskPermissionsView:
    listing = await invoke_application(
        request,
        services.context_settings.list_task_permissions(
            request_call_context(request, source_plane=BoundarySourcePlane.PUBLIC)
        ),
    )
    return PublicTaskPermissionsView(
        contexts=tuple(
            PublicContextTaskPermissions(
                context_id=group.context_id,
                display_name=group.display_name,
                layer=group.layer,
                parent_context_id=group.parent_context_id,
                workspace_context_id=group.workspace_context_id,
                entries=tuple(
                    PublicTaskPermissionItem(
                        entry=item.entry, granted_at=item.granted_at
                    )
                    for item in group.entries
                ),
            )
            for group in listing.contexts
        ),
        unavailable=tuple(
            PublicTaskPermissionUnavailableContext(
                context_id=item.context_id,
                title=item.title,
                opening=item.opening,
                unavailable_context_id=item.unavailable_context_id,
                cause=item.cause,
                failure=item.failure,
                plugins=item.plugins,
            )
            for item in listing.unavailable
        ),
    )


@router.post(
    "/contexts/{context_id}/task-permissions/revoke",
    response_model=TaskPermissionRevokeReceipt,
    operation_id="permissions.revoke_task_permission",
)
async def revoke_task_permission(
    request: Request,
    context_id: str,
    body: RevokeTaskPermissionRequest,
    services: ApplicationServicesDep,
    call: PublicMutationContextDep,
) -> TaskPermissionRevokeReceipt:
    receipt = await invoke_application(
        request,
        services.context_settings.revoke_task_permission(
            call, ContextId(context_id), body.entry
        ),
    )
    return TaskPermissionRevokeReceipt(
        context_id=receipt.context_id,
        entry=receipt.entry,
        revoked=receipt.revoked,
    )
