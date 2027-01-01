"""Recorded requests of a Run for its special Steps."""

from __future__ import annotations

from perdura.abi.notice.message_name import parse_message_name
from perdura.kernel.run.budget_crossing import ContextBudgetCrossing
from perdura.primitive.identities import (
    ContextId,
    RunId,
)

RUN_CONTEXT_BUDGET_UNRELIEVABLE = parse_message_name("run.context_budget_unrelievable")


class RunContextBudgetUnrelievable(ContextBudgetCrossing):
    context_id: ContextId
    run_id: RunId
