"""Decode and present historical Run opening brief Messages."""

from __future__ import annotations

from perdura.abi.notice.message_definition import (
    MessageDefinition,
    MessageReducer,
    MessageScope,
)
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.notice.message_visibility import (
    MessageVisibility,
    OwnRunAudience,
    WakeNever,
)
from perdura.kernel.execution.opening_statement import (
    RunOpeningBriefStatement,
)
from perdura.primitive.identities import (
    RunId,
    SchemaVersion,
)
from pydantic import BaseModel, ConfigDict, Field

RUN_OPENING_BRIEF = parse_message_name("run.opening_brief")


class RunOpeningBrief(BaseModel):
    """The canonical fact: what the runtime owes this Context at its start.

    A first admission mints one per contributor statement, so `statements`
    holds exactly one.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    run_id: RunId
    statements: tuple[RunOpeningBriefStatement, ...] = Field(min_length=1, max_length=1)


RUN_OPENING_BRIEF_VISIBILITY = MessageVisibility(
    audience=OwnRunAudience(field="run_id"),
    # The brief rides in the very batch that admits its Task, so the Step that
    # admission produces is already the first mailbox it reaches. Waking on it
    # would mean waking a Task that is starting anyway.
    wake=WakeNever(),
)


def run_opening_brief_message_definition(
    reducer: MessageReducer,
) -> MessageDefinition:
    return MessageDefinition(
        name=RUN_OPENING_BRIEF,
        scope=MessageScope.CONTEXT,
        payload=RunOpeningBrief,
        schema_version=SchemaVersion(1),
        reducer=reducer,
    )


__all__ = [
    "RUN_OPENING_BRIEF",
    "RUN_OPENING_BRIEF_VISIBILITY",
    "RunOpeningBrief",
    "run_opening_brief_message_definition",
]
