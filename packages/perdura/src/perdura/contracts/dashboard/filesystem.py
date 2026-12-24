"""Dashboard filesystem and recorded Workspace evidence projections."""

from enum import StrEnum
from pathlib import Path

from perdura.abi.execution.workdir import FileAccess
from perdura.contracts.messaging.cursor import MessageLogCursor
from perdura.contracts.public.filesystem.root import FilesystemRoot
from perdura.contracts.public.filesystem.tree import NodeKind
from perdura.primitive.identities import (
    ContextId,
    InferenceAddress,
    OccurredAt,
    OperationId,
    ResourceId,
)
from pydantic import BaseModel, ConfigDict, Field


class DashboardBackendDirectoryEntry(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    name: str
    path: Path


class DashboardBackendDirectoryLevel(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    current: Path
    parent: Path | None
    directories: tuple[DashboardBackendDirectoryEntry, ...]


class DashboardFilesystemRootView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    root: FilesystemRoot
    access: FileAccess


class DashboardFilesystemRootsView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    context_id: ContextId
    inference_id: InferenceAddress | None
    cursor: MessageLogCursor
    observed_at: OccurredAt
    roots: tuple[DashboardFilesystemRootView, ...]


class DashboardFileTreeNodeView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    name: str
    path: str
    kind: NodeKind
    size: int | None = None
    modified_at: str | None = None


class DashboardFilesystemTreeView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    context_id: ContextId
    inference_id: InferenceAddress | None
    cursor: MessageLogCursor
    observed_at: OccurredAt
    nodes: tuple[DashboardFileTreeNodeView, ...]


class DashboardResourceUploadView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    resource_id: ResourceId
    filename: str


class DashboardFileTouchDirection(StrEnum):
    READ = "read"
    WRITE = "write"


class DashboardRecordedFileLocation(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    root: FilesystemRoot
    relative_path: str
    source_context_id: ContextId


class DashboardRecordedFileTouch(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    path: str
    directions: tuple[DashboardFileTouchDirection, ...]
    touch_count: int = Field(ge=1)
    operation_ids: tuple[OperationId, ...]
    location: DashboardRecordedFileLocation | None


class DashboardFileLinkRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    destinations: tuple[str, ...] = Field(max_length=100)


class DashboardFileLinkView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    destination: str
    root: FilesystemRoot | None
    path: str


class DashboardLocalFileOpenRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    path: Path
