"""Where an execution's input came from, and what an inference was invoked for."""

from __future__ import annotations

from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    MessageId,
    OperationId,
    RunId,
)
from pydantic import BaseModel, ConfigDict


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
