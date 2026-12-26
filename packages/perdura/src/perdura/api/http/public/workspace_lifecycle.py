"""Public operator list, read, archive, restore and delete for workspaces."""

from fastapi import APIRouter, Request
from perdura.api.http.boundary import invoke_application, request_call_context
from perdura.api.http.deps import ApplicationServicesDep, PublicMutationContextDep
from perdura.api.http.response_docs import APPLICATION_PROBLEM_RESPONSES
from perdura.app.application_boundary import BoundarySourcePlane
from perdura.app.context_lifecycle_use_cases import ContextLifecycleReading
from perdura.contracts.public.context_list import PublicUnavailableContext
from perdura.contracts.public.workspace_lifecycle import (
    PublicDamagedWorkspaceDeleteRequest,
    PublicDamagedWorkspaceDeletionView,
    PublicWorkspaceArchiveRequest,
    PublicWorkspaceDeleteRequest,
    PublicWorkspaceDeletionView,
    PublicWorkspaceLifecycleView,
    PublicWorkspaceListItem,
    PublicWorkspaceListView,
    PublicWorkspaceRestoreRequest,
)
from perdura.primitive.identities import ContextId

router = APIRouter(
    prefix="/api/v1", tags=["workspaces"], responses=APPLICATION_PROBLEM_RESPONSES
)


@router.post(
    "/workspaces/{workspace_id}:delete-damaged",
    response_model=PublicDamagedWorkspaceDeletionView,
    operation_id="workspaces.delete_damaged",
)
async def delete_damaged(
    request: Request,
    workspace_id: str,
    body: PublicDamagedWorkspaceDeleteRequest,
    services: ApplicationServicesDep,
    call: PublicMutationContextDep,
) -> PublicDamagedWorkspaceDeletionView:
    deletion = await invoke_application(
        request,
        services.context_deletion.delete_damaged(
            call,
            ContextId(workspace_id),
            body.confirmed_workspace_id,
            body.acknowledge_retained_private_backup,
        ),
    )
    return PublicDamagedWorkspaceDeletionView(
        workspace_id=deletion.context_id,
        deleted_context_ids=deletion.deleted_context_ids,
        backup_location=deletion.backup_location,
    )


def _lifecycle_view(reading: ContextLifecycleReading) -> PublicWorkspaceLifecycleView:
    return PublicWorkspaceLifecycleView(
        workspace_id=reading.context_id,
        revision=reading.revision,
        lifecycle=reading.lifecycle,
        cursor=reading.cursor,
    )


@router.get(
    "/workspaces",
    response_model=PublicWorkspaceListView,
    response_model_exclude_unset=True,
    operation_id="workspaces.list",
)
async def list_workspaces(
    request: Request, services: ApplicationServicesDep
) -> PublicWorkspaceListView:
    reading = await invoke_application(
        request,
        services.context_lifecycle.list_workspaces(
            request_call_context(request, source_plane=BoundarySourcePlane.PUBLIC)
        ),
    )
    items = tuple(
        PublicWorkspaceListItem(
            workspace_id=item.workspace_id,
            title=item.title,
            instructions=item.instructions,
            revision=item.revision,
            lifecycle=item.lifecycle,
            cursor=item.cursor,
        )
        for item in reading.items
    )
    if not reading.unavailable:
        return PublicWorkspaceListView(items=items)
    return PublicWorkspaceListView(
        items=items,
        unavailable=tuple(
            PublicUnavailableContext.model_validate(item, from_attributes=True)
            for item in reading.unavailable
        ),
    )


@router.get(
    "/workspaces/{workspace_id}/lifecycle",
    response_model=PublicWorkspaceLifecycleView,
    operation_id="workspaces.lifecycle",
)
async def lifecycle(
    request: Request,
    workspace_id: str,
    services: ApplicationServicesDep,
    wait_for_archived: bool = False,
) -> PublicWorkspaceLifecycleView:
    reading = await invoke_application(
        request,
        services.context_lifecycle.read_workspace(
            request_call_context(request, source_plane=BoundarySourcePlane.PUBLIC),
            ContextId(workspace_id),
            wait_for_archived=wait_for_archived,
        ),
    )
    return _lifecycle_view(reading)


@router.post(
    "/workspaces/{workspace_id}:archive",
    response_model=PublicWorkspaceLifecycleView,
    operation_id="workspaces.archive",
)
async def archive(
    request: Request,
    workspace_id: str,
    body: PublicWorkspaceArchiveRequest,
    services: ApplicationServicesDep,
    call: PublicMutationContextDep,
    wait_for_archived: bool = False,
) -> PublicWorkspaceLifecycleView:
    reading = await invoke_application(
        request,
        services.context_lifecycle.archive(
            call,
            ContextId(workspace_id),
            body.expected_revision,
            wait_for_archived=wait_for_archived,
        ),
    )
    return _lifecycle_view(reading)


@router.post(
    "/workspaces/{workspace_id}:delete",
    response_model=PublicWorkspaceDeletionView,
    operation_id="workspaces.delete",
)
async def delete(
    request: Request,
    workspace_id: str,
    body: PublicWorkspaceDeleteRequest,
    services: ApplicationServicesDep,
    call: PublicMutationContextDep,
) -> PublicWorkspaceDeletionView:
    del body
    deletion = await invoke_application(
        request, services.context_deletion.delete(call, ContextId(workspace_id))
    )
    return PublicWorkspaceDeletionView(
        workspace_id=deletion.context_id,
        deleted_context_ids=deletion.deleted_context_ids,
    )


@router.post(
    "/workspaces/{workspace_id}:restore",
    response_model=PublicWorkspaceLifecycleView,
    operation_id="workspaces.restore",
)
async def restore(
    request: Request,
    workspace_id: str,
    body: PublicWorkspaceRestoreRequest,
    services: ApplicationServicesDep,
    call: PublicMutationContextDep,
) -> PublicWorkspaceLifecycleView:
    reading = await invoke_application(
        request,
        services.context_lifecycle.restore(
            call, ContextId(workspace_id), body.expected_revision
        ),
    )
    return _lifecycle_view(reading)
