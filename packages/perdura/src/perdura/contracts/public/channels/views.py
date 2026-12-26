"""Public channel list, event, and pagination payloads."""

from typing import Self

from perdura.abi.plugin.channel import (
    AddressableChannelMessageData,
    AddressableChannelMessageMeta,
    ChannelAttachmentView,
    ChannelLastMessageView,
    UnreadableRecord,
)
from perdura.contracts.messaging.channels import ChannelEventKind
from perdura.contracts.messaging.cursor import MessageLogCursor
from perdura.primitive.identities import ChannelId, ContextId, EndpointId, MessageId
from pydantic import BaseModel, ConfigDict, Field, RootModel, model_validator


class ChannelMessageView(BaseModel, frozen=True, extra="forbid"):
    message_id: MessageId
    channel: ChannelId
    meta: AddressableChannelMessageMeta
    data: AddressableChannelMessageData
    attachments: list[ChannelAttachmentView] = Field(
        default_factory=list, json_schema_extra={"default": []}
    )
    created_at: float


class ChannelReplyThreadPage(BaseModel, frozen=True, extra="forbid"):
    root: ChannelMessageView
    replies: list[ChannelMessageView]
    has_more: bool
    next_cursor: MessageId | None


class ChannelParticipant(BaseModel, frozen=True):
    endpoint_id: EndpointId
    name: str
    endpoint_kind: str = ""
    transport_label: str | None = None
    context_id: ContextId | None = None
    is_user: bool = False


class Channel(BaseModel, frozen=True):
    channel_id: ChannelId
    name: str = ""
    members: list[ChannelParticipant] = Field(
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
    # What this Channel wants from the reader, and what it last said. Derived per
    # read from the same cursor the Job-level badge is derived from, so a Channel
    # badge and that badge cannot disagree.
    unread_count: int = 0
    first_unread_message_id: MessageId | None = None
    pending_request_count: int = 0
    last_message: ChannelLastMessageView | None = None
    # Whether any Task in this Channel can still act. "Ended" is this plus the two
    # counts above, and is derived by the reader rather than stored anywhere.
    has_active_run: bool = False


class ChannelEvent(BaseModel, frozen=True):
    kind: ChannelEventKind
    data: ChannelMessageView | None = None
    cursor: MessageLogCursor | None = None
    # The stored row for which a recorded change cannot be shown.
    unreadable: UnreadableRecord | None = None

    @model_validator(mode="after")
    def _validate_kind_payload(self) -> Self:
        if (
            self.kind
            in {
                ChannelEventKind.MESSAGE,
                ChannelEventKind.MESSAGE_UPDATED,
            }
            and self.data is None
        ):
            raise ValueError(
                "ChannelEvent message or message_updated requires data; "
                f"kind={self.kind.value!r}"
            )
        if (
            self.kind in {ChannelEventKind.KEEPALIVE, ChannelEventKind.UNREADABLE}
            and self.data is not None
        ):
            raise ValueError(f"ChannelEvent {self.kind.value} forbids data")
        if (self.kind is ChannelEventKind.UNREADABLE) != (self.unreadable is not None):
            raise ValueError("Only an unreadable ChannelEvent names a stored row")
        return self


class ChannelMessagePage(BaseModel, frozen=True):
    messages: list[ChannelMessageView] = Field(
        default_factory=list,
        json_schema_extra={"default": []},
    )
    has_more: bool
    next_cursor: MessageId | None = None
    stream_cursor: MessageLogCursor


class ChannelListResponse(RootModel[tuple[Channel, ...]]):
    model_config = ConfigDict(frozen=True)


__all__ = (
    "Channel",
    "ChannelEvent",
    "ChannelEventKind",
    "ChannelListResponse",
    "ChannelMessagePage",
    "ChannelParticipant",
    "ChannelReplyThreadPage",
    "UnreadableRecord",
)
