"""Dashboard workspace list, read and archive/restore/delete protocol."""

from enum import StrEnum, unique

from perdura.abi.context import ContextLifecycle
from perdura.contracts.messaging.cursor import MessageLogCursor
from perdura.primitive.identities import ContextId
from pydantic import BaseModel, ConfigDict, Field


@unique
class DashboardWorkspaceDeletionPhase(StrEnum):
    DELETED = "deleted"


class _DashboardWorkspaceLifecycleMutation(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    expected_revision: int = Field(ge=0)


class DashboardWorkspaceArchiveRequest(_DashboardWorkspaceLifecycleMutation):
    pass


class DashboardWorkspaceRestoreRequest(_DashboardWorkspaceLifecycleMutation):
    pass


class DashboardWorkspaceLifecycleView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    workspace_id: ContextId
    revision: int = Field(ge=0)
    lifecycle: ContextLifecycle
    cursor: MessageLogCursor


class DashboardWorkspaceDeleteRequest(BaseModel):
    """Delete a closed workspace and its whole subtree; the body carries nothing."""

    model_config = ConfigDict(frozen=True, extra="forbid")


class DashboardWorkspaceDeletionView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    workspace_id: ContextId
    deleted_context_ids: tuple[ContextId, ...]
    phase: DashboardWorkspaceDeletionPhase = DashboardWorkspaceDeletionPhase.DELETED


class DashboardDamagedWorkspaceDeleteRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    confirmed_workspace_id: ContextId
    acknowledge_retained_private_backup: bool = Field(strict=True)


class DashboardDamagedWorkspaceDeletionView(DashboardWorkspaceDeletionView):
    backup_location: str
