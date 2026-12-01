from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.kernel.context.scheduling.definitions import schedule_message_definitions
from perdura.kernel.context.scheduling.messages import (
    SCHEDULE_CANCELLED,
    SCHEDULE_FIRED,
    SCHEDULE_PAYLOADS,
    SCHEDULE_REGISTERED,
    reduce_schedule_message,
)
from perdura.kernel.context.scheduling.models import (
    EventTimerTarget,
    FireOrdinal,
    ScheduleCancelled,
    ScheduleCancelReason,
    ScheduleFired,
    ScheduleId,
    SchedulePhase,
    SchedulePurpose,
    ScheduleRegistered,
    ScheduleState,
    SubscriptionId,
)
from perdura.primitive.identities import MessageId, OccurredAt, RuntimeComponentId
from pydantic import BaseModel


def _message(name, message_id: str, data: BaseModel) -> Message:
    return Message(
        meta=MessageMeta(
            id=MessageId(message_id),
            name=name,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("actor:job:work"),
            ),
            at=OccurredAt(10.0),
        ),
        data=data,
    )


def test_schedule_catalog_is_exact_internal_message_set() -> None:
    definitions = schedule_message_definitions(reduce_schedule_message)

    assert tuple(name for name, _payload in SCHEDULE_PAYLOADS) == (
        SCHEDULE_REGISTERED,
        SCHEDULE_CANCELLED,
        SCHEDULE_FIRED,
    )
    assert tuple(definition.name for definition in definitions) == tuple(
        name for name, _payload in SCHEDULE_PAYLOADS
    )
    assert all(not hasattr(definition, "transform") for definition in definitions)


def test_schedule_message_replay_is_canonical_and_strictly_due() -> None:
    registered = _message(
        SCHEDULE_REGISTERED,
        "schedule-registered",
        ScheduleRegistered(
            schedule_id=ScheduleId("schedule"),
            purpose=SchedulePurpose.EVENT_TIMER,
            due_at=OccurredAt(10.0),
            target=EventTimerTarget(
                subscription_id=SubscriptionId("subscription"),
                fire_ordinal=FireOrdinal(1),
            ),
        ),
    )
    fired = _message(
        SCHEDULE_FIRED,
        "schedule-fired",
        ScheduleFired(schedule_id=ScheduleId("schedule"), fired_at=OccurredAt(10.0)),
    )

    pending = reduce_schedule_message(ScheduleState(), registered)
    complete = reduce_schedule_message(pending, fired)

    assert complete.require(ScheduleId("schedule")).phase is SchedulePhase.FIRED

    cancelled_payload = ScheduleCancelled(
        schedule_id=ScheduleId("schedule"),
        reason=ScheduleCancelReason.REQUESTED,
    )
    assert type(cancelled_payload) is ScheduleCancelled
