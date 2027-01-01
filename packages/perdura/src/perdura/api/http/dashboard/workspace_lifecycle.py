"""Dashboard operator list, read, archive, restore and delete for workspaces."""

from fastapi import APIRouter, Request
from perdura.api.http.boundary import invoke_application, request_call_context
from perdura.api.http.deps import ApplicationServicesDep, DashboardMutationContextDep
from perdura.api.http.response_docs import APPLICATION_PROBLEM_RESPONSES
from perdura.app.application_boundary import BoundarySourcePlane
from perdura.app.context_lifecycle_use_cases import ContextLifecycleReading
from perdura.contracts.dashboard.receipts import DashboardWorkspaceDirectoryView
from perdura.contracts.dashboard.workspace_lifecycle import (
    DashboardDamagedWorkspaceDeleteRequest,
    DashboardDamagedWorkspaceDeletionView,
    DashboardWorkspaceArchiveRequest,
    DashboardWorkspaceDeleteRequest,
    DashboardWorkspaceDeletionView,
    DashboardWorkspaceLifecycleView,
    DashboardWorkspaceRestoreRequest,
)
from perdura.primitive.identities import ContextId

router = APIRouter(
    prefix="/ui-api/v1", tags=["workspaces"], responses=APPLICATION_PROBLEM_RESPONSES
)


@router.post(
    "/workspaces/{workspace_id}:delete-damaged",
    response_model=DashboardDamagedWorkspaceDeletionView,
    operation_id="dashboard.workspaces.delete_damaged",
)
async def delete_damaged(
    request: Request,
    workspace_id: str,
    body: DashboardDamagedWorkspaceDeleteRequest,
    services: ApplicationServicesDep,
    call: DashboardMutationContextDep,
) -> DashboardDamagedWorkspaceDeletionView:
    deletion = await invoke_application(
        request,
        services.context_deletion.delete_damaged(
            call,
            ContextId(workspace_id),
            body.confirmed_workspace_id,
            body.acknowledge_retained_private_backup,
        ),
    )
    return DashboardDamagedWorkspaceDeletionView(
        workspace_id=deletion.context_id,
        deleted_context_ids=deletion.deleted_context_ids,
        backup_location=deletion.backup_location,
    )


def _lifecycle_view(
    reading: ContextLifecycleReading,
) -> DashboardWorkspaceLifecycleView:
    return DashboardWorkspaceLifecycleView(
        workspace_id=reading.context_id,
        revision=reading.revision,
        lifecycle=reading.lifecycle,
        cursor=reading.cursor,
    )


@router.get(
    "/workspaces",
    response_model=DashboardWorkspaceDirectoryView,
    operation_id="dashboard.workspaces.list",
)
async def list_workspaces(
    request: Request, application: ApplicationServicesDep, include_home: bool = False
) -> DashboardWorkspaceDirectoryView:
    call = request_call_context(request, source_plane=BoundarySourcePlane.DASHBOARD)
    return await invoke_application(
        request,
        application.contexts.read(
            call, application.contexts.queries.workspaces, include_home=include_home
        ),
    )


@router.get(
    "/workspaces/{workspace_id}/lifecycle",
    response_model=DashboardWorkspaceLifecycleView,
    operation_id="dashboard.workspaces.lifecycle",
)
async def lifecycle(
    request: Request,
    workspace_id: str,
    services: ApplicationServicesDep,
    wait_for_archived: bool = False,
) -> DashboardWorkspaceLifecycleView:
    reading = await invoke_application(
        request,
        services.context_lifecycle.read_workspace(
            request_call_context(request, source_plane=BoundarySourcePlane.DASHBOARD),
            ContextId(workspace_id),
            wait_for_archived=wait_for_archived,
        ),
    )
    return _lifecycle_view(reading)


@router.post(
    "/workspaces/{workspace_id}:archive",
    response_model=DashboardWorkspaceLifecycleView,
    operation_id="dashboard.workspaces.archive",
)
async def archive(
    request: Request,
    workspace_id: str,
    body: DashboardWorkspaceArchiveRequest,
    services: ApplicationServicesDep,
    call: DashboardMutationContextDep,
    wait_for_archived: bool = False,
) -> DashboardWorkspaceLifecycleView:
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
    response_model=DashboardWorkspaceDeletionView,
    operation_id="dashboard.workspaces.delete",
)
async def delete(
    request: Request,
    workspace_id: str,
    body: DashboardWorkspaceDeleteRequest,
    services: ApplicationServicesDep,
    call: DashboardMutationContextDep,
) -> DashboardWorkspaceDeletionView:
    del body
    deletion = await invoke_application(
        request, services.context_deletion.delete(call, ContextId(workspace_id))
    )
    return DashboardWorkspaceDeletionView(
        workspace_id=deletion.context_id,
        deleted_context_ids=deletion.deleted_context_ids,
    )


@router.post(
    "/workspaces/{workspace_id}:restore",
    response_model=DashboardWorkspaceLifecycleView,
    operation_id="dashboard.workspaces.restore",
)
async def restore(
    request: Request,
    workspace_id: str,
    body: DashboardWorkspaceRestoreRequest,
    services: ApplicationServicesDep,
    call: DashboardMutationContextDep,
) -> DashboardWorkspaceLifecycleView:
    reading = await invoke_application(
        request,
        services.context_lifecycle.restore(
            call, ContextId(workspace_id), body.expected_revision
        ),
    )
    return _lifecycle_view(reading)
