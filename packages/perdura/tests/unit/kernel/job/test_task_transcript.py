"""A summarized turn is not assembled, which makes it unrecoverable.

Read the same native recorded-turn derivation that prompt admission and
continuation share (RETRIEVAL-001).
"""

from __future__ import annotations

import pytest
from helpers.long_context_history import long_context
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.code_history import CodeHistoryState
from perdura.kernel.execution.code_history_compaction import CompactablePrefixMode
from perdura.kernel.run.transcript import (
    run_generation_turns,
)
from perdura.primitive.identities import RunId, StepSeq

_RUN = RunId("run-0")
_SUMMARY = "Steps 0-1 gathered the inputs."


@pytest.fixture
def recorded_context() -> ContextState:
    return long_context(
        runs=2,
        steps_per_run=3,
        messages_per_run=1,
    ).state


def test_every_prior_turn_is_assembled_when_nothing_was_summarized(
    recorded_context: ContextState,
) -> None:
    steps = recorded_context.steps_of(_RUN)

    turns = run_generation_turns(
        recorded_context,
        prior_steps=steps,
        history=CodeHistoryState(),
    )

    assert tuple(int(turn.step_index) for turn in turns) == (0, 1, 2)
    assert tuple(turn.step_id for turn in turns) == tuple(
        step.step_id for step in steps
    )


def test_a_summarized_turn_is_not_assembled_at_all(
    recorded_context: ContextState,
) -> None:
    steps = recorded_context.steps_of(_RUN)
    history = CodeHistoryState(
        compacted_text=_SUMMARY,
        compacted_until_step_index=StepSeq(1),
        compacted_prefix_mode=CompactablePrefixMode.RETAINED_TURNS_SUMMARY,
    )

    turns = run_generation_turns(
        recorded_context,
        prior_steps=steps,
        history=history,
    )

    assert tuple(int(turn.step_index) for turn in turns) == (2,)
    assert tuple(turn.step_id for turn in turns) == (steps[2].step_id,)


def test_an_indexed_code_history_withdraws_no_turn(
    recorded_context: ContextState,
) -> None:
    steps = recorded_context.steps_of(_RUN)
    indexed = CodeHistoryState(
        compacted_text="Steps 0-1 initialize the workflow.",
        compacted_until_step_index=StepSeq(1),
    )

    turns = run_generation_turns(recorded_context, prior_steps=steps, history=indexed)

    assert tuple(int(turn.step_index) for turn in turns) == (0, 1, 2)
    assert tuple(turn.step_id for turn in turns) == tuple(
        step.step_id for step in steps
    )
