from __future__ import annotations

from enum import StrEnum

from perdura.contracts.messaging.cursor import MessageLogCursor
from perdura.primitive.identities import ContextId, OccurredAt
from pydantic import BaseModel, ConfigDict, RootModel


class NodeKind(StrEnum):
    FILE = "file"
    DIR = "dir"


class FileTreeNode(BaseModel):
    model_config = ConfigDict(frozen=True)

    name: str
    path: str
    kind: NodeKind
    size: int | None = None
    modified_at: str | None = None


class FileContent(BaseModel):
    model_config = ConfigDict(frozen=True)

    content: bytes
    media_type: str


class FileTreeNodeListResponse(RootModel[tuple[FileTreeNode, ...]]):
    model_config = ConfigDict(frozen=True)


class FilesystemTreeView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    context_id: ContextId
    cursor: MessageLogCursor
    observed_at: OccurredAt
    nodes: tuple[FileTreeNode, ...]


__all__ = [
    "FileContent",
    "FileTreeNode",
    "FileTreeNodeListResponse",
    "NodeKind",
]
