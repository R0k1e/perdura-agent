from __future__ import annotations

from contextlib import ExitStack
from typing import TYPE_CHECKING

import anyio
import pytest
from helpers.held_loop_clock import held_loop_clock
from loguru import logger
from opentelemetry.sdk.trace import TracerProvider
from perdura.kernel.actor.ref import (
    ActorAdmissionTimeoutError,
    ActorCaller,
    ActorClosedError,
    ActorFaultedError,
    ActorMailbox,
    ActorRef,
    ActorReplyTimeoutError,
    actor_caller,
)
from perdura.kernel.messaging.command import Command
from perdura.kernel.operation.deadline import LocalDeadline
from perdura.primitive.identities import (
    CommandId,
    CommandName,
    ContextId,
    OperationId,
    StepId,
)
from pydantic import BaseModel, ConfigDict

if TYPE_CHECKING:
    from loguru import Message as LogMessage


async def _ask_length(ref: ActorRef[str, int], value: str) -> int:
    return await ref.ask(value, deadline=_deadline())


def _deadline(*, after: float = 1.0) -> LocalDeadline:
    return LocalDeadline(anyio.current_time() + after)


async def _expect_reply_timeout(ref: ActorRef[str, int], value: str) -> None:
    with pytest.raises(ActorReplyTimeoutError):
        await ref.ask(value, deadline=_deadline(after=0.03))


@pytest.mark.anyio
async def test_generic_actor_ref_round_trips_one_typed_request() -> None:
    mailbox = ActorMailbox[str, int](actor_name="test", capacity=1)

    async def serve_once() -> None:
        request = await mailbox.receive()
        await request.reply(len(request.input))

    async with anyio.create_task_group() as task_group:
        task_group.start_soon(serve_once)

        reply = await _ask_length(mailbox.ref, "hello")

    assert reply == 5
    assert mailbox.capacity == 1
    await mailbox.close()


@pytest.mark.anyio
async def test_actor_ref_propagates_actor_failure_to_the_asker() -> None:
    mailbox = ActorMailbox[str, int](actor_name="test", capacity=1)

    async def fail_once() -> None:
        request = await mailbox.receive()
        await request.fail(ValueError("rejected input"))

    async with anyio.create_task_group() as task_group:
        task_group.start_soon(fail_once)

        with pytest.raises(ValueError, match="rejected input"):
            await mailbox.ref.ask("invalid", deadline=_deadline())

    await mailbox.close()


@pytest.mark.anyio
async def test_closed_actor_ref_rejects_new_requests_without_hanging() -> None:
    mailbox = ActorMailbox[str, int](actor_name="test", capacity=1)
    await mailbox.close()

    with pytest.raises(ActorClosedError, match="test"):
        await mailbox.ref.ask("late", deadline=_deadline())


def test_actor_mailbox_rejects_an_unbounded_or_empty_capacity() -> None:
    with pytest.raises(ValueError, match="capacity must be >= 1"):
        ActorMailbox[str, int](actor_name="test", capacity=0)


@pytest.mark.anyio
async def test_actor_ref_bounds_mailbox_admission_with_caller_deadline() -> None:
    mailbox = ActorMailbox[str, int](actor_name="test", capacity=1)
    async with anyio.create_task_group() as task_group:
        task_group.start_soon(_expect_reply_timeout, mailbox.ref, "first")
        await anyio.sleep(0)
        with pytest.raises(ActorAdmissionTimeoutError, match="admission timed out"):
            await mailbox.ref.ask("second", deadline=_deadline(after=0.01))
    await mailbox.close()


@pytest.mark.anyio
async def test_expired_queued_work_never_reaches_the_handler() -> None:
    mailbox = ActorMailbox[str, int](actor_name="test", capacity=1)

    await _expect_reply_timeout(mailbox.ref, "expired")

    async with anyio.create_task_group() as group:
        group.start_soon(_ask_length, mailbox.ref, "live")
        request = await mailbox.receive()
        try:
            assert request.input == "live"
        finally:
            await request.reply(4)

    await mailbox.close()


@pytest.mark.anyio
@pytest.mark.parametrize("cancel_caller", (False, True))
async def test_started_work_delivers_the_outcome_past_the_start_deadline(
    cancel_caller: bool,
) -> None:
    mailbox = ActorMailbox[str, int](actor_name="observed-actor", capacity=1)
    outcomes: list[int] = []
    records: list[LogMessage] = []
    sink = logger.add(records.append)
    try:
        with held_loop_clock() as clock:

            async def ask() -> None:
                outcomes.append(await mailbox.ref.ask("work", deadline=_deadline()))

            async with anyio.create_task_group() as caller:
                caller.start_soon(ask)
                request = await mailbox.receive()
                clock.advance(10)
                if cancel_caller:
                    caller.cancel_scope.cancel()
                with anyio.CancelScope(shield=True):
                    await anyio.sleep(0)
                    assert outcomes == []
                    await request.reply(9)
        assert outcomes == [9]
        assert not [
            record for record in records if "actor_request" in record.record["extra"]
        ]
    finally:
        logger.remove(sink)
        await mailbox.close()


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("fault", "expected_type"),
    (
        (None, ActorClosedError),
        (RuntimeError("actor reducer failed"), ActorFaultedError),
    ),
)
async def test_actor_terminal_state_fails_executing_and_buffered_asks_once(
    fault: RuntimeError | None,
    expected_type: type[ActorClosedError] | type[ActorFaultedError],
) -> None:
    mailbox = ActorMailbox[str, int](actor_name="test", capacity=1)
    executing_received = anyio.Event()
    failures: list[BaseException] = []

    async def hold_executing_request() -> None:
        await mailbox.receive()
        executing_received.set()
        await anyio.sleep_forever()

    async def ask(value: str) -> None:
        try:
            await mailbox.ref.ask(value, deadline=_deadline())
        except BaseException as error:
            failures.append(error)

    async with anyio.create_task_group() as task_group:
        task_group.start_soon(hold_executing_request)
        task_group.start_soon(ask, "executing")
        await executing_received.wait()
        task_group.start_soon(ask, "buffered")
        await anyio.sleep(0)
        if fault is None:
            await mailbox.close()
        if fault is not None:
            await mailbox.fault(fault)
        await anyio.sleep(0)
        task_group.cancel_scope.cancel()

    assert len(failures) == 2
    assert all(isinstance(error, expected_type) for error in failures)


