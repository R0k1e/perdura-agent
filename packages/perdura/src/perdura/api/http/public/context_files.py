"""Public Files transport over durable Context targets."""

from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, File, Request, Response, UploadFile
from perdura.api.http.boundary import invoke_application, request_call_context
from perdura.api.http.deps import ApplicationServicesDep, PublicMutationContextDep
from perdura.api.http.response_docs import (
    APPLICATION_PROBLEM_RESPONSES,
    BINARY_RESPONSE_DOCUMENTATION,
)
from perdura.app.application_boundary import BoundaryCallContext, BoundarySourcePlane
from perdura.contracts.public.filesystem.browse import BackendDirectoryLevel
from perdura.contracts.public.filesystem.commands import (
    FileUploadRequest,
    ResourceUploadResponse,
)
from perdura.contracts.public.filesystem.root import FilesystemRoot, FilesystemRootsView
from perdura.contracts.public.filesystem.tree import FilesystemTreeView
from perdura.primitive.identities import ContextId, ResourceId

router = APIRouter(
    prefix="/api/v1", tags=["files"], responses=APPLICATION_PROBLEM_RESPONSES
)


def _call(request: Request) -> BoundaryCallContext:
    return request_call_context(request, source_plane=BoundarySourcePlane.PUBLIC)


@router.get("/filesystem/directories", response_model=BackendDirectoryLevel)
async def backend_directories(
    request: Request, services: ApplicationServicesDep, path: str | None = None
) -> BackendDirectoryLevel:
    return await invoke_application(
        request,
        services.files.list_backend_directories(
            None if path is None else Path(path), call_context=_call(request)
        ),
    )


@router.get("/contexts/{context_id}/files/roots", response_model=FilesystemRootsView)
async def context_roots(
    request: Request, context_id: str, services: ApplicationServicesDep
) -> FilesystemRootsView:
    return await invoke_application(
        request,
        services.files.roots(ContextId(context_id), call_context=_call(request)),
    )


@router.get("/contexts/{context_id}/files/tree", response_model=FilesystemTreeView)
async def context_tree(
    request: Request,
    context_id: str,
    services: ApplicationServicesDep,
    root: FilesystemRoot = FilesystemRoot.WORKSPACE,
    path: str = "",
) -> FilesystemTreeView:
    return await invoke_application(
        request,
        services.files.list_files(
            ContextId(context_id), root, path, call_context=_call(request)
        ),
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
    content = await invoke_application(
        request,
        services.files.read_file(
            ContextId(context_id), root, path, call_context=_call(request)
        ),
    )
    return Response(content=content.content, media_type=content.media_type)


@router.post("/contexts/{context_id}/upload", response_model=ResourceUploadResponse)
async def upload(
    request: Request,
    context_id: str,
    file: Annotated[UploadFile, File(...)],
    services: ApplicationServicesDep,
    context: PublicMutationContextDep,
) -> ResourceUploadResponse:
    return await invoke_application(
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


@router.get(
    "/contexts/{context_id}/resources/{resource_id}",
    response_class=Response,
    responses=BINARY_RESPONSE_DOCUMENTATION,
)
async def resource(
    request: Request,
    context_id: str,
    resource_id: str,
    services: ApplicationServicesDep,
) -> Response:
    content = await invoke_application(
        request,
        services.files.read_resource(
            ContextId(context_id), ResourceId(resource_id), call_context=_call(request)
        ),
    )
    return Response(content=content.content, media_type=content.media_type)
