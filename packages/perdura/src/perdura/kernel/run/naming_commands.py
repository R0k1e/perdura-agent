"""Decode names recorded by the retired Run naming path."""

from __future__ import annotations

from perdura.abi.notice.message_definition import MessageDefinition, MessageScope
from perdura.abi.notice.message_name import parse_message_name
from perdura.kernel.run.definitions import refuse_recorded_message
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


def run_naming_message_definitions() -> tuple[MessageDefinition, ...]:
    return (
        MessageDefinition(
            name=RUN_NAMED,
            scope=MessageScope.CONTEXT,
            payload=RunNamed,
            schema_version=SchemaVersion(1),
            reducer=refuse_recorded_message,
        ),
    )


__all__ = [
    "RUN_NAMED",
    "RunNamed",
    "run_naming_message_definitions",
]
