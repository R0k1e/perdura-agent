"""What the operator's search finds, grouped as the Dashboard shows it."""

from enum import StrEnum, unique

from perdura.contracts.dashboard.contexts import DashboardContextWorkPhase
from perdura.contracts.public.filesystem.root import FilesystemRoot
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    MessageId,
    OccurredAt,
    WorkItemId,
)
from pydantic import BaseModel, ConfigDict, Field


@unique
class DashboardSearchSender(StrEnum):
    # The person at the Dashboard.
    PERSON = "person"
    # The Agent of the Context whose conversation this is.
    AGENT = "agent"
    # Anyone else in the conversation, such as a chat or mail address.
    OTHER = "other"


class _SearchHit(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    context_id: ContextId
    at: OccurredAt | None


class DashboardWorkspaceSearchHit(_SearchHit):
    title: str
    # None when the title is the instructions' opening and already shows the
    # match.
    instructions: str | None
    work_item_count: int = Field(ge=0)


class DashboardWorkItemSearchHit(_SearchHit):
    work_item_id: WorkItemId
    title: str
    phase: DashboardContextWorkPhase
    # None when the Work item belongs to Personal rather than a workspace.
    workspace_title: str | None


class DashboardMessageSearchHit(_SearchHit):
    at: OccurredAt
    channel_id: ChannelId
    message_id: MessageId
    excerpt: str
    sender: DashboardSearchSender
    sender_name: str
    # The Context whose conversation holds the message; None for Personal.
    conversation_title: str | None


class DashboardFileSearchHit(_SearchHit):
    name: str
    root: FilesystemRoot | None
    path: str
    workspace_title: str | None
    # A delivered file opens the result version its Work item delivered.
    delivered_result_id: MessageId | None


class DashboardSearchView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    query: str
    workspaces: tuple[DashboardWorkspaceSearchHit, ...]
    work_items: tuple[DashboardWorkItemSearchHit, ...]
    messages: tuple[DashboardMessageSearchHit, ...]
    files: tuple[DashboardFileSearchHit, ...]
    unavailable_context_ids: tuple[ContextId, ...]
    truncated: bool
    incomplete: bool
