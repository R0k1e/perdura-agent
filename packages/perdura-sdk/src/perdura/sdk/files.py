"""Native Public files capability."""

from __future__ import annotations

from perdura.sdk._generated.client_types import (
    ClientCallOptions,
    FileContent,
    FileUploadRequest,
    IdempotencyKey,
)
from perdura.sdk._generated.models import (
    BackendDirectoryLevel,
    ContextId,
    FilesystemRoot,
    FilesystemRootsView,
    FilesystemTreeView,
    ResourceUploadResponse,
)
from perdura.sdk._generated.transport import GeneratedPublicTransport
from perdura.sdk._options import keyed_options, stamped_options
from perdura.sdk.errors import RemoteFailure
from returns.result import Result


class FileAPI:
    def __init__(
        self, backend: GeneratedPublicTransport, call_options: ClientCallOptions | None
    ) -> None:
        self._backend = backend
        self._options = call_options

    async def list_backend_directories(
        self, path: str | None = None
    ) -> Result[BackendDirectoryLevel, RemoteFailure]:
        return await self._backend.list_backend_directories(
            path, call_options=stamped_options(self._options)
        )

    async def upload(
        self, request: FileUploadRequest, *, idempotency_key: IdempotencyKey
    ) -> Result[ResourceUploadResponse, RemoteFailure]:
        return await self._backend.upload(
            request,
            context_id=None,
            call_options=keyed_options(self._options, idempotency_key),
        )

    async def upload_context(
        self,
        context_id: ContextId,
        request: FileUploadRequest,
        *,
        idempotency_key: IdempotencyKey,
    ) -> Result[ResourceUploadResponse, RemoteFailure]:
        return await self._backend.upload(
            request,
            context_id=context_id,
            call_options=keyed_options(self._options, idempotency_key),
        )

    async def roots(
        self, context_id: ContextId
    ) -> Result[FilesystemRootsView, RemoteFailure]:
        return await self._backend.roots(
            context_id, call_options=stamped_options(self._options)
        )

    async def list_files(
        self,
        context_id: ContextId,
        root: FilesystemRoot = FilesystemRoot.WORKSPACE,
        path: str = "",
    ) -> Result[FilesystemTreeView, RemoteFailure]:
        return await self._backend.tree(
            context_id,
            root,
            path,
            call_options=stamped_options(self._options),
        )

    async def read_file(
        self,
        context_id: ContextId,
        root: FilesystemRoot,
        path: str,
    ) -> Result[FileContent, RemoteFailure]:
        return await self._backend.content(
            context_id,
            root,
            path,
            call_options=stamped_options(self._options),
        )

    async def read_resource(
        self, context_id: ContextId, resource_id: str
    ) -> Result[FileContent, RemoteFailure]:
        return await self._backend.read_resource(
            context_id, resource_id, call_options=stamped_options(self._options)
        )
