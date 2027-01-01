"""Consume frozen publication bytes from the one prepared filesystem authority."""

import sys
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass, field
from mimetypes import guess_type
from pathlib import Path

from perdura.abi.execution.filesystem_identity import FilesystemIdentity
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.plugin.access_level import FilesystemObjectExtent
from perdura.abi.plugin.permission import PermissionDeniedError
from perdura.abi.plugin.resource import MediaType
from perdura.abi.resource_attachment import ResourceLocation, ResourceLocationRoot
from perdura.infra.runtime.execution.host_execution_file_admission import (
    filesystem_refusal_error,
)
from perdura.infra.runtime.filesystem_grant import grant_filesystem_route
from perdura.infra.runtime.sandbox.held_filesystem_view import (
    HeldFilesystemView,
    require_published_storage,
)
from perdura.infra.runtime.sandbox.process import SandboxProcess
from perdura.kernel.context.file_permissions import CurrentFilePolicy
from perdura.kernel.context.filesystem import ContextFilesystemProjection
from perdura.primitive.identities import ContextId, InstanceId, RunId
from returns.result import Success


@dataclass(frozen=True)
class PreparedPublicationFile:
    """Bytes read from one authorized, namespace-bound source before release."""

    canonical_path: str
    name: str
    content: bytes = field(repr=False)
    media_type: MediaType
    location: ResourceLocation | None


def unpermitted_read(path: str) -> PermissionDeniedError:
    """The refusal of a file that a call may not read without an approval.

    The call may have been approved before the permission changed. The refusal
    names no requirement: that would ask the person a second time.
    """

    return PermissionDeniedError(
        (),
        refusal=f"Reading {path} is not permitted now without the "
        "person's approval, so the call did nothing.",
    )


def protected_by_policy(path: Path, policy: CurrentFilePolicy) -> bool:
    """Whether the sandbox setting protects a path, and not Host storage."""

    lineage = policy.lineage
    private = lineage.instance_private_root
    return any(path.is_relative_to(root) for root in lineage.protected_read_roots) and (
        private is None or not path.is_relative_to(private)
    )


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
                refusal = result.failure()
                if refusal.approval is not None:
                    raise unpermitted_read(path)
                raise filesystem_refusal_error(refusal)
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
