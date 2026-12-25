"""A schedule ends once, and its identity belongs to one schedule."""

from __future__ import annotations

from pathlib import Path

from helpers.context_store import open_context_store
from helpers.conversation_rows import CONVERSATION_ROWS
from helpers.event_rows import EVENT_COMMANDS, register
from helpers.row_commands import commit, refuse
from perdura.abi.plugin.events import (
    FIRE_EVENT_TIMER,
    FireEventTimer,
    FireOrdinal,
    SubscriptionId,
    TimerEverySource,
)
from perdura.kernel.context.events.commands import derive_event_schedule_id
from perdura.kernel.context.rows import SCHEDULE
from perdura.kernel.context.scheduling.definitions import CANCEL_SCHEDULE
from perdura.kernel.context.scheduling.models import (
    CancelSchedule,
    EventTimerTarget,
    ScheduleCancelReason,
    SchedulePurpose,
    ScheduleRecord,
)
from perdura.kernel.messaging.command_refusal import CommandDecisionRefused
from perdura.primitive.identities import MessageId, OccurredAt

_WATCH = SubscriptionId("watch")
_FIRST = derive_event_schedule_id(_WATCH, FireOrdinal(1))


async def test_a_cancelled_schedule_does_not_fire(tmp_path: Path) -> None:
    store = await open_context_store(tmp_path / "domain.db", *CONVERSATION_ROWS)
    await register(store, "watch", TimerEverySource(seconds=10))

    assert await commit(
        store,
        EVENT_COMMANDS,
        CANCEL_SCHEDULE,
        CancelSchedule(
            schedule_id=_FIRST,
            reason=ScheduleCancelReason.OWNER_CANCELLED,
            message_id=MessageId("schedule-cancelled"),
            occurred_at=OccurredAt(11.0),
        ),
        command_id="cancel",
    ) == ("schedule.cancelled",)
    await refuse(
        store,
        EVENT_COMMANDS,
        FIRE_EVENT_TIMER,
        FireEventTimer(
            schedule_id=_FIRST,
            fired_at=OccurredAt(30.0),
            schedule_message_id=MessageId("schedule-fired"),
            event_message_id=MessageId("fired"),
            next_schedule_message_id=MessageId("next"),
        ),
        error=CommandDecisionRefused,
        match="pending schedule",
    )
    await store.log.close()


async def test_schedule_id_cannot_be_registered_twice(tmp_path: Path) -> None:
    held = ScheduleRecord(
        schedule_id=_FIRST,
        purpose=SchedulePurpose.EVENT_TIMER,
        due_at=OccurredAt(20.0),
        target=EventTimerTarget(
            subscription_id=SubscriptionId("another"), fire_ordinal=FireOrdinal(2)
        ),
    )
    store = await open_context_store(tmp_path / "domain.db", *CONVERSATION_ROWS, held)

    try:
        await register(store, "watch", TimerEverySource(seconds=10))
    except CommandDecisionRefused as refused:
        assert "already exists" in str(refused)
    else:
        raise AssertionError("The second registration of the identity committed")
    assert await store.read(lambda rows: rows.all(SCHEDULE)) == (held,)
    await store.log.close()
