"""Definition-independent immutable Message history contracts."""

from __future__ import annotations

from typing import Self

from perdura.abi.json import JsonValue
from perdura.abi.notice.message import MessageSource
from perdura.abi.notice.message_definition import MessageScope
from perdura.primitive.identities import (
    CommandId,
    CommandName,
    LogPosition,
    MessageId,
    OccurredAt,
    SchemaVersion,
)
from pydantic import BaseModel, ConfigDict, Field, model_validator


class NamedObject(BaseModel):
    """The object of its store that a record names and does not repeat."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: str = Field(description="The kind of the object, such as message.")
    stored: JsonValue = Field(
        default=None, description="What its stored row says, absent if it cannot."
    )
    unreadable: str | None = Field(
        default=None, description="Why the row cannot say it: missing or damaged."
    )


class MessageHistoryRecord(BaseModel):
    """Definition-independent representation of one stored Message."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    scope: MessageScope
    owner_id: str
    position: LogPosition
    command_id: CommandId
    command_name: CommandName
    command_fingerprint: str
    batch_index: int
    batch_size: int
    message_id: MessageId
    message_name: str
    source: MessageSource
    occurred_at: OccurredAt
    reply_to: MessageId | None
    caused_by: MessageId | None
    schema_version: SchemaVersion
    data: JsonValue = Field(
        description="Physical payload, including any receipt or notice slots carried by this row."
    )
    named: NamedObject | None = Field(
        default=None,
        description="For a record that names an object of its store, that object.",
        exclude_if=lambda value: value is None,
    )


class MessageHistoryPage(BaseModel):
    """One cursor page of definition-independent stored Messages."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    records: tuple[MessageHistoryRecord, ...]
    next_after_position: LogPosition | None

    @model_validator(mode="after")
    def _validate_cursor(self) -> Self:
        positions = tuple(record.position for record in self.records)
        if positions != tuple(sorted(positions)) or len(positions) != len(
            frozenset(positions)
        ):
            raise ValueError(
                "MessageHistoryPage.records: positions must be unique and "
                f"strictly ascending; positions={positions!r}"
            )
        if self.next_after_position is not None and (
            not positions or self.next_after_position != positions[-1]
        ):
            raise ValueError(
                "MessageHistoryPage.next_after_position: cursor must equal the "
                "last returned position when another page exists; "
                f"positions={positions!r} cursor={self.next_after_position!r}"
            )
        return self
