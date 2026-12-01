"""Derive the three directory capabilities from Context ownership."""

from __future__ import annotations

from collections.abc import Callable
from enum import StrEnum, unique
from pathlib import Path
from typing import Self

from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.reference_input import REFERENCE_INPUTS_DIRECTORY
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.plugin.permission import (
    FilesystemObjectExtent,
    PermissionLevel,
    PermissionRequirement,
)
from perdura.kernel.context.filesystem_sources import (
    FilesystemSourceBinding,
    FilesystemSourceRegistry,
    source_binding,
)
from perdura.primitive.identities import ContextId, InstanceId, RunId
from pydantic import BaseModel, ConfigDict, model_validator


@unique
class ContextProjectionRoot(StrEnum):
    WORKSPACE = "workspace"
    USER = "user"
    AGENT = "agent"


class ResolvedContextPath(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    requested_path: Path
    root: ContextProjectionRoot
    source: Path
    access: FileAccess


class ContextFilesystemProjection(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    run_id: RunId | None
    workdir: Path
    shared_root: Path
    user_root: Path
    workspace_access: FileAccess = FileAccess.READ_WRITE
    workspace_namespace: FilesystemNamespace
    user_namespace: FilesystemNamespace
    workspace_owner_context_id: ContextId | None = None
    user_owner_context_id: ContextId | None = None
    # Whether a workspace's Agent writes the user's Personal directory too, as
    # it does when the Host's permissions are off.
    personal_writable: bool = False

    @model_validator(mode="after")
    def _require_source_owners(self) -> Self:
        for namespace, owner in (
            (self.workspace_namespace, self.workspace_owner_context_id),
            (self.user_namespace, self.user_owner_context_id),
        ):
            if (namespace is FilesystemNamespace.TASK) != (owner is not None):
                raise ValueError("Only a Task directory source has a Context owner")
        return self

    @property
    def reference_inputs_root(self) -> Path:
        return self.shared_root / REFERENCE_INPUTS_DIRECTORY

    def source_bindings(
        self,
        instance_id: InstanceId,
        *,
        resolve: Callable[[Path], Path],
    ) -> tuple[FilesystemSourceBinding, ...]:
        """Directory construction origins, before native backing verification."""
        return (
            source_binding(
                instance_id,
                self.user_root,
                self.user_namespace,
                self.user_owner_context_id,
                logical_root="/workspace"
                if self.user_namespace is FilesystemNamespace.TASK
                else None,
                resolve=resolve,
            ),
            source_binding(
                instance_id,
                self.workdir,
                self.workspace_namespace,
                self.workspace_owner_context_id,
                logical_root="/workspace"
                if self.workspace_namespace is FilesystemNamespace.TASK
                else None,
                resolve=resolve,
            ),
            source_binding(
                instance_id,
                self.shared_root,
                FilesystemNamespace.TASK,
                self.context_id,
                logical_root="/agent",
                resolve=resolve,
            ),
        )

    def ownership(
        self,
        instance_id: InstanceId,
        *,
        resolve: Callable[[Path], Path],
    ) -> tuple[PermissionRequirement, ...]:
        """Derived directory defaults, evaluated only by the permission resolver."""
        sources = FilesystemSourceRegistry(
            instance_id=instance_id,
            bindings=self.source_bindings(instance_id, resolve=resolve),
        )
        return tuple(
            PermissionRequirement(
                object=sources.object_at(root, extent=FilesystemObjectExtent.DIRECTORY),
                level=PermissionLevel.READ_WRITE
                if access is FileAccess.READ_WRITE
                else PermissionLevel.READ,
            )
            for _, root, access in self._capability_roots(resolve=resolve)
        )

    def _capability_roots(
        self,
        *,
        resolve: Callable[[Path], Path],
    ) -> tuple[tuple[ContextProjectionRoot, Path, FileAccess], ...]:
        return (
            (
                ContextProjectionRoot.USER,
                resolve(self.user_root),
                self.workspace_access
                if self.workdir == self.user_root or self.personal_writable
                else FileAccess.READ_ONLY,
            ),
            (
                ContextProjectionRoot.WORKSPACE,
                resolve(self.workdir),
                self.workspace_access,
            ),
            (
                ContextProjectionRoot.AGENT,
                resolve(self.shared_root),
                FileAccess.READ_WRITE,
            ),
            (
                ContextProjectionRoot.AGENT,
                resolve(self.reference_inputs_root),
                FileAccess.READ_ONLY,
            ),
        )

    def covers(self, requested_path: Path) -> bool:
        if not requested_path.is_absolute():
            raise ValueError("Filesystem capabilities require an absolute path")
        resolved = requested_path.resolve(strict=False)
        return any(
            requested_path.is_relative_to(root) or resolved.is_relative_to(root)
            for _, root, _ in self._capability_roots(resolve=Path.resolve)
        )

    def resolve(
        self,
        requested_path: Path,
        *,
        required_access: FileAccess = FileAccess.READ_ONLY,
    ) -> ResolvedContextPath:
        if not requested_path.is_absolute():
            raise ValueError(
                "Expected an absolute Agent path under me.userdir, me.workspace or me.agentdir"
            )
        candidate = requested_path.resolve(strict=False)
        matches = tuple(
            item
            for item in self._capability_roots(resolve=Path.resolve)
            if candidate.is_relative_to(item[1])
        )
        if not matches:
            raise ValueError(
                f"Path is outside the Context directory capabilities: {requested_path}"
            )
        root, _, _ = max(matches, key=lambda item: len(item[1].parts))
        access = (
            FileAccess.READ_ONLY
            if any(item[2] is FileAccess.READ_ONLY for item in matches)
            else FileAccess.READ_WRITE
        )
        if required_access is FileAccess.READ_WRITE and access is FileAccess.READ_ONLY:
            raise PermissionError(
                f"Directory capability is read-only: {requested_path}"
            )
        return ResolvedContextPath(
            requested_path=requested_path, root=root, source=candidate, access=access
        )

    def resolve_path(
        self,
        requested_path: Path,
        *,
        required_access: FileAccess = FileAccess.READ_ONLY,
    ) -> Path:
        return self.resolve(requested_path, required_access=required_access).source


class ContextFilesystemRoots(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    workspace: Path
    shared: Path
    workspace_namespace: FilesystemNamespace
    workspace_owner_context_id: ContextId | None = None

    @model_validator(mode="after")
    def _require_source_owner(self) -> Self:
        if (self.workspace_namespace is FilesystemNamespace.TASK) != (
            self.workspace_owner_context_id is not None
        ):
            raise ValueError("Only a Task directory source has a Context owner")
        return self


def build_context_filesystem_projection(
    *,
    context_id: ContextId,
    run_id: RunId | None,
    roots: ContextFilesystemRoots,
    user_root: Path,
    user_namespace: FilesystemNamespace,
    user_owner_context_id: ContextId | None = None,
) -> ContextFilesystemProjection:
    return ContextFilesystemProjection(
        context_id=context_id,
        run_id=run_id,
        workdir=roots.workspace.resolve(),
        shared_root=roots.shared.resolve(),
        user_root=user_root.resolve(),
        workspace_namespace=roots.workspace_namespace,
        user_namespace=user_namespace,
        workspace_owner_context_id=roots.workspace_owner_context_id,
        user_owner_context_id=user_owner_context_id,
    )
