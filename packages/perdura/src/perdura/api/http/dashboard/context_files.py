"""Dashboard Files transport with independent Context and Run read models."""

from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, File, HTTPException, Request, Response, UploadFile
from perdura.api.http.boundary import invoke_application, request_call_context
from perdura.api.http.deps import ApplicationServicesDep, DashboardMutationContextDep
from perdura.api.http.response_docs import (
    APPLICATION_PROBLEM_RESPONSES,
    BINARY_RESPONSE_DOCUMENTATION,
)
from perdura.app.application_boundary import BoundaryCallContext, BoundarySourcePlane
from perdura.contracts.dashboard.filesystem import (
    DashboardBackendDirectoryLevel,
    DashboardFileLinkRequest,
    DashboardFileLinkView,
    DashboardFilesystemRootsView,
    DashboardFilesystemTreeView,
    DashboardLocalFileOpenRequest,
    DashboardResourceUploadView,
    DashboardWorkspaceEvidenceView,
)
from perdura.contracts.public.filesystem.commands import FileUploadRequest
from perdura.contracts.public.filesystem.root import FilesystemRoot
from perdura.contracts.public.filesystem.tree import FileContent
from perdura.primitive.identities import ContextId, ResourceId, RunId, StepId

router = APIRouter(prefix="/ui-api/v1", responses=APPLICATION_PROBLEM_RESPONSES)


def _call(request: Request) -> BoundaryCallContext:
    return request_call_context(request, source_plane=BoundarySourcePlane.DASHBOARD)


