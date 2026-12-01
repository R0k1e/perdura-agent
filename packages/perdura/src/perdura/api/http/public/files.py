"""Public global-file transport."""

from fastapi import APIRouter, Request, UploadFile
from perdura.api.http.boundary import invoke_application
from perdura.api.http.deps import ApplicationServicesDep, PublicMutationContextDep
from perdura.api.http.response_docs import APPLICATION_PROBLEM_RESPONSES
from perdura.contracts.public.filesystem.commands import (
    FileUploadRequest,
    ResourceUploadResponse,
)

router = APIRouter(
    prefix="/api/v1", tags=["files"], responses=APPLICATION_PROBLEM_RESPONSES
)


@router.post(
    "/files/upload",
    response_model=ResourceUploadResponse,
    operation_id="files.upload",
)
async def upload_file(
    request: Request,
    file: UploadFile,
    services: ApplicationServicesDep,
    context: PublicMutationContextDep,
) -> ResourceUploadResponse:
    content = await file.read()
    upload = FileUploadRequest(
        filename=file.filename or "",
        content=content,
        media_type=file.content_type or "application/octet-stream",
    )
    return await invoke_application(
        request,
        services.files.upload_instance(
            upload,
            call_context=context,
        ),
    )


__all__ = ["router"]
