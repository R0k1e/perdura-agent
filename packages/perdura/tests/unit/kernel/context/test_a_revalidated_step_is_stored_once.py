"""A commit that rebuilds unchanged Steps does not serialize them again."""

from __future__ import annotations

import pytest
from helpers.long_context_history import LONG_CONTEXT_ID, long_context
from helpers.observed_step_history import (
    with_observed_namespaces,
    with_revalidated_steps,
)
from perdura.kernel.context.current_state import plan_context_state_commit
from perdura.kernel.context.partitions.legacy_execution import CONTEXT_STEP
from perdura.kernel.context.state import ContextState
from perdura.kernel.messaging.actor_current_state import ActorStateOwnerId
from perdura.kernel.run import step_storage
from perdura.primitive.identities import LogPosition

OWNER = ActorStateOwnerId(str(LONG_CONTEXT_ID))


def _plan(previous: ContextState, resulting: ContextState):
    return plan_context_state_commit(
        previous,
        resulting,
        resulting_position=LogPosition(previous.log_position + 1),
        owner_id=OWNER,
    )


def _step_delta(plan):
    return next(
        (
            delta
            for delta in plan.partition_deltas
            if delta.partition is CONTEXT_STEP.partition
            and any(CONTEXT_STEP.owns_key(item.record_key) for item in delta.upserts)
        ),
        None,
    )


def test_equal_new_steps_are_planned_without_serializing_them(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = with_observed_namespaces(
        long_context(runs=1, steps_per_run=24, messages_per_run=0).state,
        variables=8,
        excerpt_bytes=64,
    )
    observed = sum(step.execution is not None for step in state.steps)
    parsed: list[object] = []
    original = step_storage.parse_json_value

    def counted(text):
        parsed.append(text)
        return original(text)

    monkeypatch.setattr(step_storage, "parse_json_value", counted)
    first = with_revalidated_steps(state)
    assert _step_delta(_plan(state, first)) is None
    assert len(parsed) == observed

    rebuilt = with_revalidated_steps(first)
    assert all(
        before is not after and before == after
        for before, after in zip(first.steps, rebuilt.steps, strict=True)
    )
    parsed.clear()
    assert _step_delta(_plan(first, rebuilt)) is None
    assert parsed == []

    last = rebuilt.steps[-2]
    changed = rebuilt.model_copy(
        update={
            "steps": (
                *rebuilt.steps[:-2],
                last.model_copy(
                    update={
                        "execution": last.execution.model_copy(
                            update={"execution_ms": last.execution.execution_ms + 1}
                        )
                    }
                ),
                rebuilt.steps[-1],
            )
        }
    )
    parsed.clear()
    delta = _step_delta(_plan(rebuilt, with_revalidated_steps(changed)))
    assert delta is not None
    assert [
        upsert.record_key
        for upsert in delta.upserts
        if CONTEXT_STEP.owns_key(upsert.record_key)
    ] == [CONTEXT_STEP.key(str(last.step_id))]
    assert len(parsed) == 1
