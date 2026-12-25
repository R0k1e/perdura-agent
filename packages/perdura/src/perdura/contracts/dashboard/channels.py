"""A Channel as the Dashboard lists it, and what its reader has seen."""

from enum import StrEnum
from typing import Self

from perdura.abi.plugin.channel import (
    ChannelLastMessageView,
    ChannelMessageView,
)
from perdura.contracts.dashboard.code_runs import DashboardCodeRunView
from perdura.contracts.messaging.cursor import MessageLogCursor
from perdura.primitive.identities import ChannelId, ContextId, EndpointId, MessageId
from pydantic import BaseModel, ConfigDict, Field, RootModel, model_validator


class DashboardChannelActivityKind(StrEnum):
    MESSAGE = "message"
    CODE_RUN = "code_run"


class DashboardChannelActivityItem(BaseModel, frozen=True):
    """One interleaved message or CodeRun in a channel's full activity stream."""

    kind: DashboardChannelActivityKind
    order_key: int = Field(ge=0)
    recorded_at: float
    message: ChannelMessageView | None = None
    code_run: DashboardCodeRunView | None = None
    # Server-computed total measured execution duration (ms) for a complete
    # contiguous run of CodeRuns between messages; absent when unmeasured or
    # when the group continues past this page.
    group_duration_ms: int | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def _validate_kind_payload(self) -> Self:
        if self.kind is DashboardChannelActivityKind.MESSAGE:
            if self.message is None or self.code_run is not None:
                raise ValueError("Activity message entry requires message only")
        elif self.code_run is None or self.message is not None:
            raise ValueError("Activity code_run entry requires code_run only")
        return self


class DashboardChannelParticipant(BaseModel, frozen=True):
    endpoint_id: EndpointId
    name: str
    endpoint_kind: str = ""
    transport_label: str | None = None
    context_id: ContextId | None = None
    is_user: bool = False


class DashboardChannel(BaseModel, frozen=True):
    channel_id: ChannelId
    name: str = ""
    members: list[DashboardChannelParticipant] = Field(
        default_factory=list,
        json_schema_extra={"default": []},
    )
    member_count: int = 0
    created_at: float
    message_count: int = 0
    last_at: float | None = None
    is_default: bool = False
    source_context_ids: list[ContextId] = Field(
        default_factory=list,
        json_schema_extra={"default": []},
    )
    # What this DashboardChannel wants from the reader, and what it last said. Derived per
    # read from the same cursor the Job-level badge is derived from, so a DashboardChannel
    # badge and that badge cannot disagree.
    unread_count: int = 0
    first_unread_message_id: MessageId | None = None
    pending_request_count: int = 0
    last_message: ChannelLastMessageView | None = None
    # Whether any Task in this DashboardChannel can still act. "Ended" is this plus the two
    # counts above, and is derived by the reader rather than stored anywhere.
    has_active_run: bool = False


class DashboardChannelMessagePage(BaseModel, frozen=True):
    messages: list[ChannelMessageView] = Field(
        default_factory=list,
        json_schema_extra={"default": []},
    )
    activity: list[DashboardChannelActivityItem] | None = None
    has_more: bool
    next_cursor: str | None = None
    stream_cursor: MessageLogCursor


class DashboardChannelListResponse(RootModel[tuple[DashboardChannel, ...]]):
    model_config = ConfigDict(frozen=True)


__all__ = (
    "DashboardChannel",
    "DashboardChannelActivityItem",
    "DashboardChannelActivityKind",
    "DashboardChannelListResponse",
    "DashboardChannelMessagePage",
    "DashboardChannelParticipant",
)


class DashboardMarkChannelSeenRequest(BaseModel, frozen=True):
    through_message_id: MessageId


class DashboardChannelSeen(BaseModel, frozen=True):
    channel_id: ChannelId
    last_seen_info_message_id: MessageId | None
