"""What a Context waits for, and what fired, is asked of its rows and facts."""

from collections.abc import Callable
from contextlib import AbstractAsyncContextManager, nullcontext
from pathlib import Path
from typing import Any, cast

import pytest
from helpers.actor_deadline import actor_test_deadline
from helpers.context_store import CONTEXT, ContextStore, open_context_store
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.notice.message_name import MessageName
from perdura.abi.plugin.events import (
    REGISTER_EVENT_SUBSCRIPTION,
    EventSubscription,
    EventSubscriptionOrigin,
    EventSubscriptionStatus,
    RegisterEventSubscription,
    SubscriptionHoldReason,
    SubscriptionId,
    TimerEverySource,
)
from perdura.app.application_boundary import MutationCallContext
from perdura.app.event_use_cases import EventUseCases
from perdura.app.schedule_executor import DurableScheduleExecutor
from perdura.kernel.context.events.firing_rows import FIRING_COMMANDS, hold_subscription
from perdura.kernel.context.events.subscription_rows import SUBSCRIPTION_COMMANDS
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import (
    AppendReceipt,
    CommandCommitReceipt,
    MessageLogPage,
)
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
)
from returns.pipeline import is_successful

_COMMANDS = {**FIRING_COMMANDS, **SUBSCRIPTION_COMMANDS}
_WATCH = SubscriptionId("watch")
_CALL = cast("Any", None)


class _Runtime:
    """The ports of the event use cases and the schedule clock, on one store."""

    def __init__(self, store: ContextStore, now: float) -> None:
        self._store = store
        self.now = now

    def hold(self) -> AbstractAsyncContextManager[None]:
        return nullcontext()

    def command_time(self) -> OccurredAt:
        return OccurredAt(self.now)

    def new_deadline(self) -> LocalDeadline:
        return actor_test_deadline()

    async def read[AnswerT](
        self, *asked: ContextId | Callable[[ContextRows], AnswerT]
    ) -> AnswerT:
        return await self._store.read(
            cast("Callable[[ContextRows], AnswerT]", asked[-1])
        )

    async def read_by_name(
        self,
        _call: object,
        _context_id: ContextId,
        name: MessageName,
        *,
        after: LogPosition,
        limit: int,
    ) -> MessageLogPage:
        return await self._store.log.read_by_name(name, after=after, limit=limit)

    async def read_command_receipt(
        self, _call: object, _context_id: ContextId, command_id: CommandId
    ) -> CommandCommitReceipt | None:
        return await self._store.log.read_command_receipt(command_id)

    async def submit(self, *sent: object, **_deadline: object) -> AppendReceipt:
        command = cast("Command", sent[-1])
        done = await self._store.run(
            _COMMANDS, command.name, command.data, command_id=str(command.command_id)
        )
        return done.receipt


async def _watching(tmp_path: Path) -> ContextStore:
    store = await open_context_store(tmp_path / "domain.db")
    await store.run(
        _COMMANDS,
        REGISTER_EVENT_SUBSCRIPTION,
        RegisterEventSubscription(
            subscription=EventSubscription(
                subscription_id=_WATCH,
                owner_context_id=CONTEXT,
                source=TimerEverySource(seconds=10),
                filesystem_source=None,
                action=None,
                origin=EventSubscriptionOrigin.AGENT,
            ),
            event_message_id=MessageId("registered"),
            schedule_message_id=MessageId("registered:timer"),
            occurred_at=OccurredAt(100.0),
        ),
        command_id="register",
    )
    return store


async def test_a_due_timer_fires_once_and_shows_what_it_did(tmp_path: Path) -> None:
    store = await _watching(tmp_path)
    runtime = _Runtime(store, now=105.0)
    clock = DurableScheduleExecutor(
        runtime=cast("Any", runtime),
        deliveries=cast("Any", None),
        clock=lambda: runtime.now,
    )
    assert await clock.reconcile(CONTEXT) == 110.0
    runtime.now = 111.0
    assert await clock.reconcile(CONTEXT) == 120.0

    events = EventUseCases(cast("Any", runtime), public_base_url="http://localhost")
    (listed,) = (await events.list_events(_CALL, CONTEXT)).unwrap()
    assert (listed.fire_count, listed.next_fire_at) == (1, 120.0)
    (fired,) = (await events.list_event_activity(_CALL, CONTEXT)).unwrap()
    assert fired.event_id == _WATCH
    planned = (
        await events.list_event_schedule(_CALL, CONTEXT, since=0.0, until=141.0)
    ).unwrap()
    assert [item.scheduled_at for item in planned] == [120.0, 130.0, 140.0]
    absent = await events.list_event_activity(_CALL, CONTEXT, event_id="nothing")
    assert not is_successful(absent)
    await store.log.close()


@pytest.mark.parametrize("held", (True, False))
async def test_only_a_paused_timer_resumes_from_its_next_time(
    tmp_path: Path, held: bool
) -> None:
    store = await _watching(tmp_path)
    if held:
        await store.step(
            lambda tx: hold_subscription(
                tx, _WATCH, reason=next(iter(SubscriptionHoldReason))
            )
        )
    events = EventUseCases(
        cast("Any", _Runtime(store, now=125.0)), public_base_url="http://localhost"
    )
    call = MutationCallContext.model_construct(
        call=_CALL, idempotency_key=IdempotencyKey("resume-1")
    )
    resumed = await events.resume_event(call, CONTEXT, _WATCH)
    assert is_successful(resumed) is held
    if held:
        assert resumed.unwrap().status is EventSubscriptionStatus.ACTIVE
    (listed,) = (await events.list_events(_CALL, CONTEXT)).unwrap()
    assert listed.next_fire_at == (130.0 if held else 110.0)
    cancelled = await events.cancel_event(call, CONTEXT, _WATCH)
    assert is_successful(cancelled)
    (listed,) = (await events.list_events(_CALL, CONTEXT)).unwrap()
    assert (listed.status, listed.next_fire_at) == (
        EventSubscriptionStatus.CANCELLED,
        None,
    )
    await store.log.close()
