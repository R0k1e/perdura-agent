"""Public channel list, event, and pagination payloads."""

from enum import StrEnum
from typing import Self

from perdura.abi.plugin.channel import (
    ChannelLastMessageView,
    ChannelMessageView,
)
from perdura.abi.resource_attachment import ResourceAttachment
from perdura.contracts.messaging.cursor import MessageLogCursor
from perdura.primitive.identities import ChannelId, ContextId, EndpointId, MessageId
from pydantic import BaseModel, ConfigDict, Field, RootModel, model_validator


class DashboardChannelEventKind(StrEnum):
    KEEPALIVE = "keepalive"
    MESSAGE = "message"
    MESSAGE_UPDATED = "message_updated"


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


class DashboardChannelEvent(BaseModel, frozen=True):
    kind: DashboardChannelEventKind
    data: ChannelMessageView | None = None
    cursor: MessageLogCursor | None = None

    @model_validator(mode="after")
    def _validate_kind_payload(self) -> Self:
        if (
            self.kind
            in {
                DashboardChannelEventKind.MESSAGE,
                DashboardChannelEventKind.MESSAGE_UPDATED,
            }
            and self.data is None
        ):
            raise ValueError(
                "DashboardChannelEvent message or message_updated requires data; "
                f"kind={self.kind.value!r}"
            )
        if self.kind is DashboardChannelEventKind.KEEPALIVE and self.data is not None:
            raise ValueError("DashboardChannelEvent keepalive forbids data")
        return self


class DashboardChannelMessagePage(BaseModel, frozen=True):
    messages: list[ChannelMessageView] = Field(
        default_factory=list,
        json_schema_extra={"default": []},
    )
    has_more: bool
    next_cursor: MessageId | None = None
    stream_cursor: MessageLogCursor


class DashboardChannelListResponse(RootModel[tuple[DashboardChannel, ...]]):
    model_config = ConfigDict(frozen=True)


__all__ = (
    "DashboardChannel",
    "DashboardChannelEvent",
    "DashboardChannelEventKind",
    "DashboardChannelListResponse",
    "DashboardChannelMessagePage",
    "DashboardChannelParticipant",
    "DashboardChannelReplyThreadPage",
)


class DashboardChannelReplyThreadPage(BaseModel, frozen=True):
    root: ChannelMessageView
    replies: list[ChannelMessageView]
    has_more: bool
    next_cursor: MessageId | None


class DashboardMessageRequest(BaseModel, frozen=True, extra="forbid"):
    message: str = Field(min_length=1)
    reply_to_message_id: MessageId | None = None
    attachments: tuple[ResourceAttachment, ...] = ()


class DashboardMessageReceipt(BaseModel, frozen=True):
    message_id: MessageId


class DashboardMarkChannelSeenRequest(BaseModel, frozen=True):
    through_message_id: MessageId


class DashboardChannelSeen(BaseModel, frozen=True):
    channel_id: ChannelId
    last_seen_info_message_id: MessageId | None
