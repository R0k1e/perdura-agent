"""What the Agent is told where the conversation passes to another invocation.

A Context's executions read and extend one conversation. A Step is an invocation
boundary when it is the first Step of the conversation, or when the Step
before it in the conversation belongs to another execution.
Its `[Invocation]` section states what this invocation is and what changed
since the conversation's previous Step; these are its structured facts.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Self

from perdura.abi.plugin.events import EventSourceKind, SubscriptionId
from perdura.primitive.identities import ContextId, MessageId
from pydantic import BaseModel, ConfigDict, model_validator


class InvocationTriggerKind(StrEnum):
    """What admitted the Run, one per admitted origin."""

    # A Message posted to the Context's Channel.
    MESSAGE = "message"
    # A fired Event subscription.
    EVENT = "event"
    WAKE = "wake"
    # The parent Context's agents.create or workspace.open call.
    CALL = "call"
    # An external caller through the Public plane.
    CALLER = "caller"


class InvocationTrigger(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: InvocationTriggerKind
    message_id: MessageId | None = None
    subscription_id: SubscriptionId | None = None
    event_source: EventSourceKind | None = None
    source_context_id: ContextId | None = None

    @model_validator(mode="after")
    def _require_origin_facts(self) -> Self:
        required = {
            InvocationTriggerKind.MESSAGE: self.message_id is not None,
            InvocationTriggerKind.WAKE: self.message_id is not None,
            InvocationTriggerKind.EVENT: self.subscription_id is not None
            and self.message_id is not None,
            InvocationTriggerKind.CALL: self.source_context_id is not None,
            InvocationTriggerKind.CALLER: True,
        }
        if not required[self.kind]:
            raise ValueError(f"A {self.kind.value} trigger requires its origin")
        return self


class InvocationBoundary(BaseModel):
    """The facts of one boundary Step, derived from the committed state."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    trigger: InvocationTrigger
    # The effective model of this Run, and that of the conversation's previous
    # Step's Run when the two differ; both absent when nothing changed.
    model: str | None = None
    previous_model: str | None = None
    # The instructions, stated only when their creator revised them and that
    # revision admitted this Run; absent otherwise, since [Me] states them.
    revised_instructions: str | None = None

    @model_validator(mode="after")
    def _require_a_change(self) -> Self:
        if (self.previous_model is None) != (self.model is None):
            raise ValueError("A model change states both models")
        if self.model is not None and self.model == self.previous_model:
            raise ValueError("A model change names two different models")
        return self


__all__ = [
    "InvocationBoundary",
    "InvocationTrigger",
    "InvocationTriggerKind",
]