def _content_response(view: FileContent) -> Response:
    return Response(
        content=view.content,
        media_type=view.media_type,
        headers={
            "Content-Security-Policy": "sandbox allow-scripts",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.post(
    "/filesystem/open", status_code=204, operation_id="dashboard.open_local_file"
)
async def open_local_file(
    request: Request,
    body: DashboardLocalFileOpenRequest,
    services: ApplicationServicesDep,
    context: DashboardMutationContextDep,
) -> Response:
    if getattr(request.state, "transport_kind", None) != "loopback":
        raise HTTPException(
            status_code=403,
            detail={
                "code": "forbidden",
                "message": "Open this file on the computer running Perdura.",
            },
        )
    await invoke_application(
        request, services.files.open_local_file(body.path, call_context=context.call)
    )
    return Response(status_code=204)


@router.post(
    "/contexts/{context_id}/files/links",
    response_model=tuple[DashboardFileLinkView, ...],
    operation_id="dashboard.resolve_message_links",
)
async def resolve_message_links(
    request: Request,
    context_id: str,
    body: DashboardFileLinkRequest,
    services: ApplicationServicesDep,
    run_id: str | None = None,
) -> tuple[DashboardFileLinkView, ...]:
    return await invoke_application(
        request,
        services.files.resolve_message_links(
            ContextId(context_id),
            body.destinations,
            run_id=None if run_id is None else RunId(run_id),
            call_context=_call(request),
        ),
    )


@router.get(
    "/filesystem/directories",
    response_model=DashboardBackendDirectoryLevel,
    operation_id="dashboard.filesystem_directories",
)
async def backend_directories(
    request: Request,
    services: ApplicationServicesDep,
    path: str | None = None,
) -> DashboardBackendDirectoryLevel:
    view = await invoke_application(
        request,
        services.files.list_backend_directories(
            None if path is None else Path(path), call_context=_call(request)
        ),
    )
    return DashboardBackendDirectoryLevel.model_validate(view.model_dump(mode="python"))


@router.get(
    "/contexts/{context_id}/files/roots", response_model=DashboardFilesystemRootsView
)
async def context_roots(
    request: Request, context_id: str, services: ApplicationServicesDep
) -> DashboardFilesystemRootsView:
    view = await invoke_application(
        request,
        services.files.roots(ContextId(context_id), call_context=_call(request)),
    )
    return DashboardFilesystemRootsView.model_validate(
        {**view.model_dump(), "run_id": None}
    )


@router.get(
    "/contexts/{context_id}/runs/{run_id}/files/roots",
    response_model=DashboardFilesystemRootsView,
)
async def run_roots(
    request: Request, context_id: str, run_id: str, services: ApplicationServicesDep
) -> DashboardFilesystemRootsView:
    view = await invoke_application(
        request,
        services.files.roots(
            ContextId(context_id), RunId(run_id), call_context=_call(request)
        ),
    )
    return DashboardFilesystemRootsView.model_validate(
        {**view.model_dump(), "run_id": RunId(run_id)}
    )


@router.get(
    "/contexts/{context_id}/files/tree", response_model=DashboardFilesystemTreeView
)
async def context_tree(
    request: Request,
    context_id: str,
    services: ApplicationServicesDep,
    root: FilesystemRoot = FilesystemRoot.WORKSPACE,
    path: str = "",
) -> DashboardFilesystemTreeView:
    view = await invoke_application(
        request,
        services.files.list_files(
            ContextId(context_id), root, path, call_context=_call(request)
        ),
    )
    return DashboardFilesystemTreeView.model_validate(
        {**view.model_dump(), "run_id": None}
    )


@router.get(
    "/contexts/{context_id}/runs/{run_id}/files/tree",
    response_model=DashboardFilesystemTreeView,
)
async def run_tree(
    request: Request,
    context_id: str,
    run_id: str,
    services: ApplicationServicesDep,
    root: FilesystemRoot = FilesystemRoot.WORKSPACE,
    path: str = "",
) -> DashboardFilesystemTreeView:
    view = await invoke_application(
        request,
        services.files.list_files(
            ContextId(context_id),
            root,
            path,
            run_id=RunId(run_id),
            call_context=_call(request),
        ),
    )
    return DashboardFilesystemTreeView.model_validate(
        {**view.model_dump(), "run_id": RunId(run_id)}
    )


@router.get(
    "/contexts/{context_id}/files/content",
    response_class=Response,
    responses=BINARY_RESPONSE_DOCUMENTATION,
)
async def context_content(
    request: Request,
    context_id: str,
    path: str,
    services: ApplicationServicesDep,
    root: FilesystemRoot = FilesystemRoot.WORKSPACE,
) -> Response:
    view = await invoke_application(
        request,
        services.files.read_file(
            ContextId(context_id), root, path, call_context=_call(request)
        ),
    )
    return _content_response(view)


@router.get(
    "/contexts/{context_id}/runs/{run_id}/files/content",
    response_class=Response,
    responses=BINARY_RESPONSE_DOCUMENTATION,
)
async def run_content(
    request: Request,
    context_id: str,
    run_id: str,
    path: str,
    services: ApplicationServicesDep,
    root: FilesystemRoot = FilesystemRoot.WORKSPACE,
) -> Response:
    view = await invoke_application(
        request,
        services.files.read_file(
            ContextId(context_id),
            root,
            path,
            run_id=RunId(run_id),
            call_context=_call(request),
        ),
    )
    return _content_response(view)


@router.get(
    "/contexts/{context_id}/resources/{resource_id}",
    response_class=Response,
    responses=BINARY_RESPONSE_DOCUMENTATION,
)
async def context_resource(
    request: Request,
    context_id: str,
    resource_id: str,
    services: ApplicationServicesDep,
) -> Response:
    view = await invoke_application(
        request,
        services.files.read_resource(
            ContextId(context_id), ResourceId(resource_id), call_context=_call(request)
        ),
    )
    return _content_response(view)


@router.get(
    "/contexts/{context_id}/runs/{run_id}/steps/{step_id}/files/evidence",
    response_model=DashboardWorkspaceEvidenceView,
)
async def evidence(
    request: Request,
    context_id: str,
    run_id: str,
    step_id: str,
    services: ApplicationServicesDep,
) -> DashboardWorkspaceEvidenceView:
    return await invoke_application(
        request,
        services.files.workspace_evidence(
            ContextId(context_id),
            RunId(run_id),
            StepId(step_id),
            call_context=_call(request),
        ),
    )


@router.post(
    "/contexts/{context_id}/upload", response_model=DashboardResourceUploadView
)
async def upload(
    request: Request,
    context_id: str,
    file: Annotated[UploadFile, File(...)],
    services: ApplicationServicesDep,
    context: DashboardMutationContextDep,
) -> DashboardResourceUploadView:
    view = await invoke_application(
        request,
        services.files.upload_context(
            ContextId(context_id),
            FileUploadRequest(
                filename=file.filename or "upload",
                content=await file.read(),
                media_type=file.content_type or "application/octet-stream",
            ),
            call_context=context,
        ),
    )
    return DashboardResourceUploadView.model_validate(view.model_dump())
