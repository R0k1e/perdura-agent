"""Plugin-owned memory provider contracts."""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import AbstractAsyncContextManager
from pathlib import Path
from typing import Protocol, runtime_checkable

from perdura.abi.execution.workdir import FileAccess
from perdura.abi.plugin.memory_records import (
    MemoryContextSnapshot,
    MemoryRecord,
    MemorySearchFilters,
    MemorySearchHit,
)
from perdura.abi.plugin.permission import (
    FilesystemPermissionObject,
    PermissionRequirement,
)
from perdura.primitive.identities import ContextId
from pydantic import BaseModel, ConfigDict


class MemoryAccessTarget(BaseModel):
    """One Host-constructed memory store and its structural resource default."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    context_id: ContextId
    goal_epoch: int
    requirement: PermissionRequirement
    ownership: tuple[PermissionRequirement, ...]
    refusal_aliases: tuple[FilesystemPermissionObject, ...] = ()
    additional_requirements: tuple[PermissionRequirement, ...] = ()


class MemoryFileStatus(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    directory: bool
    regular_file: bool
    device: int
    inode: int
    mtime_ns: int
    ctime_ns: int
    size: int
    permissions: int


class MemoryFilesystemPort(Protocol):
    def close(self) -> None: ...
    def prepare_write_paths(self, paths: tuple[Path, ...]) -> None: ...
    def read_text(self, path: Path) -> str: ...
    def status(
        self, path: Path, *, follow_symlinks: bool = True
    ) -> MemoryFileStatus: ...
    def list_directory(self, path: Path) -> tuple[str, ...]: ...
    def ensure_directory(self, path: Path) -> None: ...
    def replace_text(self, path: Path, text: str) -> None: ...
    def unlink(self, path: Path) -> bool: ...


class MemoryFilesystemAuthorization(Protocol):
    def authorize(
        self,
        requirement: PermissionRequirement,
        aliases: tuple[FilesystemPermissionObject, ...],
    ) -> None: ...
    def answers_for_entries(self, directory: FilesystemPermissionObject) -> bool:
        """Whether every plain file in this readable directory may be read too."""
        ...


class MemoryFilesystemResource(Protocol):
    @property
    def root(self) -> Path: ...
    def prepare_access(
        self, access: FileAccess, goal_epoch: int
    ) -> MemoryAccessTarget: ...
    def filesystem(
        self, authority: MemoryFilesystemAuthorization
    ) -> MemoryFilesystemPort: ...
    def require_current(self) -> None: ...
    def close(self) -> None: ...


@runtime_checkable
class MemoryPermissionRuntime(Protocol):
    def hold_access(
        self, access: FileAccess, prepared: MemoryAccessTarget
    ) -> AbstractAsyncContextManager[None]: ...

    async def read_evidence(self, path: str) -> str: ...

    async def prepare_access(self, access: FileAccess) -> MemoryAccessTarget:
        """Prepare the actual bound store identity without reading document bytes."""
        ...


@runtime_checkable
class MemoryFileEvidence(Protocol):
    def shown_root_index_grant(self) -> tuple[str, str] | None: ...
    def mutated_index_names(self) -> tuple[str, ...]: ...


@runtime_checkable
class MemoryRuntime(Protocol):
    """Generic runtime contract registered under the memory product kind."""

    @property
    def root(self) -> Path:
        """The one absolute directory this runtime was bound to.

        Each runtime serves one Context-owned directory. Sharing grants access
        to that same directory; it does not create another store or transfer
        ownership to the reading Run.
        """
        ...

    @property
    def name(self) -> str: ...

    @property
    def injection_rule(self) -> str:
        """Where this runtime's contribution reaches the Agent, and when.

        Author-declared static text. The recalled content itself is Step
        instance data computed per Step and is never stated here.
        """
        ...

    def is_available(self) -> bool: ...

    def with_filesystem(self, filesystem: MemoryFilesystemPort) -> MemoryRuntime: ...

    def with_plugin_configuration(
        self,
        values: Mapping[str, object],
    ) -> MemoryRuntime:
        """Return this runtime applying its own committed plugin configuration.

        The host reads the payload without interpreting it: which fields a
        runtime ranks by, and what they are called, is the contributing
        package's own document schema.
        """
        ...

    def bind_runtime(self, *, root: Path, context_id: ContextId) -> MemoryRuntime:
        """Return a runtime over `root` owned by the exact Context."""
        ...

    async def initialize(self) -> None: ...

    async def shutdown(self) -> None: ...

    async def upsert(self, record: MemoryRecord) -> str: ...

    async def get(self, path: str) -> MemoryRecord: ...

    async def delete(self, path: str) -> bool: ...

    async def search(
        self,
        query: str,
        *,
        filters: MemorySearchFilters | None = None,
        limit: int = 10,
        offset: int = 0,
    ) -> list[MemorySearchHit]: ...

    async def build_context_snapshot(self) -> MemoryContextSnapshot: ...


def memory_document_under(
    file_path: Path, roots: Mapping[ContextId, Path]
) -> tuple[ContextId, str] | None:
    """The store an absolute Path lies under, and its path within that store.

    Single authority for reading a store out of an absolute Path: the
    admission function, the access policy and the memory driver all call it,
    so the file one gates is the file the other reads. `None` when the Path
    lies under none of `roots`; a store's root itself is that store's empty
    path, which names the whole store and no concept. Both sides are resolved,
    since a file Path is resolved and a root may be configured through a
    symbolic link. The path within the store is the document's name, including
    `.md`.
    """

    resolved_file = file_path.resolve()
    for store, root in roots.items():
        resolved_root = root.resolve()
        if resolved_file == resolved_root:
            return store, ""
        if resolved_file.is_relative_to(resolved_root):
            return store, resolved_file.relative_to(resolved_root).as_posix()
    return None


__all__ = ["MemoryFileEvidence", "MemoryRuntime", "memory_document_under"]
