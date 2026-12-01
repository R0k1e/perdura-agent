from __future__ import annotations

from enum import StrEnum, unique

from perdura.abi.execution.workdir import FileAccess
from perdura.contracts.messaging.cursor import MessageLogCursor
from perdura.primitive.identities import ContextId, OccurredAt
from pydantic import BaseModel, ConfigDict


@unique
class FilesystemRoot(StrEnum):
    WORKSPACE = "workspace"
    USER = "user"
    AGENT = "agent"


class FilesystemRootView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    root: FilesystemRoot
    access: FileAccess


class FilesystemRootsView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    context_id: ContextId
    cursor: MessageLogCursor
    observed_at: OccurredAt
    roots: tuple[FilesystemRootView, ...]
