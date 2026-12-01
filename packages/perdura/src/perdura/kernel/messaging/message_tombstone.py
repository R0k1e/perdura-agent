"""The one in-place rewrite of a committed Message.

A committed Message is immutable evidence, except that a Command definition
may declare `tombstones`: in the transaction that commits that Command, each
named Message of `replaced_name` becomes a Message of `name` carrying `data`,
keeping its position, identity, command metadata, source, causality and
recorded time. Only the delete of a Context declares it.
"""

from __future__ import annotations

from collections.abc import Callable

from perdura.abi.notice.message_name import MessageName
from perdura.primitive.identities import MessageId
from pydantic import BaseModel, ConfigDict, model_validator


class MessageTombstone(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    message_id: MessageId
    replaced_name: MessageName
    name: MessageName
    data: BaseModel

    @model_validator(mode="after")
    def _replaces_another_name(self) -> MessageTombstone:
        if self.name == self.replaced_name:
            raise ValueError(
                "MessageTombstone: a tombstone replaces a Message of another name; "
                f"message_id={self.message_id!r} name={self.name!r}"
            )
        return self


type CommandTombstones = Callable[[BaseModel, BaseModel], tuple[MessageTombstone, ...]]
"""Project validated Command input and pre-command state to its tombstones."""


__all__ = ["CommandTombstones", "MessageTombstone"]
