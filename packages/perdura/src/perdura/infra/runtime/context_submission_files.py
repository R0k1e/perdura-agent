"""Consume frozen publication bytes from the one prepared filesystem authority."""

import sys
from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass, field
from mimetypes import guess_type
from pathlib import Path
from typing import Protocol

from anyio import current_time
from perdura.abi.execution.context_operations import ContextCaller
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.filesystem_identity import FilesystemIdentity
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.plugin.permission import (
    FilesystemObjectExtent,
    PermissionUnavailableError,
    PermissionUnavailableReason,
)
from perdura.abi.plugin.resource import MediaType
from perdura.abi.resource_attachment import ResourceLocation, ResourceLocationRoot
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.context_execution_port import ContextExecutionAccess
from perdura.app.context_runtime_queries import ContextRuntimeQueries
from perdura.app.work_result_files import SubmissionFile
from perdura.infra.runtime.context_workspace import CurrentRunFilesystem
from perdura.infra.runtime.execution.host_execution_file_admission import (
    HostExecutionFileAdmission,
    filesystem_refusal_error,
)
from perdura.infra.runtime.filesystem_grant import grant_filesystem_route
from perdura.infra.runtime.sandbox.held_filesystem_view import (
    HeldFilesystemView,
    NativeFilesystemViews,
    NativeFilesystemViewUnavailable,
    require_published_storage,
)
from perdura.infra.runtime.sandbox.process import SandboxProcess
from perdura.kernel.context.file_permissions import CurrentFilePolicy
from perdura.kernel.context.filesystem import ContextFilesystemProjection
from perdura.kernel.context.operation_source import CodeRunCaller
from perdura.primitive.identities import ContextId, InstanceId, OccurredAt, RunId
from returns.result import Success


@dataclass(frozen=True)
class PreparedPublicationFile:
    """Bytes read from one authorized, namespace-bound source before release."""

    canonical_path: str
    name: str
    content: bytes = field(repr=False)
    media_type: MediaType
    location: ResourceLocation | None


class PublicationFileSource(Protocol):
    async def read_publication_held(
        self, caller: ContextCaller, path: str
    ) -> PreparedPublicationFile:
        """Select, authorize and read through the shared actual filesystem view."""
        ...


@dataclass(frozen=True)
class ContextSubmissionFileAccess:
    access: ContextExecutionAccess
    coordinator: ContextAdmissionCoordinator
    source: PublicationFileSource

    async def read_held(
        self, caller: ContextCaller | CodeRunCaller, path: str
    ) -> SubmissionFile:
        self.coordinator.require_held()
        if isinstance(caller, CodeRunCaller):
            raise PermissionError("Publication reader requires its actual active Step")
        state = await self.access.preparation_state(caller)
        if state.active_step(caller.run_id) is None:
            raise PermissionError("Publication reader requires its actual active Step")
        source = self.source
        prepared = await source.read_publication_held(caller, path)
        return SubmissionFile(
            name=prepared.name,
            content=prepared.content,
            media_type=prepared.media_type,
            location=prepared.location,
            canonical_path=prepared.canonical_path,
        )


@dataclass(frozen=True)
class NativePublicationFileSource:
    """Consume the same current held-file capability used by ordinary Step I/O."""

    access: ContextExecutionAccess
    coordinator: ContextAdmissionCoordinator
    configurations: ContextRuntimeQueries
    filesystems: CurrentRunFilesystem
    views: NativeFilesystemViews
    clock: Callable[[], OccurredAt]

    async def read_publication_held(
        self, caller: ContextCaller, path: str
    ) -> PreparedPublicationFile:
        self.coordinator.require_held()
        state = await self.access.preparation_state(caller)
        if state.active_step(caller.run_id) is None:
            raise PermissionError("Publication requires its active Step")
        operation = state.operations.require(caller.operation_id)
        step_id = state.operations.origin_step_id(operation)
        if (
            operation.context_id != caller.context_id
            or operation.run_id != caller.run_id
            or step_id is None
            or operation.deadline_at is None
        ):
            raise PermissionError("Publication requires its exact live Step operation")
        policy = await self.configurations.runtime_file_policy(state)
        try:
            executor = self.views.lookup_execution(
                policy.instance_id, caller.context_id, caller.run_id
            )
        except NativeFilesystemViewUnavailable as error:
            raise PermissionUnavailableError(
                (), reason=PermissionUnavailableReason.SOURCE_NOT_LIVE
            ) from error
        remaining = float(operation.deadline_at) - float(self.clock())
        if remaining <= 0:
            raise TimeoutError("Publication operation deadline has elapsed")
        context = await executor.build_context(
            operation_id=caller.operation_id,
            origin=operation.origin,
            step_id=step_id,
            deadline=LocalDeadline(current_time() + remaining),
        )
        if (
            context.instance_id != policy.instance_id
            or context.operation_origin != operation.origin
        ):
            raise PermissionError("Publication execution has another source identity")
        if (
            context.context_id,
            context.run_id,
            context.operation_id,
            context.step_id,
        ) != (caller.context_id, caller.run_id, caller.operation_id, step_id):
            raise PermissionError("Publication execution belongs to another caller")
        projection = await self.filesystems.authorized_projection_held(
            state.run(caller.run_id)
        )
        requested_path = Path(path)
        if not requested_path.is_absolute():
            # Use the Run's constructed native cwd, not its permission-object
            # identity path. The held view below proves the source and maps it
            # to canonical authority before any publication bytes are read.
            requested_path = projection.workdir / requested_path
        # Controlling another Context grants no file access: its private
        # storage is refused as unpublished Host storage, by the spelling
        # before any walk and by the resolved source after it, on every
        # platform, whatever the Task's own view shows of it.
        if not isinstance(context, HostExecutionFileAdmission):
            raise PermissionError("Publication requires its storage boundary")
        storage = await context.publication_storage()
        require_published_storage(storage, path, (str(requested_path),), is_write=False)
        try:
            async with context.filesystem_target(str(requested_path)) as (
                target,
                route,
            ):
                require_published_storage(
                    storage, path, (target.actual_path(route),), is_write=False
                )
                content = target.read_bytes(route, limit=sys.maxsize)
                return PreparedPublicationFile(
                    canonical_path=target.actual_path(route),
                    name=Path(path).name,
                    content=content,
                    media_type=MediaType(
                        guess_type(path)[0] or "application/octet-stream"
                    ),
                    location=submitted_location(target.identity, projection),
                )
        except NativeFilesystemViewUnavailable as error:
            raise PermissionUnavailableError(
                (), reason=PermissionUnavailableReason.SOURCE_NOT_LIVE
            ) from error


