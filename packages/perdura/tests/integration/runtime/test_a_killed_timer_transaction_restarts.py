"""A registration or an occurrence and the next time of its timer commit together."""

from __future__ import annotations

import asyncio
from multiprocessing.connection import Connection
from pathlib import Path

import aiosqlite
import pytest
from helpers.active_code_run import create_native_context
from helpers.actor_deadline import actor_test_deadline
from helpers.context_store import CONTEXT, open_context_store, reopen_context_store
from helpers.context_view import view_context
from helpers.event_rows import EVENT_COMMANDS, register, waiting_timers
from helpers.host_crash import hold_host_at_cut, kill_host_at_cut
from helpers.native_external_runs import native_external_runs
from helpers.stored_context import StoredContext
from perdura.abi.plugin.events import (
    FIRE_EVENT_TIMER,
    REGISTER_EVENT_SUBSCRIPTION,
    EventSubscription,
    EventSubscriptionOrigin,
    FireEventTimer,
    FireOrdinal,
    RegisterEventSubscription,
    SubscriptionHoldReason,
    SubscriptionId,
    TimerEverySource,
)
from perdura.app.schedule_executor import DurableScheduleExecutor
from perdura.kernel.context.events.commands import resume_subscription_command
from perdura.kernel.context.events.firing_rows import hold_subscription
from perdura.kernel.context.events.messages import (
    EVENT_FIRED,
    EVENT_SUBSCRIPTION_REGISTERED,
    EVENT_TIMER_MISSED,
)
from perdura.kernel.context.events.models import derive_event_schedule_id
from perdura.kernel.messaging.command import Command
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
)

pytestmark = pytest.mark.anyio

_SUBSCRIPTION = SubscriptionId("restart-timer")
_FIRST = derive_event_schedule_id(_SUBSCRIPTION, FireOrdinal(1))
_SECOND = derive_event_schedule_id(_SUBSCRIPTION, FireOrdinal(2))
_FIRE = Command(
    command_id=CommandId("restart-timer-fire"),
    name=FIRE_EVENT_TIMER,
    data=FireEventTimer(
        schedule_id=_FIRST,
        fired_at=OccurredAt(20),
        event_message_id=MessageId("timer-fired"),
    ),
)

_RESUME = resume_subscription_command(
    CommandId("restart-timer-resume"), _SUBSCRIPTION, OccurredAt(14)
)


def _register(owner: ContextId) -> Command:
    return Command(
        command_id=CommandId("restart-timer-register"),
        name=REGISTER_EVENT_SUBSCRIPTION,
        data=RegisterEventSubscription(
            subscription=EventSubscription(
                subscription_id=_SUBSCRIPTION,
                owner_context_id=owner,
                origin=EventSubscriptionOrigin.AGENT,
                filesystem_source=None,
                source=TimerEverySource(seconds=5, max_fires=2),
            ),
            occurred_at=OccurredAt(10),
            event_message_id=MessageId("timer-registered"),
        ),
    )


def _timer_writer(root: Path, connection: Connection, cut: str) -> None:
    async def run() -> None:
        operation, when = cut.split("-")
        async with native_external_runs(root) as opened:
            owner = await create_native_context(opened)
            command = _register(owner)
            if operation == "fire":
                await opened.commands.submit(
                    owner, command, deadline=actor_test_deadline()
                )
                command = _FIRE
            commit = aiosqlite.Connection.commit

            async def commit_at_timer(database):
                rows = await database.execute_fetchall(
                    "SELECT name FROM message_log WHERE command_id = ? ORDER BY seq",
                    (command.command_id,),
                )
                if rows:
                    name = (
                        EVENT_FIRED
                        if operation == "fire"
                        else EVENT_SUBSCRIPTION_REGISTERED
                    )
                    assert [row[0] for row in rows] == [name]
                    if when == "before":
                        hold_host_at_cut(connection, str(owner).encode())
                await commit(database)
                if rows:
                    hold_host_at_cut(connection, str(owner).encode())

            with pytest.MonkeyPatch.context() as patch:
                patch.setattr(aiosqlite.Connection, "commit", commit_at_timer)
                await opened.commands.submit(
                    owner, command, deadline=actor_test_deadline()
                )

    asyncio.run(run())


