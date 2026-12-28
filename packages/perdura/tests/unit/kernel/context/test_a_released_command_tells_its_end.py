"""The last end of a command a release ran on a timer is told, a success too."""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.context_store import CONTEXT, open_context_store
from perdura.abi.execution.code_run_notify import CodeRunNotify
from perdura.abi.plugin.events import (
    EventFunctionAction,
    EventSubscriptionOrigin,
    SubscriptionId,
    TimerEventValue,
    TimerEverySource,
)
from perdura.kernel.context.events.models import (
    EventSubscriptionRecord,
    HeldSubscription,
    event_action_id,
)
from perdura.kernel.context.events.occurrences import EventOccurrence
from perdura.kernel.context.events.projections import (
    firing_notify,
    subscription_ended_by,
)
from perdura.kernel.context.scheduling.models import FireOrdinal, ScheduleId
from perdura.primitive.identities import MessageId, OccurredAt

_TIMER = SubscriptionId("timer")
_ALWAYS, _ON_FAILURE = CodeRunNotify.ALWAYS, CodeRunNotify.ON_FAILURE


def _firing(
    ordinal: int, action: EventFunctionAction, *, selected: bool | None = None
) -> EventOccurrence:
    return EventOccurrence(
        message_id=MessageId(f"fired-{ordinal}"),
        subscription_id=_TIMER,
        occurred_at=OccurredAt(float(ordinal)),
        source=TimerEventValue(
            schedule_id=ScheduleId(f"time-{ordinal}"),
            fired_at=OccurredAt(float(ordinal)),
            fire_ordinal=FireOrdinal(ordinal),
        ),
        action=None if selected is False else event_action_id(action),
        command_selected=selected,
        waits=selected is None,
    )


@pytest.mark.parametrize(
    ("function", "chosen", "skipped", "expected"),
    [
        ("released_command_0123456789ab", _ON_FAILURE, False, _ALWAYS),
        # The release skipped the last firing, as this command still waited.
        ("released_command_0123456789ab", _ON_FAILURE, True, _ALWAYS),
        ("released_command_0123456789ab", CodeRunNotify.NEVER, False, None),
        ("look", _ON_FAILURE, False, None),
    ],
)
async def test_only_a_released_command_tells_a_last_end_nobody_asked_for(
    tmp_path: Path,
    function: str,
    chosen: CodeRunNotify,
    skipped: bool,
    expected: CodeRunNotify | None,
) -> None:
    action = EventFunctionAction(
        name=function, code=f"async def {function}(event):\n    pass\n"
    )
    record = EventSubscriptionRecord(
        subscription=HeldSubscription(
            subscription_id=_TIMER,
            owner_context_id=CONTEXT,
            source=TimerEverySource(seconds=5, max_fires=3),
            filesystem_source=None,
            action=event_action_id(action),
            notify=chosen,
            origin=EventSubscriptionOrigin.AGENT,
        ),
        registered_message_id=MessageId("registered"),
        registered_at=OccurredAt(0.0),
        fire_count=3,
    )
    first = _firing(1, action, selected=True)
    last = _firing(2, action, selected=True) if skipped else _firing(3, action)
    later = (_firing(3, action, selected=False),) if skipped else ()
    store = await open_context_store(
        tmp_path / "domain.db", record, action, first, last, *later
    )
    notify, ended = await store.read(
        lambda rows: (
            [firing_notify(rows, firing, record) for firing in (first, last)],
            [
                subscription_ended_by(rows, firing.code_run_id)
                for firing in (first, last)
            ],
        )
    )
    await store.log.close()

    assert notify == [chosen, expected or chosen]
    assert ended == [None, _TIMER]
