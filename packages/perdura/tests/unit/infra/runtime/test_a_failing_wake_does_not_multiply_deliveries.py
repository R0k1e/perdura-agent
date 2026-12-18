"""A wake that fails before reading leaves its input for the next wake once.

Each case drives one Context through a real ContextActor on SQLite: events
wake executions that fail before their first Step, and the Messages nobody
read wait. However many executions fail, each unread Message keeps only the
delivery it arrived with, because the delivery carried into an execution is
released when that execution settles; the next wake reads each of them once, and an execution that does read
receives every one of them.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.aging_context import (
    AgingContext,
    open_aging_context,
    recover_aging_context,
)
from perdura.abi.execution.run_inbox_delivery import RunInboxDeliveryPhase
from perdura.abi.execution.run_phase import RunPhase
from perdura.kernel.context.execution_input import pending_context_deliveries
from perdura.primitive.identities import MessageId, RunId

pytestmark = [pytest.mark.anyio, pytest.mark.no_dashboard_release_input]


def _event(label: str) -> MessageId:
    return MessageId(f"{label}-event")


def _left(failures: int) -> list[MessageId]:
    return [_event(f"failing-{index}") for index in range(failures)]


async def _fail_repeatedly(context: AgingContext, failures: int) -> list[RunId]:
    await context.read_wake("settled")
    return [await context.failing_wake(f"failing-{index}") for index in range(failures)]


@pytest.mark.parametrize("failures", [2, 8])
async def test_repeated_failing_wakes_keep_one_delivery_per_unread_message(
    tmp_path: Path, failures: int
) -> None:
    async with open_aging_context(tmp_path) as context:
        failed = await _fail_repeatedly(context, failures)
        state = context.state
        assert all(state.run(run_id).phase is RunPhase.FAILED for run_id in failed)

        deliveries = {
            message_id: state.inbox.deliveries_of_message(message_id)
            for message_id in _left(failures)
        }
        assert [len(given) for given in deliveries.values()] == [1] * failures
        assert not [
            delivery
            for run_id in failed
            for delivery in state.inbox.pending(run_id)
            if state.inbox.first_delivery(delivery.message_id) != delivery
        ]
        assert {item.phase for given in deliveries.values() for item in given} == {
            RunInboxDeliveryPhase.PENDING
        }
        assert [item.message_id for item in pending_context_deliveries(state)] == _left(
            failures
        )

        recovered = await recover_aging_context(tmp_path, context.definitions)
        assert recovered.inbox.deliveries == state.inbox.deliveries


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


async def test_the_execution_that_reads_receives_every_input_the_failures_left(
    tmp_path: Path,
) -> None:
    failures = 4
    async with open_aging_context(tmp_path) as context:
        await _fail_repeatedly(context, failures)
        reader = await context.read_wake("reader")
        state = context.state

        (step,) = state.steps_of(reader)
        left = _left(failures)
        assert [
            message_id for message_id in step.inbox_message_ids if message_id in left
        ] == left
        assert all(state.inbox.has_consumed(message_id) for message_id in left)
        assert pending_context_deliveries(state) == ()