@pytest.mark.parametrize(
    "cut", ["register-before", "register-after", "fire-before", "fire-after"]
)
async def test_a_killed_timer_transaction_preserves_its_occurrence(
    tmp_path: Path, cut: str
) -> None:
    owner = ContextId((await kill_host_at_cut(_timer_writer, tmp_path, cut)).decode())
    async with native_external_runs(tmp_path, recover=True) as reopened:
        initial = await view_context(reopened.contexts, owner)
        if cut == "register-before":
            assert _SUBSCRIPTION not in {
                item.subscription.subscription_id for item in initial.subscriptions
            }
            assert not initial.waiting_timers
        else:
            assert initial.subscription(_SUBSCRIPTION).fire_count == int(
                cut == "fire-after"
            )
            # The next occurrence takes the place of the one that fired.
            (timer,) = initial.waiting_timers
            assert timer.schedule_id == (_SECOND if cut == "fire-after" else _FIRST)
        if cut.startswith("register"):
            await reopened.commands.submit(
                owner, _register(owner), deadline=actor_test_deadline()
            )
        first = await reopened.commands.submit(
            owner, _FIRE, deadline=actor_test_deadline()
        )
        duplicate = await reopened.commands.submit(
            owner, _FIRE, deadline=actor_test_deadline()
        )
        assert first == duplicate
        recovered = await view_context(reopened.contexts, owner)
        assert recovered.subscription(_SUBSCRIPTION).fire_count == 1
        (renewal,) = recovered.waiting_timers
        assert renewal.schedule_id == _SECOND
        assert renewal.due_at == OccurredAt(20)
        (occurrence,) = await reopened.contexts.read_after(
            owner, first.first_position - 1, limit=1
        )
        assert occurrence[2].meta.name == EVENT_FIRED
        assert not recovered.open_code_runs
        assert not recovered.running_code
        assert not recovered.code_run_ends


def _clock_writer(root: Path, connection: Connection, cut: str) -> None:
    """Resume a paused timer, or fire it by the schedule clock, up to the cut."""

    async def run() -> None:
        operation, when = cut.split("-")
        store = await open_context_store(root / "domain.db")
        await register(store, str(_SUBSCRIPTION), TimerEverySource(seconds=5), at=10)
        context = StoredContext(store, commands=EVENT_COMMANDS, time=12.0)
        clock = DurableScheduleExecutor(runtime=context)
        if operation == "resume":
            await store.step(
                lambda tx: hold_subscription(
                    tx,
                    _SUBSCRIPTION,
                    reason=SubscriptionHoldReason.CONSECUTIVE_FAILURES,
                )
            )
        commit = aiosqlite.Connection.commit

        async def commit_at_cut(database):
            if when == "before":
                hold_host_at_cut(connection, b"")
            await commit(database)
            hold_host_at_cut(connection, b"")

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(aiosqlite.Connection, "commit", commit_at_cut)
            if operation == "resume":
                await context.submit(_RESUME)
            context.time = 15.0
            await clock.reconcile(CONTEXT)

    asyncio.run(run())


@pytest.mark.parametrize(
    "cut", ["resume-before", "resume-after", "fire-before", "fire-after"]
)
async def test_a_timer_goes_on_once_after_its_host_was_killed(
    tmp_path: Path, cut: str
) -> None:
    await kill_host_at_cut(_clock_writer, tmp_path, cut)
    store = await reopen_context_store(tmp_path / "domain.db")
    context = StoredContext(store, commands=EVENT_COMMANDS, time=16.0)
    clock = DurableScheduleExecutor(runtime=context)
    if cut.startswith("resume"):
        # The caller got no answer and asks again.
        await context.submit(_RESUME)
    # A resume at 14 waits for 15, which passed with no Host to fire it, as did
    # the 15 whose firing was not committed.
    assert await clock.reconcile(CONTEXT) == OccurredAt(20)
    context.time = 20.0
    assert await clock.reconcile(CONTEXT) == OccurredAt(25)

    fired = await store.log.read_by_name(EVENT_FIRED, after=LogPosition(0), limit=9)
    told = await store.log.read_by_name(
        EVENT_TIMER_MISSED, after=LogPosition(0), limit=9
    )
    assert (len(fired), len(told)) == ((2, 0) if cut == "fire-after" else (1, 1))
    (timer,) = await store.read(waiting_timers)
    assert (timer.fire_count, timer.missed_count) == (len(fired), len(told))
    await store.log.close()
