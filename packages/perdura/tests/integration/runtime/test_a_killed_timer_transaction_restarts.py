"""A timer registration or occurrence and its schedule commit together."""

from __future__ import annotations

import asyncio
from multiprocessing.connection import Connection
from pathlib import Path

import aiosqlite
import pytest
from helpers.active_code_run import create_native_context
from helpers.actor_deadline import actor_test_deadline
from helpers.context_view import view_context
from helpers.host_crash import hold_host_at_cut, kill_host_at_cut
from helpers.native_external_runs import native_external_runs
from perdura.abi.plugin.events import (
    FIRE_EVENT_TIMER,
    REGISTER_EVENT_SUBSCRIPTION,
    EventSubscription,
    EventSubscriptionOrigin,
    FireEventTimer,
    FireOrdinal,
    RegisterEventSubscription,
    SubscriptionId,
    TimerEverySource,
)
from perdura.kernel.context.events.commands import derive_event_schedule_id
from perdura.kernel.context.events.messages import (
    EVENT_FIRED,
    EVENT_SUBSCRIPTION_REGISTERED,
)
from perdura.kernel.context.scheduling.models import SchedulePhase
from perdura.kernel.messaging.command import Command
from perdura.primitive.identities import CommandId, ContextId, MessageId, OccurredAt

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.storage")]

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
        schedule_message_id=MessageId("fire-reservation"),
        next_schedule_message_id=MessageId("renewal-reservation"),
    ),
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
            schedule_message_id=MessageId("arm-reservation"),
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
            assert _FIRST not in {item.schedule_id for item in initial.schedules}
        else:
            assert initial.subscription(_SUBSCRIPTION).fire_count == int(
                cut == "fire-after"
            )
            # The next occurrence takes the place of the one that fired.
            (schedule,) = initial.schedules
            assert schedule.schedule_id == (_SECOND if cut == "fire-after" else _FIRST)
            assert schedule.phase is SchedulePhase.PENDING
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
        (renewal,) = recovered.schedules
        assert renewal.schedule_id == _SECOND
        assert renewal.phase is SchedulePhase.PENDING
        assert renewal.due_at == OccurredAt(20)
        (occurrence,) = await reopened.contexts.read_after(
            owner, first.first_position - 1, limit=1
        )
        assert occurrence[2].meta.name == EVENT_FIRED
        assert not recovered.open_code_runs
        assert not recovered.running_code
        assert not recovered.code_run_ends
