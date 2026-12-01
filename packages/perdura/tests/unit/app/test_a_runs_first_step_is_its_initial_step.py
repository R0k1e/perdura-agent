"""A Step is its Run's first by the Run's own Step list, not by its number.

Step numbers count the Context's conversation, so a later Run's first Step
has a number above zero and is still that Run's initial Step.
"""

from __future__ import annotations

import pytest
from helpers.long_context_history import LongContext, long_context
from helpers.long_context_reads import LongContextStepReads, call_context
from perdura.app.context_step_queries import ContextStepQueries
from perdura.contracts.dashboard.steps import DashboardStepEntryState


@pytest.mark.anyio
async def test_each_runs_first_step_is_initial_whatever_its_number() -> None:
    fixture = long_context(runs=2, steps_per_run=2, messages_per_run=0)
    state = fixture.state
    steps = tuple(
        step.model_copy(update={"wake_message_ids": ()}) for step in state.steps
    )

    reads = LongContextStepReads(
        LongContext(state.model_copy(update={"steps": steps}), fixture.log)
    )
    queries = ContextStepQueries(reads)
    entry_states = []
    for step in steps:
        result = await queries.summary(
            call_context(), step.context_id, step.run_id, step.step_id
        )
        entry_states.append(result.unwrap().wake_trigger.entry_state)

    assert entry_states == [
        DashboardStepEntryState.INITIAL,
        DashboardStepEntryState.CONTINUATION,
        DashboardStepEntryState.INITIAL,
        DashboardStepEntryState.CONTINUATION,
    ]
