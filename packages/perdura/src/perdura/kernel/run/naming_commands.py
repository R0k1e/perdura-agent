"""Decode names recorded by the retired Run naming path."""

from __future__ import annotations

from perdura.abi.notice.message import (
    Message,
    require_closed_frozen_model_instance,
)
from perdura.abi.notice.message_definition import MessageDefinition, MessageScope
from perdura.abi.notice.message_name import parse_message_name
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.state import ContextState
from perdura.kernel.legacy import runs as legacy_runs
from perdura.kernel.legacy.runs import recorded_name, run_by_id
from perdura.kernel.run.models import RunNameEntry
from perdura.kernel.run.name_record import RunNameRecord
from perdura.primitive.identities import (
    ContextId,
    RunId,
    SchemaVersion,
)
from pydantic import BaseModel, ConfigDict

RUN_NAMED = parse_message_name("run.named")


class RunNamed(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    context_id: ContextId
    run_id: RunId
    record: RunNameRecord


def _state(value: BaseModel) -> ContextState:
    return require_closed_frozen_model_instance(
        value, model_type=ContextState, location="run.naming.state"
    )


def _apply(state: ContextState, fact: RunNamed) -> ContextState:
    if fact.context_id != state.record.context_id:
        raise ContextCommandRefused("A Run name targets another Context")
    run_by_id(state, fact.run_id)
    if recorded_name(state, fact.run_id) is not None:
        raise ContextCommandRefused("The Run already has a recorded name")
    return state.model_copy(
        update={
            "run_names": (
                *(
                    entry
                    for entry in legacy_runs.run_names(state)
                    if entry.run_id != fact.run_id
                ),
                RunNameEntry(run_id=fact.run_id, record=fact.record),
            )
        }
    )


def _reduce(state: BaseModel, message: Message) -> BaseModel:
    if message.meta.name != RUN_NAMED:
        raise ValueError("Run naming reducer received another fact")
    fact = require_closed_frozen_model_instance(
        message.data, model_type=RunNamed, location="run.naming.fact"
    )
    return _apply(_state(state), fact)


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
    "RUN_NAMED",
    "RunNamed",
    "run_naming_message_definitions",
]
