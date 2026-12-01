from __future__ import annotations

from hypothesis import given
from hypothesis import strategies as st
from perdura.kernel.context.scheduling.models import (
    CancelSchedule,
    EventTimerTarget,
    FireOrdinal,
    FireSchedule,
    RegisterSchedule,
    ScheduleCancelReason,
    ScheduleId,
    SchedulePhase,
    SchedulePurpose,
    ScheduleState,
    SubscriptionId,
)
from perdura.kernel.context.scheduling.reducer import (
    decide_cancel_schedule,
    decide_fire_schedule,
    decide_register_schedule,
    reduce_schedule_cancelled,
    reduce_schedule_fired,
    reduce_schedule_registered,
)
from perdura.primitive.identities import MessageId


@given(
    due_at=st.floats(min_value=0.0, max_value=1e9, allow_nan=False),
    delay=st.floats(min_value=0.0, max_value=1e6, allow_nan=False),
    cancel=st.booleans(),
)
def test_decision_and_replay_reducer_reach_the_same_terminal_state(
    due_at: float,
    delay: float,
    cancel: bool,
) -> None:
    initial = ScheduleState()
    registered = decide_register_schedule(
        RegisterSchedule(
            schedule_id=ScheduleId("schedule-property"),
            purpose=SchedulePurpose.EVENT_TIMER,
            due_at=due_at,
            target=EventTimerTarget(
                subscription_id=SubscriptionId("subscription-property"),
                fire_ordinal=FireOrdinal(1),
            ),
        ),
        initial,
    )
    live_state = reduce_schedule_registered(initial, registered)
    replay_state = reduce_schedule_registered(ScheduleState(), registered)

    if cancel:
        terminal = decide_cancel_schedule(
            CancelSchedule(
                schedule_id=registered.schedule_id,
                reason=ScheduleCancelReason.REQUESTED,
                message_id=MessageId("schedule-cancelled"),
                occurred_at=due_at,
            ),
            live_state,
        )
        live_terminal = reduce_schedule_cancelled(live_state, terminal)
        replay_terminal = reduce_schedule_cancelled(replay_state, terminal)
        expected_phase = SchedulePhase.CANCELLED
    else:
        terminal = decide_fire_schedule(
            FireSchedule(
                schedule_id=registered.schedule_id,
                fired_at=due_at + delay,
            ),
            live_state,
        )
        live_terminal = reduce_schedule_fired(live_state, terminal)
        replay_terminal = reduce_schedule_fired(replay_state, terminal)
        expected_phase = SchedulePhase.FIRED

    assert live_terminal == replay_terminal
    assert live_terminal.require(registered.schedule_id).phase is expected_phase
