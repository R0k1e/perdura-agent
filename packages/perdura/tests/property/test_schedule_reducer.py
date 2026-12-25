"""A pending time ends once, and the same writes leave the same rows."""

from __future__ import annotations

import pytest
from helpers.context_store import CONTEXT
from helpers.held_contexts import HeldContext
from hypothesis import given
from hypothesis import strategies as st
from perdura.abi.plugin.events import (
    CancelEventSubscription,
    EventSubscription,
    EventSubscriptionOrigin,
    FireEventTimer,
    FireOrdinal,
    RegisterEventSubscription,
    SubscriptionId,
    TimerEverySource,
)
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.context.events.commands import derive_event_schedule_id
from perdura.kernel.context.events.firing_rows import fire_timer
from perdura.kernel.context.events.subscription_rows import (
    cancel_subscription,
    register_subscription,
)
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.rows import SCHEDULE
from perdura.kernel.context.scheduling.models import (
    SchedulePhase,
)
from perdura.primitive.identities import MessageId, OccurredAt

_WATCH = SubscriptionId("subscription-property")
_SCHEDULE = derive_event_schedule_id(_WATCH, FireOrdinal(1))


def _ended(
    registered_at: float, seconds: int, delay: float, cancel: bool
) -> HeldContext:
    held = HeldContext(
        ContextRecord(
            context_id=CONTEXT,
            parent_context_id=None,
            layer=AgentRole.PERSONAL,
            instructions="",
        )
    )
    registration = RegisterEventSubscription(
        subscription=EventSubscription(
            subscription_id=_WATCH,
            owner_context_id=CONTEXT,
            source=TimerEverySource(seconds=seconds, max_fires=1),
            filesystem_source=None,
            action=None,
            origin=EventSubscriptionOrigin.AGENT,
        ),
        event_message_id=MessageId("registered"),
        schedule_message_id=MessageId("registered:timer"),
        occurred_at=OccurredAt(registered_at),
    )
    held.write(lambda tx: register_subscription(tx, registration))
    at = OccurredAt(registered_at + seconds + delay)
    if cancel:
        dropped = CancelEventSubscription(
            subscription_id=_WATCH,
            event_message_id=MessageId("cancelled"),
            schedule_message_id=MessageId("cancelled:schedule"),
            occurred_at=at,
        )
        held.write(lambda tx: cancel_subscription(tx, dropped))
    else:
        fired = FireEventTimer(
            schedule_id=_SCHEDULE,
            fired_at=at,
            schedule_message_id=MessageId("fired:schedule"),
            event_message_id=MessageId("fired"),
            next_schedule_message_id=None,
        )
        held.write(lambda tx: fire_timer(tx, fired))
        with pytest.raises(ValueError, match="requires a pending schedule"):
            held.write(lambda tx: fire_timer(tx, fired))
    return held


@given(
    registered_at=st.integers(min_value=0, max_value=1_000_000_000).map(float),
    seconds=st.integers(min_value=1, max_value=1_000_000),
    delay=st.integers(min_value=0, max_value=1_000_000).map(float),
    cancel=st.booleans(),
)
def test_a_pending_time_ends_once_and_the_same_writes_leave_the_same_rows(
    registered_at: float,
    seconds: int,
    delay: float,
    cancel: bool,
) -> None:
    left = _ended(registered_at, seconds, delay, cancel)
    right = _ended(registered_at, seconds, delay, cancel)

    (schedule,) = left.ask(lambda rows: rows.all(SCHEDULE))
    assert schedule.phase is (
        SchedulePhase.CANCELLED if cancel else SchedulePhase.FIRED
    )
    assert right.ask(lambda rows: rows.all(SCHEDULE)) == (schedule,)
