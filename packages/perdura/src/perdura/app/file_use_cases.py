"""Native Context and Run filesystem reads, resource upload."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from enum import StrEnum, unique
from functools import partial
from mimetypes import guess_type
from pathlib import Path
from typing import Protocol
from urllib.parse import unquote

from anyio import to_thread
from perdura.abi.execution.workdir import (
    FileAccess,
    attachment_basename,
)
from perdura.abi.plugin.resource import MediaType
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundaryError,
    BoundaryProblem,
    ForbiddenBoundaryError,
    MutationCallContext,
    NotFoundBoundaryError,
    ValidationBoundaryError,
    boundary_result,
    boundary_result_passthrough,
)
from perdura.app.code_run_facts import require_code_run
from perdura.app.code_run_files import code_run_files_view
from perdura.app.plugin.catalog import PluginCatalogRuntime
from perdura.app.resource_use_cases import ResourceApplicationService
from perdura.contracts.dashboard.code_runs import DashboardCodeRunFilesView
from perdura.contracts.dashboard.filesystem import (
    DashboardFileLinkView,
)
from perdura.contracts.messaging.cursor import encode_message_log_cursor
from perdura.contracts.public.filesystem.browse import BackendDirectoryLevel
from perdura.contracts.public.filesystem.commands import (
    FileUploadRequest,
    ResourceUploadResponse,
)
from perdura.contracts.public.filesystem.root import (
    FilesystemRoot,
    FilesystemRootsView,
    FilesystemRootView,
)
from perdura.contracts.public.filesystem.tree import (
    FileContent,
    FilesystemTreeView,
    FileTreeNode,
)
from perdura.kernel.context.filesystem import (
    ContextFilesystemProjection,
    ContextFilesystemRoots,
    build_context_filesystem_projection,
)
from perdura.kernel.context.resolution import ResolvedContext
from perdura.kernel.context.state import ContextState
from perdura.kernel.legacy.runs import run_by_id
from perdura.kernel.messaging.message_log import CommandCommitReceipt
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    InferenceAddress,
    OccurredAt,
    ResourceId,
    RunId,
)
from pydantic import BaseModel, ConfigDict, Field
from returns.result import Failure, Result, Success

_MAX_READ_BYTES = 1_048_576


class FileRuntime(PluginCatalogRuntime, Protocol):
    async def snapshot(
        self, call_context: BoundaryCallContext, context_id: ContextId
    ) -> ContextState: ...
    async def current(
        self, call_context: BoundaryCallContext, context_id: ContextId
    ) -> ContextState: ...

    def context_resource_service(
        self, context_id: ContextId
    ) -> ResourceApplicationService: ...
    def hold(self) -> AbstractAsyncContextManager[None]: ...
    async def require_context_access_held(self, context_id: ContextId) -> None: ...
    async def configuration_for(
        self, state: ContextState, run_id: InferenceAddress | None = None
    ) -> ResolvedContext: ...
    async def configuration_for_held(
        self, state: ContextState, run_id: InferenceAddress | None = None
    ) -> ResolvedContext: ...
    def filesystem_roots(
        self, context_id: ContextId, run_id: InferenceAddress | None = None
    ) -> ContextFilesystemRoots: ...
    async def read_command_receipt(
        self,
        call_context: BoundaryCallContext,
        context_id: ContextId,
        command_id: CommandId,
    ) -> CommandCommitReceipt | None: ...


class BackendFileAccess(Protocol):
    """Read access to every filesystem root the backend host process can see.

    Covers unconfined backend host directory browsing (`list_backend_directories`,
    used to pick a Mount source) and confined reads below one caller-selected root
    (`list_files`/`read_file`), where that root may be a Context's or Run's workspace,
    User, Workspace, or Agent root - any `FilesystemRoot` kind.
    """

    def open_local_file(self, path: Path) -> Result[None, BackendFileReadFailure]: ...

    def list_backend_directories(
        self,
        path: Path | None,
    ) -> Result[BackendDirectoryLevel, BackendFileReadFailure]: ...

    def list_files(
        self, root: Path, relative_dir: str
    ) -> Result[list[FileTreeNode], BackendFileReadFailure]: ...

    def search_files(
        self,
        root: Path,
        query: str,
        *,
        limit: int,
        candidate_limit: int,
    ) -> Result[FileSearchPage, BackendFileReadFailure]: ...

    def read_file(
        self,
        root: Path,
        relative_path: str,
        *,
        max_bytes: int,
    ) -> Result[bytes, BackendFileReadFailure]: ...


@unique
class BackendFileReadFailureKind(StrEnum):
    FORBIDDEN = "forbidden"
    INVALID_PATH = "invalid_path"
    NOT_FOUND = "not_found"
    NOT_DIRECTORY = "not_directory"
    TOO_LARGE = "too_large"


class FileSearchPage(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    nodes: tuple[FileTreeNode, ...]
    examined: int = Field(ge=0)
    incomplete: bool


class ContextFileMatch(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    root: FilesystemRoot
    actual_path: Path
    node: FileTreeNode


class ContextFileSearch(BaseModel):
    """Matches in a Context's own roots; `directories` are the roots searched."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    matches: tuple[ContextFileMatch, ...]
    directories: tuple[Path, ...]
    examined: int = Field(ge=0)
    incomplete: bool


