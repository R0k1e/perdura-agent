"""Record the name people see for a Run.

One command records a Run name with its source. A manual name is a person's
rename and always records; an automatic name is the Run's one naming
inference and is refused once the Run has a recorded name of any source, so
a person's name is never replaced by an automatic one.
"""

from __future__ import annotations

from perdura.abi.notice.message import (
    Message,
    MessageMeta,
    MessageSource,
    require_closed_frozen_model_instance,
)
from perdura.abi.notice.message_definition import MessageDefinition, MessageScope
from perdura.abi.notice.message_name import parse_message_name
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.state import ContextState
from perdura.kernel.messaging.command import (
    ActorScope,
    CommandDefinition,
    default_fingerprint_projector,
)
from perdura.kernel.run.models import RunNameEntry, RunNameRecord
from perdura.primitive.identities import (
    CommandName,
    ContextId,
    MessageId,
    OccurredAt,
    RunId,
    SchemaVersion,
)
from pydantic import BaseModel, ConfigDict

RECORD_RUN_NAME = CommandName("run.record_name")
RUN_NAMED = parse_message_name("run.named")


class RunNamed(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    context_id: ContextId
    run_id: RunId
    record: RunNameRecord


class RecordRunName(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    context_id: ContextId
    run_id: RunId
    record: RunNameRecord
    message_id: MessageId
    occurred_at: OccurredAt
    source: MessageSource


def _state(value: BaseModel) -> ContextState:
    return require_closed_frozen_model_instance(
        value, model_type=ContextState, location="run.naming.state"
    )


def _request(value: BaseModel) -> RecordRunName:
    return require_closed_frozen_model_instance(
        value, model_type=RecordRunName, location="run.naming.input"
    )


def _authorize(data: BaseModel, state: BaseModel) -> bool:
    request, owner = _request(data), _state(state)
    return request.context_id == owner.record.context_id and any(
        run.invocation.run_id == request.run_id for run in owner.runs
    )


def _apply(state: ContextState, fact: RunNamed) -> ContextState:
    if fact.context_id != state.record.context_id:
        raise ContextCommandRefused("A Run name targets another Context")
    state.run(fact.run_id)
    if state.recorded_name(fact.run_id) is not None:
        raise ContextCommandRefused("The Run already has a recorded name")
    return state.model_copy(
        update={
            "run_names": (
                *(entry for entry in state.run_names if entry.run_id != fact.run_id),
                RunNameEntry(run_id=fact.run_id, record=fact.record),
            )
        }
    )


def _decide(data: BaseModel, state: BaseModel) -> tuple[Message, ...]:
    request, owner = _request(data), _state(state)
    fact = RunNamed(
        context_id=request.context_id, run_id=request.run_id, record=request.record
    )
    _apply(owner, fact)
    return (
        Message(
            meta=MessageMeta(
                id=request.message_id,
                name=RUN_NAMED,
                source=request.source,
                at=request.occurred_at,
            ),
            data=fact,
        ),
    )


def _reduce(state: BaseModel, message: Message) -> BaseModel:
    if message.meta.name != RUN_NAMED:
        raise ValueError("Run naming reducer received another fact")
    fact = require_closed_frozen_model_instance(
        message.data, model_type=RunNamed, location="run.naming.fact"
    )
    return _apply(_state(state), fact)


def run_naming_command_definitions() -> tuple[CommandDefinition, ...]:
    return (
        CommandDefinition(
            name=RECORD_RUN_NAME,
            actor_scope=ActorScope.CONTEXT,
            input_model=RecordRunName,
            fingerprint_projector=default_fingerprint_projector(RecordRunName),
            authorizer=_authorize,
            decision=_decide,
            emitted_message_names=(RUN_NAMED,),
        ),
    )


def run_naming_message_definitions() -> tuple[MessageDefinition, ...]:
    return (
        MessageDefinition(
            name=RUN_NAMED,
            scope=MessageScope.CONTEXT,
            payload=RunNamed,
            schema_version=SchemaVersion(1),
            reducer=_reduce,
        ),
    )


__all__ = [
    "RECORD_RUN_NAME",
    "RUN_NAMED",
    "RecordRunName",
    "RunNamed",
    "run_naming_command_definitions",
    "run_naming_message_definitions",
]
