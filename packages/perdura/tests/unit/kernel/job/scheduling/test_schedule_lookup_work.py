"""A schedule is found by its identity at a cost that does not grow with history."""

from __future__ import annotations

from helpers.work_counters import executed_lines
from perdura.kernel.context.scheduling.models import (
    EventTimerTarget,
    FireOrdinal,
    ScheduleId,
    SchedulePhase,
    SchedulePurpose,
    ScheduleRecord,
    ScheduleState,
    SubscriptionId,
)
from perdura.primitive.identities import OccurredAt


def _history(size: int) -> ScheduleState:
    return ScheduleState(
        schedules=tuple(
            ScheduleRecord(
                schedule_id=ScheduleId(f"schedule-{index:06d}"),
                purpose=SchedulePurpose.EVENT_TIMER,
                due_at=OccurredAt(float(index)),
                target=EventTimerTarget(
                    subscription_id=SubscriptionId(f"subscription-{index:06d}"),
                    fire_ordinal=FireOrdinal(1),
                ),
                phase=SchedulePhase.FIRED,
                fired_at=OccurredAt(float(index)),
            )
            for index in range(size)
        )
    )


def test_the_newest_schedule_is_found_at_the_same_cost_at_any_history() -> None:
    small, large = _history(20), _history(2000)
    for state in (small, large):
        state.get(ScheduleId("schedule-000000"))

    work = [
        executed_lines(
            lambda state=state: state.get(
                ScheduleId(f"schedule-{len(state.schedules) - 1:06d}")
            )
        )
        for state in (small, large)
    ]

    assert work[0] == work[1]
    newest = large.require(ScheduleId("schedule-001999"))
    assert newest.schedule_id == ScheduleId("schedule-001999")
    assert large.get(ScheduleId("schedule-missing")) is None
