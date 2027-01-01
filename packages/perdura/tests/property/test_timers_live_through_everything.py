"""Timers through random waits, sleeps, restarts, pauses, updates and cancellations."""

from __future__ import annotations

import random
from pathlib import Path

import pytest
from helpers.context_store import CONTEXT, open_context_store
from helpers.event_rows import EVENT_COMMANDS, register, whole_subscription
from helpers.stored_context import StoredContext
from perdura.abi.plugin.events import (
    UPDATE_EVENT_SUBSCRIPTION,
    EventSubscription,
    EventSubscriptionStatus,
    RecurringTimerEventSource,
    SubscriptionHoldReason,
    TimerCronSource,
    TimerEventValue,
    TimerEverySource,
    UpdateEventSubscription,
)
from perdura.app.schedule_executor import DurableScheduleExecutor
from perdura.kernel.context.events.commands import (
    cancel_subscription_command,
    resume_subscription_command,
    resumed_timer_due,
)
from perdura.kernel.context.events.firing_rows import hold_subscription
from perdura.kernel.context.events.messages import EVENT_TIMER_MISSED
from perdura.kernel.context.events.models import (
    EventSubscriptionRecord,
    EventTimerMissed,
)
from perdura.kernel.context.rows import EVENT_OCCURRENCE, SUBSCRIPTION
from perdura.kernel.messaging.command import Command
from perdura.primitive.identities import (
    CommandId,
    LogPosition,
    MessageId,
    OccurredAt,
    SubscriptionId,
)

# Close to the change to summer time in Berlin, so that a cron timer crosses it.
_START = 1_774_745_000.0


def _source(chance: random.Random) -> RecurringTimerEventSource:
    bound = chance.choice((None, None, 2, 3, 5))
    if chance.random() < 0.6:
        return TimerEverySource(
            seconds=chance.choice((7.0, 12.5, 60.0, 3600.0)), max_fires=bound
        )
    return TimerCronSource(
        cron_expr=chance.choice(("* * * * *", "*/5 * * * *", "30 2 * * *")),
        timezone_name=chance.choice((None, "Europe/Berlin")),
        max_fires=bound,
    )


@pytest.mark.parametrize("seed", range(12))
async def test_a_timer_waits_for_a_time_ahead_or_for_none(
    tmp_path: Path, seed: int
) -> None:
    chance = random.Random(seed)
    store = await open_context_store(tmp_path / "domain.db")
    context = StoredContext(store, commands=EVENT_COMMANDS, time=_START)
    timers = [SubscriptionId(f"timer-{number}") for number in range(3)]
    for timer in timers:
        await register(store, timer, _source(chance), at=_START)
    clock = DurableScheduleExecutor(runtime=context)

    for step in range(60):
        timer = chance.choice(timers)
        held = await store.read(lambda rows, key=timer: rows.get(SUBSCRIPTION, key))
        assert held is not None
        act = chance.choices(
            ("wait", "sleep", "restart", "pause", "resume", "update", "cancel"),
            (10, 2, 2, 2, 4, 1, 0.2),
        )[0]
        now = OccurredAt(context.time)
        if act == "wait":
            context.time += chance.choice((1, 5, 30, 60))
        elif act == "sleep":
            context.time += chance.choice((61, 700, 90_000))
        elif act == "restart":
            context.time += chance.choice((0, 20, 90_000))
            clock = DurableScheduleExecutor(runtime=context)
        elif act == "pause" and held.status is EventSubscriptionStatus.ACTIVE:
            await store.step(
                lambda tx, key=timer: hold_subscription(
                    tx, key, reason=SubscriptionHoldReason.CONSECUTIVE_FAILURES
                )
            )
        elif act == "resume" and held.status is EventSubscriptionStatus.PAUSED:
            await context.submit(
                CONTEXT, resume_subscription_command(CommandId(f"{step}"), timer, now)
            )
        elif act == "update" and held.status is EventSubscriptionStatus.ACTIVE:
            source = _source(chance)
            if source.max_fires is None or source.max_fires > held.fire_count:
                whole = await store.read(
                    lambda rows, key=timer: whole_subscription(rows, key)
                )
                await context.submit(CONTEXT, _updated(step, whole, source, now))
        elif act == "cancel" and held.status is EventSubscriptionStatus.ACTIVE:
            await context.submit(
                CONTEXT, cancel_subscription_command(CommandId(f"{step}"), timer, now)
            )

        due = await clock.reconcile(CONTEXT)
        asked = len(context.submitted)
        assert await clock.reconcile(CONTEXT) == due
        assert len(context.submitted) == asked
        records = await store.read(lambda rows: rows.all(SUBSCRIPTION))
        waiting = [_waits(record) for record in records]
        ahead = [time for time in waiting if time is not None]
        assert due == min(ahead, default=None)
        assert all(time > context.time for time in ahead)

    fired = await store.read(lambda rows: rows.all(EVENT_OCCURRENCE))
    missed = await store.log.read_by_name(
        EVENT_TIMER_MISSED, after=LogPosition(0), limit=5_000
    )
    for record in await store.read(lambda rows: rows.all(SUBSCRIPTION)):
        own = record.subscription.subscription_id
        # No firing is lost, repeated or counted for another timer.
        assert [
            occurrence.source.fire_ordinal
            for occurrence in fired
            if occurrence.subscription_id == own
            and isinstance(occurrence.source, TimerEventValue)
        ] == list(range(1, record.fire_count + 1))
        assert record.missed_count == sum(
            fact.data.missed_count
            for _position, _version, fact in missed
            if isinstance(fact.data, EventTimerMissed)
            and fact.data.subscription_id == own
        )
    await store.log.close()