@dataclass(frozen=True)
class ManagedPublicationFileSource:
    process: SandboxProcess
    projection: ContextFilesystemProjection

    def call_files(self) -> AbstractContextManager["ManagedPublicationFileSource"]:
        return nullcontext(self)

    def lookup(
        self, instance_id: InstanceId, context_id: ContextId, run_id: RunId | None
    ) -> HeldFilesystemView:
        """The files the resident process of the calling code holds."""

        del instance_id, run_id
        if context_id != self.projection.context_id:
            raise PermissionError("The process holds the files of another Context")
        return self.process.publication_view()[0]

    def read(self, path: str, policy: CurrentFilePolicy) -> PreparedPublicationFile:
        """Freeze bytes through the live CodeRun process's held namespace."""
        if policy.context_id != self.projection.context_id:
            raise PermissionError("Publication file policy belongs to another Context")
        view, storage = self.process.publication_view()
        requested = self.projection.workdir / Path(path)
        require_published_storage(storage, path, (str(requested),), is_write=False)
        target = view.prepare_target(str(requested), FilesystemObjectExtent.EXACT)
        try:
            result = grant_filesystem_route(
                policy,
                target,
                required_access=FileAccess.READ_ONLY,
                extent=FilesystemObjectExtent.EXACT,
                ownership=view.ownership,
                revision=policy,
            )
            if not isinstance(result, Success):
                raise filesystem_refusal_error(result.failure())
            grant = result.unwrap()
            try:
                actual_path = target.actual_path(grant.route)
                require_published_storage(storage, path, (actual_path,), is_write=False)
                return PreparedPublicationFile(
                    canonical_path=actual_path,
                    name=Path(path).name,
                    content=target.read_bytes(grant.route, limit=sys.maxsize),
                    media_type=MediaType(
                        guess_type(path)[0] or "application/octet-stream"
                    ),
                    location=submitted_location(target.identity, self.projection),
                )
            finally:
                grant.lease.end()
        finally:
            target.close()


def submitted_location(
    identity: FilesystemIdentity, projection: ContextFilesystemProjection
) -> ResourceLocation | None:
    """Project an already proven canonical source into the operator Files view."""
    candidate = Path(identity.path)
    sources = projection.source_bindings(identity.instance_id, resolve=Path.resolve)
    roots = (
        (ResourceLocationRoot.AGENT, projection.shared_root),
        (ResourceLocationRoot.WORKSPACE, projection.workdir),
        (ResourceLocationRoot.USER, projection.user_root),
    )
    located = tuple(
        (kind, binding)
        for kind, native_root in roots
        for binding in sources
        if binding.native_root == native_root
        and identity.instance_id == binding.identity.instance_id
        and identity.namespace is binding.identity.namespace
        and identity.owner_context_id == binding.identity.owner_context_id
    )
    for kind, source in sorted(
        located, key=lambda item: len(Path(item[1].identity.path).parts), reverse=True
    ):
        logical_root = Path(source.identity.path)
        if candidate.is_relative_to(logical_root) and candidate != logical_root:
            return ResourceLocation(
                context_id=projection.context_id,
                root=kind,
                path=candidate.relative_to(logical_root).as_posix(),
            )
    return None
