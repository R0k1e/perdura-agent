"""Public workspace list, read and archive/restore/delete protocol."""

from enum import StrEnum, unique

from perdura.abi.context import ContextLifecycle
from perdura.contracts.messaging.cursor import MessageLogCursor
from perdura.contracts.public.context_list import PublicUnavailableContext
from perdura.primitive.identities import ContextId
from pydantic import BaseModel, ConfigDict, Field


@unique
class PublicWorkspaceDeletionPhase(StrEnum):
    DELETED = "deleted"


class _PublicWorkspaceLifecycleMutation(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    expected_revision: int = Field(ge=0)


class PublicWorkspaceArchiveRequest(_PublicWorkspaceLifecycleMutation):
    pass


class PublicWorkspaceRestoreRequest(_PublicWorkspaceLifecycleMutation):
    pass


class PublicWorkspaceLifecycleView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    workspace_id: ContextId
    revision: int = Field(ge=0)
    lifecycle: ContextLifecycle
    cursor: MessageLogCursor


class PublicWorkspaceListItem(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    workspace_id: ContextId
    title: str | None
    instructions: str
    revision: int = Field(ge=0)
    lifecycle: ContextLifecycle
    cursor: MessageLogCursor


class PublicWorkspaceListView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    items: tuple[PublicWorkspaceListItem, ...]
    # Left out of the answer while every workspace opens.
    unavailable: tuple[PublicUnavailableContext, ...] = ()


class PublicWorkspaceDeleteRequest(BaseModel):
    """Delete a closed workspace and its whole subtree; the body carries nothing."""

    model_config = ConfigDict(frozen=True, extra="forbid")


class PublicWorkspaceDeletionView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    workspace_id: ContextId
    deleted_context_ids: tuple[ContextId, ...]
    phase: PublicWorkspaceDeletionPhase = PublicWorkspaceDeletionPhase.DELETED


class PublicDamagedWorkspaceDeleteRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    confirmed_workspace_id: ContextId
    acknowledge_retained_private_backup: bool = Field(strict=True)


class PublicDamagedWorkspaceDeletionView(PublicWorkspaceDeletionView):
    backup_location: str
