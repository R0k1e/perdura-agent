"""Recorded requests of a Run for its special Steps."""

from __future__ import annotations

from perdura.abi.notice.message_definition import MessageDefinition, MessageScope
from perdura.abi.notice.message_name import parse_message_name
from perdura.kernel.run.budget_crossing import ContextBudgetCrossing
from perdura.kernel.run.definitions import refuse_recorded_message
from perdura.primitive.identities import (
    ContextId,
    RunId,
    SchemaVersion,
)

RUN_CONTEXT_BUDGET_UNRELIEVABLE = parse_message_name("run.context_budget_unrelievable")


class RunContextBudgetUnrelievable(ContextBudgetCrossing):
    context_id: ContextId
    run_id: RunId


def context_budget_unrelievable_message_definitions() -> tuple[MessageDefinition, ...]:
    return (
        MessageDefinition(
            name=RUN_CONTEXT_BUDGET_UNRELIEVABLE,
            scope=MessageScope.CONTEXT,
            payload=RunContextBudgetUnrelievable,
            schema_version=SchemaVersion(1),
            reducer=refuse_recorded_message,
        ),
    )
