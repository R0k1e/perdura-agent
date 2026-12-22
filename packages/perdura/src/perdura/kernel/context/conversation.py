"""Durable references to directed input; bodies live only in RunInbox frames."""

from __future__ import annotations

from perdura.abi.execution.run_inbox_delivery import InputClaim, InputClaimKind
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    LogPosition,
    MessageId,
    OperationId,
    RunId,
)
from pydantic import BaseModel, ConfigDict, Field, model_validator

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

    @property
    def unowned(self) -> bool:
        """Whether no Run holds this input and no consumer took it."""

        return self.assigned_run_id is None and self.claimed_by is None


class RunCommunicationOrigin(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    channel_id: ChannelId
    source_context_id: ContextId
    message_id: MessageId


class InferenceInvocation(BaseModel):
    """The one native request identity and its canonical input."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    context_id: ContextId
    operation_id: OperationId
    wake_message_id: MessageId | None = None
    communication_origin: RunCommunicationOrigin | None = None
    maintenance: bool = False
    # Recovery of a real retained Run may carry that historical source.
    recovery_of: RunId | None = None

    @property
    def input_message_id(self) -> MessageId | None:
        origin = self.communication_origin
        return self.wake_message_id if origin is None else origin.message_id
