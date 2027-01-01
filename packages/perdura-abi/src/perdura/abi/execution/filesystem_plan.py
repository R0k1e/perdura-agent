"""Read-only view of one compiler's process-local filesystem launch plan."""

from pathlib import Path
from typing import Protocol

from perdura.abi.execution.filesystem_identity import FilesystemIdentity
from perdura.abi.execution.sandbox import SandboxFileRange, SandboxProfile
from perdura.abi.plugin.access_level import FilesystemObjectExtent
from perdura.abi.plugin.permission import (
    FilesystemPermissionObject,
    PermissionLevel,
    PermissionRequirement,
)
from perdura.primitive.identities import InstanceId


class FilesystemSourcePlacement(Protocol):
    @property
    def native_root(self) -> Path: ...

    @property
    def identity(self) -> FilesystemIdentity: ...


class FilesystemSourceProjection(Protocol):
    @property
    def instance_id(self) -> InstanceId: ...

    @property
    def bindings(self) -> tuple[FilesystemSourcePlacement, ...]: ...

    def object_at(
        self,
        path: Path,
        *,
        extent: FilesystemObjectExtent = FilesystemObjectExtent.EXACT,
    ) -> FilesystemPermissionObject: ...


class FilesystemBindingPlan(Protocol):
    @property
    def destination(self) -> SandboxFileRange: ...

    @property
    def identity(self) -> FilesystemIdentity: ...

    @property
    def level(self) -> PermissionLevel: ...


class ExecutionFilesystemPlan(Protocol):
    @property
    def profile(self) -> SandboxProfile: ...

    @property
    def sources(self) -> FilesystemSourceProjection: ...

    @property
    def ownership(self) -> tuple[PermissionRequirement, ...]: ...

    @property
    def bindings(self) -> tuple[FilesystemBindingPlan, ...]: ...
