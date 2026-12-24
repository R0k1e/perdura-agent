"""The Messages of recorded Runs and Steps, which the Host only reads."""

from __future__ import annotations

from perdura.abi.notice.message import Message
from perdura.abi.notice.message_definition import MessageDefinition, MessageScope
from perdura.kernel.context.message_migrations import (
    CONTEXT_MESSAGE_MIGRATIONS,
    context_message_version,
)
from perdura.kernel.run.messages import (
    RUN_CANCEL_REQUESTED,
    RUN_FAILED,
    RUN_PAUSE_REQUESTED,
    RUN_STARTED,
    STEP_EXIT_RECORDED,
    STEP_STARTED,
    RunChanged,
    RunStarted,
    StepExitRecorded,
    StepStarted,
)
from pydantic import BaseModel


def refuse_recorded_message(state: BaseModel, message: Message) -> BaseModel:
    """Released builds committed this Message; no Command of this one does."""
    del state
    raise ValueError(f"{message.meta.name} is only read from a released log")


def run_message_definitions() -> tuple[MessageDefinition, ...]:
    return tuple(
        MessageDefinition(
            name=name,
            scope=MessageScope.CONTEXT,
            payload=payload,
            schema_version=context_message_version(name),
            migration_chain=CONTEXT_MESSAGE_MIGRATIONS.get(name),
            reducer=refuse_recorded_message,
        )
        for name, payload in (
            (RUN_STARTED, RunStarted),
            (RUN_FAILED, RunChanged),
            (RUN_CANCEL_REQUESTED, RunChanged),
            (RUN_PAUSE_REQUESTED, RunChanged),
            (STEP_STARTED, StepStarted),
            (STEP_EXIT_RECORDED, StepExitRecorded),
        )
    )
