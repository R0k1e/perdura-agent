"""A timer whose subscription ended does not fire."""

from __future__ import annotations

from pathlib import Path

from helpers.context_store import open_context_store
from helpers.conversation_rows import CONVERSATION_ROWS
from helpers.event_rows import EVENT_COMMANDS, register
from helpers.row_commands import commit, refuse
from perdura.abi.plugin.events import (
    CANCEL_EVENT_SUBSCRIPTION,
    FIRE_EVENT_TIMER,
    CancelEventSubscription,
    FireEventTimer,
    FireOrdinal,
    SubscriptionId,
    TimerEverySource,
)
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.events.models import derive_event_schedule_id
from perdura.primitive.identities import MessageId, OccurredAt

_WATCH = SubscriptionId("watch")
_FIRST = derive_event_schedule_id(_WATCH, FireOrdinal(1))


async def test_a_cancelled_timer_does_not_fire(tmp_path: Path) -> None:
    store = await open_context_store(tmp_path / "domain.db", *CONVERSATION_ROWS)
    await register(store, "watch", TimerEverySource(seconds=10))

    assert await commit(
        store,
        EVENT_COMMANDS,
        CANCEL_EVENT_SUBSCRIPTION,
        CancelEventSubscription(
            subscription_id=_WATCH,
            event_message_id=MessageId("cancelled"),
            occurred_at=OccurredAt(11.0),
        ),
        command_id="cancel",
    ) == ("event.subscription_cancelled",)
    await refuse(
        store,
        EVENT_COMMANDS,
        FIRE_EVENT_TIMER,
        FireEventTimer(
            schedule_id=_FIRST,
            fired_at=OccurredAt(30.0),
            event_message_id=MessageId("fired"),
        ),
        error=ContextCommandRefused,
        match="waits for it",
    )
    await store.log.close()
