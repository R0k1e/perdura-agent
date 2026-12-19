"""Durable references to directed input; bodies live only in RunInbox frames."""

from __future__ import annotations

from enum import StrEnum

from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    LogPosition,
    MessageId,
    RunId,
)
from pydantic import BaseModel, ConfigDict, Field, model_validator


class InputClaimKind(StrEnum):
    """Which consumer took one Inbox input, in the order they are asked."""

    # A coroutine awaiting it: a reply, a card answer or a delegated result.
    CODE = "code"
    # A subscription whose source is this Agent's messages.
    SUBSCRIPTION = "subscription"
    # The router passed it on to the Agent its reply chain names.
    ROUTED = "routed"


class InputClaim(BaseModel):
    """The one consumer that claimed an input, recorded with the claim.

    ``consumer_id`` is the awaiting Operation, the subscription, or the Agent
    the input was routed to.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: InputClaimKind
    consumer_id: str = Field(min_length=1)


# Inputs consumed by awaiting code before the consumer was recorded.
_UNRECORDED_CODE_CONSUMER = "unrecorded"


class ContextConversationInput(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    message_id: MessageId
    source_context_id: ContextId
    source_message_id: MessageId
    channel_id: ChannelId | None = None
    position: LogPosition
    assigned_run_id: RunId | None = None
    claimed_by: InputClaim | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @model_validator(mode="before")
    @classmethod
    def _decode_consumed_flag(cls, value: object) -> object:
        # Stores written before claims were recorded hold a bare flag.
        if isinstance(value, dict) and "code_reply_consumed" in value:
            decoded = dict(value)
            if decoded.pop("code_reply_consumed") and decoded.get("claimed_by") is None:
                decoded["claimed_by"] = {
                    "kind": InputClaimKind.CODE.value,
                    "consumer_id": _UNRECORDED_CODE_CONSUMER,
                }
            return decoded
        return value

    @property
    def claimed(self) -> bool:
        return self.claimed_by is not None


class RunCommunicationOrigin(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    channel_id: ChannelId
    source_context_id: ContextId
    message_id: MessageId
