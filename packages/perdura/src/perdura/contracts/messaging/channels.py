"""Canonical application Channel reads before plane-specific projection."""

from enum import StrEnum
from typing import Self

from perdura.abi.plugin.channel import ChannelMessageView
from perdura.contracts.messaging.cursor import MessageLogCursor
from perdura.primitive.identities import MessageId
from pydantic import BaseModel, Field, model_validator


class ChannelEventKind(StrEnum):
    KEEPALIVE = "keepalive"
    MESSAGE = "message"
    MESSAGE_UPDATED = "message_updated"
    UNREADABLE = "unreadable"


class UnreadableRecord(BaseModel, frozen=True):
    """The kind and the key of a stored row that does not read."""

    kind: str
    key: str


class ChannelEvent(BaseModel, frozen=True):
    kind: ChannelEventKind
    data: ChannelMessageView | None = None
    cursor: MessageLogCursor | None = None
    # The stored row for which a recorded change cannot be shown.
    unreadable: UnreadableRecord | None = None

    @model_validator(mode="after")
    def _validate_kind_payload(self) -> Self:
        if (self.kind is ChannelEventKind.UNREADABLE) != (self.unreadable is not None):
            raise ValueError("Only an unreadable Channel event names a stored row")
        if self.kind in {ChannelEventKind.KEEPALIVE, ChannelEventKind.UNREADABLE}:
            if self.data is not None:
                raise ValueError(f"ChannelEvent {self.kind.value} forbids data")
        elif self.data is None:
            raise ValueError("Channel message event requires data")
        return self


class ChannelMessagePage(BaseModel, frozen=True):
    messages: list[ChannelMessageView] = Field(
        default_factory=list, json_schema_extra={"default": []}
    )
    has_more: bool
    next_cursor: MessageId | None = None
    stream_cursor: MessageLogCursor
