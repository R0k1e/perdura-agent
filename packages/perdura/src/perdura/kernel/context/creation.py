"""Publish prepared creation as one durable actionable Context input."""

from perdura.abi.notice.message import (
    MessageSource,
)
from perdura.abi.notice.message_name import parse_message_name
from perdura.kernel.context.initial_skill import InitialRunSkill
from perdura.kernel.inbox.request_source import (
    InputFact,
    RequestSource,
    RequestSourceKind,
)
from perdura.primitive.identities import (
    CommandName,
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
)
from pydantic import BaseModel, ConfigDict, Field

ACTIVATE_CONTEXT_CREATION = CommandName("context.activate_creation")
CONTEXT_CREATION_ACTIVATED = parse_message_name("context.creation_activated")
REPORT_AGENT_NOT_CREATED = CommandName("context.report_agent_not_created")
AGENT_NOT_CREATED = parse_message_name("context.agent_not_created")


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


class AgentNotCreated(InputFact):
    """An Agent asked for below this Context could not be created.

    It is an input to this Context, which can ask for another. `operation_id` names the call that asked.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")
    context_id: ContextId
    operation_id: OperationId
    instructions: str
    reason: str = Field(min_length=1)

    @property
    def goes_on_from(self) -> RequestSource:
        return RequestSource(kind=RequestSourceKind.CALL, key=str(self.operation_id))


class ReportAgentNotCreated(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    agent: AgentNotCreated
    message_id: MessageId
    occurred_at: OccurredAt
    source: MessageSource