class BackendFileReadFailure(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: BackendFileReadFailureKind
    message: str


def _backend_read_error(error: BackendFileReadFailure) -> BoundaryError:
    problem = BoundaryProblem(message=error.message)
    if error.kind is BackendFileReadFailureKind.FORBIDDEN:
        return ForbiddenBoundaryError(problem=problem)
    if error.kind is BackendFileReadFailureKind.NOT_FOUND:
        return NotFoundBoundaryError(problem=problem)
    if error.kind in {
        BackendFileReadFailureKind.INVALID_PATH,
        BackendFileReadFailureKind.NOT_DIRECTORY,
    }:
        return ValidationBoundaryError(problem=problem)
    return ValidationBoundaryError(problem=problem)


class FileApplicationService(Protocol):
    async def open_local_file(
        self, path: Path, *, call_context: BoundaryCallContext
    ) -> Result[None, BoundaryError]: ...
    async def resolve_message_links(
        self,
        context_id: ContextId,
        destinations: tuple[str, ...],
        *,
        inference_id: InferenceAddress | None,
        call_context: BoundaryCallContext,
    ) -> Result[tuple[DashboardFileLinkView, ...], BoundaryError]: ...

    async def list_backend_directories(
        self, path: Path | None, *, call_context: BoundaryCallContext
    ) -> Result[BackendDirectoryLevel, BoundaryError]: ...
    async def roots(
        self,
        context_id: ContextId,
        inference_id: InferenceAddress | None = None,
        *,
        call_context: BoundaryCallContext,
    ) -> Result[FilesystemRootsView, BoundaryError]: ...
    async def list_files(
        self,
        context_id: ContextId,
        root: FilesystemRoot,
        path: str,
        *,
        inference_id: InferenceAddress | None = None,
        call_context: BoundaryCallContext,
    ) -> Result[FilesystemTreeView, BoundaryError]: ...
    async def search_context_files(
        self,
        context_id: ContextId,
        query: str,
        *,
        exclude: frozenset[Path],
        limit: int,
        candidate_limit: int,
        call_context: BoundaryCallContext,
    ) -> Result[ContextFileSearch, BoundaryError]: ...

    async def read_file(
        self,
        context_id: ContextId,
        root: FilesystemRoot,
        path: str,
        *,
        inference_id: InferenceAddress | None = None,
        call_context: BoundaryCallContext,
    ) -> Result[FileContent, BoundaryError]: ...
    async def upload_instance(
        self, request: FileUploadRequest, *, call_context: MutationCallContext
    ) -> Result[ResourceUploadResponse, BoundaryError]: ...
    async def upload_context(
        self,
        context_id: ContextId,
        request: FileUploadRequest,
        *,
        call_context: MutationCallContext,
    ) -> Result[ResourceUploadResponse, BoundaryError]: ...
    async def code_run_files(
        self,
        context_id: ContextId,
        code_run_id: str,
        *,
        call_context: BoundaryCallContext,
    ) -> Result[DashboardCodeRunFilesView, BoundaryError]: ...

    async def read_resource(
        self,
        context_id: ContextId,
        resource_id: ResourceId,
        *,
        call_context: BoundaryCallContext,
    ) -> Result[FileContent, BoundaryError]: ...


class FileUseCases:
    def __init__(
        self,
        *,
        runtime: FileRuntime,
        clock: Callable[[], OccurredAt],
        backend_files: BackendFileAccess,
    ) -> None:
        self._runtime = runtime
        self._clock = clock
        self._backend_files = backend_files

    async def open_local_file(
        self, path: Path, *, call_context: BoundaryCallContext
    ) -> Result[None, BoundaryError]:
        async def open_file() -> Result[None, BoundaryError]:
            if call_context.principal_id is None:
                raise PermissionError(
                    "Opening a local file requires an authenticated operator"
                )
            if not path.is_absolute():
                raise ValueError("An absolute file path is required")
            result = await to_thread.run_sync(self._backend_files.open_local_file, path)
            return (
                Failure(_backend_read_error(result.failure()))
                if isinstance(result, Failure)
                else Success(None)
            )

        return await boundary_result_passthrough(open_file)

    async def resolve_message_links(
        self,
        context_id: ContextId,
        destinations: tuple[str, ...],
        *,
        inference_id: InferenceAddress | None,
        call_context: BoundaryCallContext,
    ) -> Result[tuple[DashboardFileLinkView, ...], BoundaryError]:
        async def read() -> tuple[DashboardFileLinkView, ...]:
            _, projection = await self._filesystem(
                call_context, context_id, inference_id
            )

            def resolve() -> tuple[DashboardFileLinkView, ...]:
                roots = (
                    (FilesystemRoot.WORKSPACE, projection.workdir.resolve()),
                    (FilesystemRoot.AGENT, projection.shared_root.resolve()),
                    (FilesystemRoot.USER, projection.user_root.resolve()),
                )
                links: list[DashboardFileLinkView] = []
                for destination in destinations:
                    decoded = unquote(destination)
                    requested = Path(
                        decoded + "index.md" if decoded.endswith("/") else decoded
                    )
                    target = (projection.workdir / requested).resolve()
                    location = next(
                        (
                            (root, target.relative_to(source).as_posix())
                            for root, source in roots
                            if target.is_relative_to(source)
                        ),
                        None,
                    )
                    # A destination outside Files is only a link when it names
                    # something on this Host; otherwise it resolves to nothing.
                    if location is None and not target.exists():
                        continue
                    links.append(
                        DashboardFileLinkView(
                            destination=destination,
                            root=None if location is None else location[0],
                            path=str(target) if location is None else location[1],
                        )
                    )
                return tuple(links)

            return await to_thread.run_sync(resolve)

        return await boundary_result(read)

    async def list_backend_directories(
        self, path: Path | None, *, call_context: BoundaryCallContext
    ) -> Result[BackendDirectoryLevel, BoundaryError]:
        async def read() -> Result[BackendDirectoryLevel, BoundaryError]:
            if call_context.principal_id is None:
                raise PermissionError(
                    "Filesystem browsing requires an authenticated operator"
                )
            result = self._backend_files.list_backend_directories(path)
            return (
                Failure(_backend_read_error(result.failure()))
                if isinstance(result, Failure)
                else Success(result.unwrap())
            )

        return await boundary_result_passthrough(read)

    async def _filesystem(
        self,
        call_context: BoundaryCallContext,
        context_id: ContextId,
        inference_id: InferenceAddress | None = None,
    ) -> tuple[ContextState, ContextFilesystemProjection]:
        # Roots follow the selected immutable configuration, or current declarations.
        state = await self._runtime.current(call_context, context_id)
        legacy_run_id = None
        if inference_id is not None:
            admission = state.code_runs.inference_for_public_id(inference_id)
            legacy_run_id = (
                run_by_id(state, RunId(str(inference_id))).invocation.run_id
                if admission is None
                else admission.origin.run_id
            )
        configuration = await self._runtime.configuration_for(state, inference_id)
        workspace_owner = (
            configuration.workspace_id or configuration.lineage[0].context_id
        )
        workspace_roots = self._runtime.filesystem_roots(workspace_owner)
        user_roots = self._runtime.filesystem_roots(configuration.lineage[0].context_id)
        projection = build_context_filesystem_projection(
            context_id=context_id,
            run_id=legacy_run_id,
            roots=ContextFilesystemRoots(
                workspace=workspace_roots.workspace,
                shared=self._runtime.filesystem_roots(context_id).shared,
                workspace_namespace=workspace_roots.workspace_namespace,
                workspace_owner_context_id=workspace_roots.workspace_owner_context_id,
            ),
            user_root=user_roots.workspace,
            user_owner_context_id=user_roots.workspace_owner_context_id,
            user_namespace=user_roots.workspace_namespace,
        )
        return state, projection

    async def projection(
        self,
        call_context: BoundaryCallContext,
        context_id: ContextId,
        inference_id: InferenceAddress | None = None,
    ) -> ContextFilesystemProjection:
        _, projection = await self._filesystem(call_context, context_id, inference_id)
        return projection

    async def roots(
        self,
        context_id: ContextId,
        inference_id: InferenceAddress | None = None,
        *,
        call_context: BoundaryCallContext,
    ) -> Result[FilesystemRootsView, BoundaryError]:
        async def read() -> FilesystemRootsView:
            state, projection = await self._filesystem(
                call_context, context_id, inference_id
            )
            return FilesystemRootsView(
                context_id=context_id,
                cursor=encode_message_log_cursor(state.log_position),
                observed_at=self._clock(),
                roots=(
                    FilesystemRootView(
                        root=FilesystemRoot.WORKSPACE,
                        access=projection.workspace_access,
                    ),
                    FilesystemRootView(
                        root=FilesystemRoot.AGENT, access=FileAccess.READ_WRITE
                    ),
                    FilesystemRootView(
                        root=FilesystemRoot.USER,
                        access=projection.resolve(projection.user_root).access,
                    ),
                ),
            )

        return await boundary_result(read)

    async def list_files(
        self,
        context_id: ContextId,
        root: FilesystemRoot,
        path: str,
        *,
        inference_id: InferenceAddress | None = None,
        call_context: BoundaryCallContext,
    ) -> Result[FilesystemTreeView, BoundaryError]:
        async def read() -> Result[FilesystemTreeView, BoundaryError]:
            state, projection = await self._filesystem(
                call_context, context_id, inference_id
            )
            result = self._backend_files.list_files(_files_root(projection, root), path)
            return (
                Failure(_backend_read_error(result.failure()))
                if isinstance(result, Failure)
                else Success(
                    FilesystemTreeView(
                        context_id=context_id,
                        cursor=encode_message_log_cursor(state.log_position),
                        observed_at=self._clock(),
                        nodes=tuple(result.unwrap()),
                    )
                )
            )

        return await boundary_result_passthrough(read)

    async def search_context_files(
        self,
        context_id: ContextId,
        query: str,
        *,
        exclude: frozenset[Path],
        limit: int,
        candidate_limit: int,
        call_context: BoundaryCallContext,
    ) -> Result[ContextFileSearch, BoundaryError]:
        """Search the Context's workspace and Agent directories once each."""

        async def read() -> Result[ContextFileSearch, BoundaryError]:
            if not query.strip() or limit < 1 or candidate_limit < 1:
                raise ValueError("File search requires a query and positive limits")
            _state, projection = await self._filesystem(call_context, context_id)
            matches: list[ContextFileMatch] = []
            searched: list[Path] = []
            examined = 0
            incomplete = False
            for root in (FilesystemRoot.WORKSPACE, FilesystemRoot.AGENT):
                directory = _files_root(projection, root)
                if directory in exclude or directory in searched:
                    continue
                if examined == candidate_limit:
                    incomplete = True
                    break
                searched.append(directory)
                result = await to_thread.run_sync(
                    partial(
                        self._backend_files.search_files,
                        directory,
                        query,
                        limit=limit,
                        candidate_limit=candidate_limit - examined,
                    )
                )
                if isinstance(result, Failure):
                    if result.failure().kind is BackendFileReadFailureKind.NOT_FOUND:
                        # A root nothing has written yet holds no file.
                        continue
                    return Failure(_backend_read_error(result.failure()))
                page = result.unwrap()
                examined += page.examined
                incomplete = incomplete or page.incomplete
                matches.extend(
                    ContextFileMatch(
                        root=root, actual_path=directory / node.path, node=node
                    )
                    for node in page.nodes
                )
            return Success(
                ContextFileSearch(
                    matches=tuple(matches),
                    directories=tuple(searched),
                    examined=examined,
                    incomplete=incomplete,
                )
            )

        return await boundary_result_passthrough(read)

    async def read_file(
        self,
        context_id: ContextId,
        root: FilesystemRoot,
        path: str,
        *,
        inference_id: InferenceAddress | None = None,
        call_context: BoundaryCallContext,
    ) -> Result[FileContent, BoundaryError]:
        async def read() -> Result[FileContent, BoundaryError]:
            projection = await self.projection(call_context, context_id, inference_id)
            result = self._backend_files.read_file(
                _files_root(projection, root),
                path,
                max_bytes=_MAX_READ_BYTES,
            )
            return (
                Failure(_backend_read_error(result.failure()))
                if isinstance(result, Failure)
                else Success(
                    FileContent(
                        content=result.unwrap(),
                        media_type=guess_type(path)[0] or "application/octet-stream",
                    )
                )
            )

        return await boundary_result_passthrough(read)

    async def upload_instance(
        self, request: FileUploadRequest, *, call_context: MutationCallContext
    ) -> Result[ResourceUploadResponse, BoundaryError]:
        async def upload() -> ResourceUploadResponse:
            if call_context.call.principal_id is None:
                raise PermissionError(
                    "Resource upload requires an authenticated operator"
                )
            return await self._upload(
                self._runtime.instance_resource_service(), request, call_context
            )

        return await boundary_result(upload)

    async def upload_context(
        self,
        context_id: ContextId,
        request: FileUploadRequest,
        *,
        call_context: MutationCallContext,
    ) -> Result[ResourceUploadResponse, BoundaryError]:
        async def upload() -> ResourceUploadResponse:
            async with self._runtime.hold():
                await self._runtime.snapshot(call_context.call, context_id)
                await self._runtime.require_context_access_held(context_id)
                return await self._upload(
                    self._runtime.context_resource_service(context_id),
                    request,
                    call_context,
                )

        return await boundary_result(upload)

    async def _upload(
        self,
        service: ResourceApplicationService,
        request: FileUploadRequest,
        call_context: MutationCallContext,
    ) -> ResourceUploadResponse:
        if not request.content:
            raise ValueError("Empty file upload")
        resource_id = await service.register(
            idempotency_key=call_context.idempotency_key,
            data=request.content,
            media_type=MediaType(request.media_type),
            occurred_at=self._clock(),
        )
        return ResourceUploadResponse(
            resource_id=resource_id,
            filename=attachment_basename(request.filename or "upload"),
        )

    async def code_run_files(
        self,
        context_id: ContextId,
        code_run_id: str,
        *,
        call_context: BoundaryCallContext,
    ) -> Result[DashboardCodeRunFilesView, BoundaryError]:
        async def read() -> DashboardCodeRunFilesView:
            state = await self._runtime.snapshot(call_context, context_id)
            fact = require_code_run(state, code_run_id)
            return code_run_files_view(
                state,
                fact,
                await self._runtime.configuration_for(state, fact.inference_id),
                await self.projection(call_context, context_id, fact.inference_id),
            )

        return await boundary_result(read)

    async def read_resource(
        self,
        context_id: ContextId,
        resource_id: ResourceId,
        *,
        call_context: BoundaryCallContext,
    ) -> Result[FileContent, BoundaryError]:
        async def read() -> FileContent:
            state = await self._runtime.snapshot(call_context, context_id)
            service = self._runtime.context_resource_service(context_id)
            record = state.resources.require(resource_id)
            return FileContent(
                content=await to_thread.run_sync(service.read, resource_id),
                media_type=str(record.media_type),
            )

        return await boundary_result(read)


def _files_root(projection: ContextFilesystemProjection, root: FilesystemRoot) -> Path:
    return {
        FilesystemRoot.WORKSPACE: projection.workdir,
        FilesystemRoot.AGENT: projection.shared_root,
        FilesystemRoot.USER: projection.user_root,
    }[root]


__all__ = [
    "BackendFileAccess",
    "BackendFileReadFailure",
    "BackendFileReadFailureKind",
    "ContextFileMatch",
    "ContextFileSearch",
    "FileApplicationService",
    "FileRuntime",
    "FileUseCases",
]