def _waits(record: EventSubscriptionRecord) -> OccurredAt | None:
    """The time a timer waits for: one while it is active, and else none."""

    active = record.status is EventSubscriptionStatus.ACTIVE
    assert (record.waits_until is not None) is active
    return record.waits_until


def _updated(
    step: int,
    whole: EventSubscription,
    source: RecurringTimerEventSource,
    at: OccurredAt,
) -> Command:
    return Command(
        command_id=CommandId(f"{step}"),
        name=UPDATE_EVENT_SUBSCRIPTION,
        data=UpdateEventSubscription(
            subscription=whole.model_copy(update={"source": source}),
            event_message_id=MessageId(f"{step}-updated"),
            occurred_at=at,
        ),
    )


@pytest.mark.parametrize("seed", range(50))
async def test_a_resumed_interval_keeps_its_rhythm(tmp_path: Path, seed: int) -> None:
    chance = random.Random(seed)
    seconds = chance.choice((0.25, 1.5, 7.0, 60.0, 3600.0))
    store = await open_context_store(tmp_path / "domain.db")
    timer = await register(store, "timer", TimerEverySource(seconds=seconds), at=_START)
    held = await store.read(lambda rows: rows.get(SUBSCRIPTION, timer))
    assert held is not None and held.due_at is not None
    now = held.due_at + chance.choice((-0.1, 0.0, seconds, chance.random() * 9_000))

    walked = float(held.due_at)
    while walked <= now:
        walked += seconds

    assert resumed_timer_due(held, OccurredAt(now)) == walked
    await store.log.close()


async def test_a_short_interval_resumes_after_a_year(tmp_path: Path) -> None:
    """It is not walked: a millisecond has thirty thousand million times in one."""

    store = await open_context_store(tmp_path / "domain.db")
    timer = await register(store, "timer", TimerEverySource(seconds=0.001), at=_START)
    held = await store.read(lambda rows: rows.get(SUBSCRIPTION, timer))
    assert held is not None
    now = _START + 365 * 86_400

    due = resumed_timer_due(held, OccurredAt(now))

    assert due is not None and 0 < due - now <= 0.001_001
    await store.log.close()
