from __future__ import annotations

import pytest
from perdura.kernel.context.scheduling.definitions import (
    CANCEL_SCHEDULE,
    schedule_command_definitions,
)
from perdura.kernel.context.scheduling.models import (
    CancelSchedule,
    DeliveryRetryTarget,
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
    SuspendDeadlineTarget,
    WorkDeadlineTarget,
)
from perdura.kernel.context.scheduling.reducer import (
    ScheduleTransitionError,
    decide_cancel_schedule,
    decide_fire_schedule,
    decide_register_schedule,
    reduce_schedule_cancelled,
    reduce_schedule_fired,
    reduce_schedule_registered,
)
from perdura.kernel.execution.models import (
    AttemptOrdinal,
)
from perdura.primitive.identities import (
    DeliveryId,
    MessageId,
    RunId,
    StepId,
    WorkItemId,
)
from transitions import MachineError


def _registered_state() -> tuple[ScheduleState, ScheduleId]:
    schedule_id = ScheduleId("schedule-1")
    registration = decide_register_schedule(
        RegisterSchedule(
            schedule_id=schedule_id,
            purpose=SchedulePurpose.EVENT_TIMER,
            due_at=10.0,
            target=EventTimerTarget(
                subscription_id=SubscriptionId("subscription-1"),
                fire_ordinal=FireOrdinal(1),
            ),
        ),
        ScheduleState(),
    )
    return reduce_schedule_registered(ScheduleState(), registration), schedule_id


def test_all_schedule_purposes_have_closed_typed_targets() -> None:
    registrations = (
        RegisterSchedule(
            schedule_id=ScheduleId("event"),
            purpose=SchedulePurpose.EVENT_TIMER,
            due_at=1.0,
            target=EventTimerTarget(
                subscription_id=SubscriptionId("sub"),
                fire_ordinal=FireOrdinal(2),
            ),
        ),
        RegisterSchedule(
            schedule_id=ScheduleId("delivery"),
            purpose=SchedulePurpose.DELIVERY_RETRY,
            due_at=3.0,
            target=DeliveryRetryTarget(
                delivery_id=DeliveryId("delivery-1"),
                next_attempt=AttemptOrdinal(4),
            ),
        ),
        RegisterSchedule(
            schedule_id=ScheduleId("deadline"),
            purpose=SchedulePurpose.WORK_DEADLINE,
            due_at=4.0,
            target=WorkDeadlineTarget(
                registration_id=MessageId("wait-registration"),
                work_item_id=WorkItemId("work-1"),
            ),
        ),
        RegisterSchedule(
            schedule_id=ScheduleId("suspend"),
            purpose=SchedulePurpose.SUSPEND_DEADLINE,
            due_at=5.0,
            target=SuspendDeadlineTarget(
                run_id=RunId("run-1"), step_id=StepId("step-1"), timeout_seconds=1.0
            ),
        ),
    )

    assert {registration.purpose for registration in registrations} == set(
        SchedulePurpose
    )


def test_purpose_and_target_must_match() -> None:
    with pytest.raises(ValueError, match=r"purpose.*target"):
        RegisterSchedule(
            schedule_id=ScheduleId("mismatch"),
            purpose=SchedulePurpose.DELIVERY_RETRY,
            due_at=1.0,
            target=EventTimerTarget(
                subscription_id=SubscriptionId("sub"),
                fire_ordinal=FireOrdinal(1),
            ),
        )


def test_fire_transitions_pending_schedule_to_terminal_fired() -> None:
    state, schedule_id = _registered_state()

    fired = decide_fire_schedule(
        FireSchedule(schedule_id=schedule_id, fired_at=10.0), state
    )
    reduced = reduce_schedule_fired(state, fired)

    assert reduced.require(schedule_id).phase is SchedulePhase.FIRED
    with pytest.raises(MachineError):
        decide_cancel_schedule(
            CancelSchedule(
                schedule_id=schedule_id,
                reason=ScheduleCancelReason.REQUESTED,
                message_id=MessageId("cancel-after-fire"),
                occurred_at=11.0,
            ),
            reduced,
        )


def test_cancel_transitions_pending_schedule_to_terminal_cancelled() -> None:
    state, schedule_id = _registered_state()

    cancelled = decide_cancel_schedule(
        CancelSchedule(
            schedule_id=schedule_id,
            reason=ScheduleCancelReason.OWNER_CANCELLED,
            message_id=MessageId("schedule-cancelled"),
            occurred_at=10.0,
        ),
        state,
    )
    reduced = reduce_schedule_cancelled(state, cancelled)

    assert reduced.require(schedule_id).phase is SchedulePhase.CANCELLED
    with pytest.raises(MachineError):
        decide_fire_schedule(
            FireSchedule(schedule_id=schedule_id, fired_at=11.0), reduced
        )


def test_schedule_cannot_fire_before_due_time() -> None:
    state, schedule_id = _registered_state()

    with pytest.raises(ScheduleTransitionError, match="not due"):
        decide_fire_schedule(FireSchedule(schedule_id=schedule_id, fired_at=9.0), state)


def test_schedule_id_cannot_be_registered_twice() -> None:
    state, schedule_id = _registered_state()

    with pytest.raises(ScheduleTransitionError, match="already exists"):
        decide_register_schedule(
            RegisterSchedule(
                schedule_id=schedule_id,
                purpose=SchedulePurpose.EVENT_TIMER,
                due_at=20.0,
                target=EventTimerTarget(
                    subscription_id=SubscriptionId("subscription-2"),
                    fire_ordinal=FireOrdinal(2),
                ),
            ),
            state,
        )


def test_standalone_cancel_definition_uses_the_existing_schedule_decision() -> None:
    (definition,) = schedule_command_definitions(ScheduleState.model_validate)

    assert definition.name == CANCEL_SCHEDULE
    assert tuple(str(name) for name in definition.emitted_message_names) == (
        "schedule.cancelled",
    )
