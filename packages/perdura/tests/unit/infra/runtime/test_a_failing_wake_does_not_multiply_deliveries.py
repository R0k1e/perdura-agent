"""An input a failed Inference left passes to the next one, once.

Each case drives one Context on a real store: timer events wake native
Inferences that fail before they read, and the Messages nobody read wait.
However many Inferences fail, each unread Message stays one input: the next
Inference takes every input one that failed left, so none is lost, and none is
copied.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from helpers.context_store import CONTEXT
from helpers.lived_context import LivedContext, open_lived_context
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.plugin.events import (
    FIRE_EVENT_TIMER,
    REGISTER_EVENT_SUBSCRIPTION,
    EventSubscription,
    EventSubscriptionOrigin,
    FireEventTimer,
    RegisterEventSubscription,
    SubscriptionId,
    TimerAtSource,
)
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.context.code_run_state import InferencePhase
from perdura.kernel.context.rows import INFERENCE, INPUT, SCHEDULE
from perdura.kernel.context.scheduling.models import SchedulePhase
from perdura.kernel.execution.models import ErrorCategory
from perdura.kernel.run.failure import RunFailure
from perdura.primitive.identities import MessageId, OccurredAt, OperationId

pytestmark = [pytest.mark.anyio, pytest.mark.no_dashboard_release_input]

_FAILED = RunFailure(
    category=ErrorCategory.SANDBOX_FAILED,
    developer=DeveloperDiagnostic(summary="wake failed"),
    agent_sentence="This Agent did not complete.",
    exit_code=1,
)


def _event(label: str) -> MessageId:
    return MessageId(f"{label}-event")


def _left(failures: int) -> list[MessageId]:
    return [_event(f"failing-{index}") for index in range(failures)]


async def _fire(context: LivedContext, label: str) -> MessageId:
    """A one-shot timer is registered and fires."""

    at = context.time + 1
    await context.happens(
        REGISTER_EVENT_SUBSCRIPTION,
        RegisterEventSubscription(
            subscription=EventSubscription(
                filesystem_source=None,
                origin=EventSubscriptionOrigin.AGENT,
                subscription_id=SubscriptionId(f"{label}-timer"),
                owner_context_id=CONTEXT,
                source=TimerAtSource(fire_at=at + 1),
            ),
            event_message_id=MessageId(f"{label}-registered"),
            schedule_message_id=MessageId(f"{label}-scheduled"),
            occurred_at=OccurredAt(at),
        ),
    )
    (pending,) = (
        schedule
        for schedule in await context.read(lambda rows: rows.all(SCHEDULE))
        if schedule.phase is SchedulePhase.PENDING
    )
    await context.happens(
        FIRE_EVENT_TIMER,
        FireEventTimer(
            schedule_id=pending.schedule_id,
            fired_at=OccurredAt(context.time + 2),
            schedule_message_id=MessageId(f"{label}-fired"),
            event_message_id=_event(label),
            next_schedule_message_id=None,
        ),
    )
    context.time += 2
    return _event(label)


async def _read_wake(context: LivedContext, label: str) -> OperationId:
    """An event wakes an Inference, which reads it and replies."""

    inference = await context.goes_on(await _fire(context, label))
    await context.concludes(inference, "Read.")
    return inference.origin.operation_id


async def _fail_repeatedly(context: LivedContext, failures: int) -> list[OperationId]:
    await _read_wake(context, "settled")
    failed = []
    for index in range(failures):
        inference = await context.goes_on(await _fire(context, f"failing-{index}"))
        await context.fails(inference, _FAILED)
        failed.append(inference.origin.operation_id)
    return failed


@pytest.fixture
async def context(tmp_path: Path) -> AsyncIterator[LivedContext]:
    lived = await open_lived_context(tmp_path / "context.db", layer=AgentRole.WORKSPACE)
    try:
        yield lived
    finally:
        await lived.close()


@pytest.mark.parametrize("failures", [2, 8])
async def test_repeated_failing_wakes_keep_one_input_per_unread_message(
    context: LivedContext, tmp_path: Path, failures: int
) -> None:
    failed = await _fail_repeatedly(context, failures)
    for inference_id in failed:
        admission = await context.read(
            lambda rows, key=inference_id: rows.get(INFERENCE, key)
        )
        assert admission.lifecycle.phase is InferencePhase.FAILED

    left = _left(failures)
    inputs = await context.read(lambda rows: rows.all(INPUT))
    held = [entry for entry in inputs if entry.message_id in left]
    # Each unread Message is one input, handed on to the latest Inference.
    assert [entry.message_id for entry in held] == left
    assert [
        None if entry.claimed_by is None else entry.claimed_by.consumer_id
        for entry in held
    ] == [str(failed[-1])] * failures
    latest = await context.read(lambda rows: rows.get(INFERENCE, failed[-1]))
    assert list(latest.additional_input_ids) == left[:-1]

    reopened = await context.reopened(tmp_path / "context.db")
    try:
        assert await reopened.read(lambda rows: rows.all(INPUT)) == inputs
    finally:
        await reopened.close()


async def test_a_later_wake_reads_the_inputs_failed_inferences_left(
    context: LivedContext,
) -> None:
    failures = 4
    await _fail_repeatedly(context, failures)
    reader = await _read_wake(context, "reader")

    admission = await context.read(lambda rows: rows.get(INFERENCE, reader))
    left = _left(failures)
    assert admission.lifecycle.phase is InferencePhase.SUCCEEDED
    # The wake reads every input the failed Inferences left, each once.
    assert list(admission.additional_input_ids) == left
    inputs = await context.read(lambda rows: rows.all(INPUT))
    assert [
        entry.claimed_by.consumer_id
        for entry in inputs
        if entry.message_id in left and entry.claimed_by is not None
    ] == [str(reader)] * failures
    assert all(entry.claimed_by is not None for entry in inputs)
