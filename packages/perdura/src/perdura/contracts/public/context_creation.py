"""Public Context creation requests and receipts."""

from perdura.abi.context import ContextInstructions
from perdura.abi.execution.context_creation import (
    ContextCreationDeclarations,
)
from perdura.contracts.messaging.cursor import MessageLogCursor
from perdura.primitive.identities import ChannelId, ContextId
from pydantic import BaseModel, ConfigDict, Field


class ContextCreateSpec(ContextCreationDeclarations):
    # An existing Host folder the workspace works in; omitted for its own one.
    folder: str | None = Field(default=None, min_length=1)


class ContextCreateRequest(BaseModel):
    """Create one workspace beneath Personal: its instructions and options.

    Creation carries no work; work reaches the workspace as delegated
    WorkItems.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    # Who the workspace's Agent is and what it answers for.
    instructions: ContextInstructions = Field(min_length=1)
    spec: ContextCreateSpec


class ContextCreated(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    channel_id: ChannelId
    message_cursor: MessageLogCursor


__all__ = [
    "ContextCreateRequest",
    "ContextCreateSpec",
    "ContextCreated",
]
