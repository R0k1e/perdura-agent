"""Publish prepared creation as one durable actionable Context input."""

from perdura.abi.context import ContextLifecycle
from perdura.abi.notice.message import (
    Message,
    MessageMeta,
    MessageSource,
    require_closed_frozen_model_instance,
)
from perdura.abi.notice.message_definition import MessageDefinition, MessageScope
from perdura.abi.notice.message_name import parse_message_name
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.initial_skill import InitialRunSkill
from perdura.kernel.context.state import ContextState
from perdura.kernel.messaging.command import (
    ActorScope,
    CommandDefinition,
    default_fingerprint_projector,
)
from perdura.primitive.identities import (
    CommandName,
    ContextId,
    MessageId,
    OccurredAt,
    SchemaVersion,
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


def _state(value: BaseModel) -> ContextState:
    return require_closed_frozen_model_instance(
        value, model_type=ContextState, location="context.creation.state"
    )


def _request(value: BaseModel) -> ActivateContextCreation:
    return require_closed_frozen_model_instance(
        value, model_type=ActivateContextCreation, location="context.creation.input"
    )


def _authorize(data: BaseModel, state: BaseModel) -> bool:
    context, request = _state(state), _request(data)
    return (
        context.record.context_id == request.context_id
        and context.record.provisioning_message_id == request.provisioning_message_id
        and context.record.opened_message_id is not None
        and context.record.lifecycle is ContextLifecycle.OPEN
    )


def _decide(data: BaseModel, state: BaseModel) -> tuple[Message, ...]:
    context, request = _state(state), _request(data)
    if context.record.creation_message_id is not None:
        raise ContextCommandRefused("Context creation is already activated")
    return (
        Message(
            meta=MessageMeta(
                id=request.message_id,
                name=CONTEXT_CREATION_ACTIVATED,
                at=request.occurred_at,
                source=request.source,
            ),
            data=ContextCreationActivated(
                context_id=request.context_id,
                provisioning_message_id=request.provisioning_message_id,
                initial_skills=request.initial_skills,
            ),
        ),
    )


def _reduce(state: BaseModel, message: Message) -> BaseModel:
    context = _state(state)
    fact = require_closed_frozen_model_instance(
        message.data,
        model_type=ContextCreationActivated,
        location="context.creation.fact",
    )
    if (
        context.record.context_id != fact.context_id
        or context.record.provisioning_message_id != fact.provisioning_message_id
        or context.record.creation_message_id is not None
    ):
        raise ValueError(
            "Creation activation requires its exact unopened creation input"
        )
    return context.model_copy(
        update={
            "record": context.record.model_copy(
                update={
                    "creation_message_id": message.meta.id,
                    "creation_occurred_at": message.meta.at,
                    "creation_skills": fact.initial_skills,
                }
            )
        }
    )


def context_creation_commands() -> tuple[CommandDefinition, ...]:
    return (
        CommandDefinition(
            name=ACTIVATE_CONTEXT_CREATION,
            actor_scope=ActorScope.CONTEXT,
            input_model=ActivateContextCreation,
            fingerprint_projector=default_fingerprint_projector(
                ActivateContextCreation
            ),
            authorizer=_authorize,
            decision=_decide,
            emitted_message_names=(CONTEXT_CREATION_ACTIVATED,),
        ),
    )


def context_creation_messages() -> tuple[MessageDefinition, ...]:
    return (
        MessageDefinition(
            name=CONTEXT_CREATION_ACTIVATED,
            scope=MessageScope.CONTEXT,
            payload=ContextCreationActivated,
            schema_version=SchemaVersion(1),
            reducer=_reduce,
        ),
    )
