"""A wake that fails before reading keeps its input once, for its own retry.

Each case drives one Context through a real ContextActor on SQLite: events
wake native Inferences that fail before they read, and the Messages nobody
read wait. However many Inferences fail, each unread Message stays one input,
held by the Inference it woke, so only that Inference's continuation reads it;
a later wake neither reads it nor copies it.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.aging_context import (
    AgingContext,
    open_aging_context,
    recover_aging_context,
)
from perdura.kernel.context.code_run_state import InferencePhase
from perdura.kernel.context.execution_input import pending_context_deliveries
from perdura.primitive.identities import MessageId, OperationId

pytestmark = [pytest.mark.anyio, pytest.mark.no_dashboard_release_input]


def _event(label: str) -> MessageId:
    return MessageId(f"{label}-event")


def _left(failures: int) -> list[MessageId]:
    return [_event(f"failing-{index}") for index in range(failures)]


async def _fail_repeatedly(context: AgingContext, failures: int) -> list[OperationId]:
    await context.read_wake("settled")
    return [await context.failing_wake(f"failing-{index}") for index in range(failures)]


@pytest.mark.parametrize("failures", [2, 8])
async def test_repeated_failing_wakes_keep_one_input_per_unread_message(
    tmp_path: Path, failures: int
) -> None:
    async with open_aging_context(tmp_path) as context:
        failed = await _fail_repeatedly(context, failures)
        state = context.state
        assert all(
            (admission := state.code_runs.inference_admission(inference_id)) is not None
            and admission.lifecycle is not None
            and admission.lifecycle.phase is InferencePhase.FAILED
            for inference_id in failed
        )

        left = _left(failures)
        held = {
            entry.message_id: entry.claimed_by
            for entry in state.conversation_inputs
            if entry.message_id in left
        }
        # Each unread Message is one input, held by the Inference it woke.
        assert list(held) == left
        assert [
            None if claim is None else claim.consumer_id for claim in held.values()
        ] == [str(inference_id) for inference_id in failed]
        assert not any(state.inbox.has_consumed(message_id) for message_id in left)
        assert state.inbox.deliveries == ()

        recovered = await recover_aging_context(tmp_path, context.definitions)
        assert recovered.conversation_inputs == state.conversation_inputs
        assert recovered.inbox == state.inbox


async def test_more_failed_wakes_add_one_delivery_per_message(
    tmp_path: Path,
) -> None:
    observed = {}
    for failures in (3, 9):
        root = tmp_path / str(failures)
        root.mkdir()
        async with open_aging_context(root) as context:
            await _fail_repeatedly(context, failures)
            state = context.state
            observed[failures] = (len(state.inbox.frames), len(state.inbox.deliveries))

    (frames_before, deliveries_before), (frames_after, deliveries_after) = (
        observed[3],
        observed[9],
    )
    assert deliveries_after - deliveries_before <= frames_after - frames_before


async def test_a_later_wake_leaves_the_input_a_failed_inference_holds(
    tmp_path: Path,
) -> None:
    failures = 4
    async with open_aging_context(tmp_path) as context:
        await _fail_repeatedly(context, failures)
        reader = await context.read_wake("reader")
        state = context.state

        admission = state.code_runs.inference_admission(reader)
        assert admission is not None
        left = _left(failures)
        read = (admission.origin.input_message_id, *admission.additional_input_ids)
        assert not [message_id for message_id in read if message_id in left]
        assert not any(state.inbox.has_consumed(message_id) for message_id in left)
        assert pending_context_deliveries(state) == ()
