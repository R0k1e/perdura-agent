"""Publish prepared creation as one durable actionable Context input."""

from perdura.abi.notice.message import (
    MessageSource,
)
from perdura.abi.notice.message_name import parse_message_name
from perdura.kernel.context.initial_skill import InitialRunSkill
from perdura.primitive.identities import (
    CommandName,
    ContextId,
    MessageId,
    OccurredAt,
)
from pydantic import BaseModel, ConfigDict

ACTIVATE_CONTEXT_CREATION = CommandName("context.activate_creation")
CONTEXT_CREATION_ACTIVATED = parse_message_name("context.creation_activated")


class ActivateContextCreation(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    context_id: ContextId
    provisioning_message_id: MessageId
    initial_skills: tuple[InitialRunSkill, ...] = ()
    message_id: MessageId
    occurred_at: OccurredAt
    source: MessageSource


class ContextCreationActivated(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    context_id: ContextId
    provisioning_message_id: MessageId
    initial_skills: tuple[InitialRunSkill, ...] = ()