@pytest.mark.anyio
async def test_an_ended_mailbox_answers_every_ask_wherever_it_stands() -> None:
    mailbox = ActorMailbox[str, int](actor_name="test", capacity=1)
    answers: dict[str, str] = {}

    async def ask(value: str) -> None:
        with pytest.raises(ActorClosedError) as answer:
            await mailbox.ref.ask(value, deadline=_deadline(after=600))
        answers[value] = str(answer.value)

    async with anyio.create_task_group() as callers:
        for value in ("started", "queued", "waiting for room"):
            callers.start_soon(ask, value)
            await anyio.wait_all_tasks_blocked()
            if value == "started":
                await mailbox.receive()
        # As the serving task does when it is cancelled: nothing is awaited.
        mailbox.end()
        callers.start_soon(ask, "late")

    unknown = "test has closed; whether this ask took effect is not known here"
    refused = "test is closed and rejects new asks"
    assert answers == {
        "started": unknown,
        "queued": unknown,
        "waiting for room": refused,
        "late": refused,
    }


@pytest.mark.anyio
async def test_actor_mailbox_fault_cause_is_none_until_faulted() -> None:
    """A diagnostic reader must be able to tell faulted apart from healthy.

    Reading committed actor state cannot distinguish the two: a faulted
    actor's last committed state looks identical to a healthy one's. This is
    the only surface that can.
    """

    mailbox = ActorMailbox[str, int](actor_name="test", capacity=1)
    assert mailbox.fault_cause is None

    cause = RuntimeError("actor reducer failed")
    await mailbox.fault(cause)

    assert mailbox.fault_cause is cause


@pytest.mark.anyio
async def test_actor_mailbox_fault_cause_stays_none_on_an_ordinary_close() -> None:
    mailbox = ActorMailbox[str, int](actor_name="test", capacity=1)

    await mailbox.close()

    assert mailbox.fault_cause is None


class _SensitiveCommandInput(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    secret: str


@pytest.mark.anyio
@pytest.mark.parametrize("task_bound", (False, True))
async def test_start_timeout_retains_safe_request_and_caller_evidence(
    task_bound: bool,
) -> None:
    records: list[LogMessage] = []
    sink = logger.add(records.append)
    mailbox = ActorMailbox[Command, int](actor_name="ContextActor(target)", capacity=1)
    provider = TracerProvider()
    command = Command(
        command_id=CommandId("safe-command-id"),
        name=CommandName("test.safe"),
        data=_SensitiveCommandInput(secret="payload-must-stay-private"),
    )
    try:
        with ExitStack() as caller:
            if task_bound:
                caller.enter_context(
                    actor_caller(
                        ActorCaller(
                            context_id=ContextId("caller-context"),
                            step_id=StepId("caller-step"),
                            operation_id=OperationId("caller-operation"),
                        )
                    )
                )
            caller.enter_context(
                provider.get_tracer("actor-test").start_as_current_span(
                    "caller",
                    attributes={}
                    if task_bound
                    else {
                        "perdura.context_id": "caller-context",
                        "perdura.step_id": "caller-step",
                        "perdura.operation_id": "caller-operation",
                    },
                )
            )
            with pytest.raises(ActorReplyTimeoutError) as timeout:
                await mailbox.ref.ask(command, deadline=_deadline(after=0.01))
    finally:
        await mailbox.close()
        logger.remove(sink)
        provider.shutdown()

    events = [record.record["extra"]["actor_request"] for record in records]
    assert len(events) == 1
    event = events[0]
    assert event["request_id"] in str(timeout.value)
    assert event["command_name"] == "test.safe"
    assert event["command_id"] == "safe-command-id"
    assert event["caller_context_id"] == "caller-context"
    assert event["caller_step_id"] == "caller-step"
    assert event["caller_operation_id"] == "caller-operation"
    assert event["enqueued_at"] <= event["admitted_at"]
    assert event["started_at"] is None
    assert event["replied_at"] is None
    assert event["cancellation_cause"] == "start_deadline"
    assert "payload-must-stay-private" not in str(records)
