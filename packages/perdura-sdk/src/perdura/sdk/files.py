"""Native Public files capability."""

from __future__ import annotations

from typing import Protocol

from perdura.sdk._generated.client_types import (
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
from perdura.sdk.errors import RemoteFailure
from returns.result import Result


class FileAPI(Protocol):
    async def list_backend_directories(
        self, path: str | None = None
    ) -> Result[BackendDirectoryLevel, RemoteFailure]: ...
    async def upload(
        self, request: FileUploadRequest, *, idempotency_key: IdempotencyKey
    ) -> Result[ResourceUploadResponse, RemoteFailure]: ...
    async def upload_context(
        self,
        context_id: ContextId,
        request: FileUploadRequest,
        *,
        idempotency_key: IdempotencyKey,
    ) -> Result[ResourceUploadResponse, RemoteFailure]: ...
    async def roots(
        self, context_id: ContextId
    ) -> Result[FilesystemRootsView, RemoteFailure]: ...
    async def list_files(
        self,
        context_id: ContextId,
        root: FilesystemRoot = FilesystemRoot.WORKSPACE,
        path: str = "",
    ) -> Result[FilesystemTreeView, RemoteFailure]: ...
    async def read_file(
        self,
        context_id: ContextId,
        root: FilesystemRoot,
        path: str,
    ) -> Result[FileContent, RemoteFailure]: ...
    async def read_resource(
        self, context_id: ContextId, resource_id: str
    ) -> Result[FileContent, RemoteFailure]: ...
