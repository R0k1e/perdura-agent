"""Replay and command-batch contract for Context-owned provider delivery."""

from __future__ import annotations

from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
    revalidate_closed_frozen_model,
)
from perdura.abi.plugin.delivery import DeliveryErrorCategory, DeliveryPolicy
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.communication.messages import (
    DELIVERY_REQUESTED,
    DeliveryRequested,
    DeliveryTargetKind,
    HostControlDeliveryBinding,
    ImDeliveryTarget,
)
from perdura.kernel.context.aggregate_reduction import (
    reduce_context_schedule,
)
from perdura.kernel.context.communication import (
    reduce_context_communication,
    reduce_context_delivery,
    select_context_delivery,
)
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.scheduling.messages import (
    SCHEDULE_CANCELLED,
    SCHEDULE_FIRED,
    SCHEDULE_REGISTERED,
)
from perdura.kernel.context.scheduling.models import (
    DeliveryRetryTarget,
    SchedulePhase,
    SchedulePurpose,
    ScheduleRegistered,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.delivery.commands import (
    AcknowledgedDeliveryOutcome,
    FailedDeliveryOutcome,
    FireDeliveryRetry,
    RecordDeliveryOutcome,
    StartDeliveryAttempt,
)
from perdura.kernel.delivery.definitions import (
    decide_fire_retry_batch,
    decide_record_outcome_batch,
    decide_start_attempt_batch,
)
from perdura.kernel.delivery.messages import (
    DELIVERY_ATTEMPTED,
    DELIVERY_FAILED,
    DELIVERY_SUCCEEDED,
)
from perdura.kernel.delivery.models import (
    DeliveryError,
    DeliveryPhase,
    ProviderReceipt,
)
from perdura.kernel.execution.models import (
    AttemptOrdinal,
)
from perdura.primitive.identities import (
    ContextId,
    DeliveryId,
    EndpointId,
    MessageId,
    OccurredAt,
    ScheduleId,
)
from pydantic import BaseModel


def _state() -> ContextState:
    context_id = ContextId("context-1")
    return ContextState(
        record=ContextRecord(
            context_id=context_id,
            parent_context_id=None,
            layer=AgentRole.PERSONAL,
            title="Delivery owner",
            instructions="Deliver provider messages",
            opened_message_id=MessageId("opened-1"),
        ),
    )


def _message(name: str, message_id: str, at: float, data: BaseModel) -> Message:
    return Message(
        meta=MessageMeta(
            id=MessageId(message_id),
            name=name,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id="actor:test",
            ),
            at=OccurredAt(at),
        ),
        data=data,
    )


def _requested_state() -> ContextState:
    return _as_context(
        reduce_context_communication(
            _state(),
            _message(
                DELIVERY_REQUESTED,
                "delivery-requested-1",
                2.0,
                DeliveryRequested(
                    delivery_id=DeliveryId("delivery-1"),
                    message_id=MessageId("posted-1"),
                    endpoint_id=EndpointId("im:slack:workspace"),
                    provider_target=ImDeliveryTarget(
                        kind=DeliveryTargetKind.IM,
                        provider="slack",
                        chat_id="workspace",
                        profile_id=None,
                        profile_owner=None,
                        binding=HostControlDeliveryBinding(),
                    ),
                ),
            ),
        )
    )


def _as_context(state: BaseModel) -> ContextState:
    return revalidate_closed_frozen_model(
        state,
        model_type=ContextState,
        location="test_job_delivery_integration._as_context",
    )


def test_delivery_requested_initializes_delivery_once() -> None:
    state = _requested_state()

    delivery = state.delivery.require(DeliveryId("delivery-1"))
    assert delivery.message_id == MessageId("posted-1")


def test_retry_outcome_and_fire_are_atomic_context_batches() -> None:
    requested = _requested_state()
    policy = DeliveryPolicy(
        timeout_seconds=5.0,
        max_attempts=2,
        backoff_seconds=(2.0,),
    )
    start = StartDeliveryAttempt(
        delivery_id=DeliveryId("delivery-1"),
        attempt=AttemptOrdinal(1),
        message_id=MessageId("attempt-1"),
        occurred_at=OccurredAt(3.0),
    )
    delivery, schedules = select_context_delivery(requested)
    start_batch = decide_start_attempt_batch(
        start,
        delivery,
        schedules,
        policy,
    )
    assert tuple(message.meta.name for message in start_batch) == (DELIVERY_ATTEMPTED,)
    active = _as_context(reduce_context_delivery(requested, start_batch[0]))

    outcome = RecordDeliveryOutcome(
        delivery_id=DeliveryId("delivery-1"),
        attempt=AttemptOrdinal(1),
        outcome=FailedDeliveryOutcome(
            error=DeliveryError(
                category=DeliveryErrorCategory.TIMEOUT,
                detail="provider timed out",
                possibly_delivered=True,
            )
        ),
        port_supports_idempotency=True,
        outcome_message_id=MessageId("failed-1"),
        companion_message_id=MessageId("schedule-registered-1"),
        retry_schedule_id=ScheduleId("delivery-retry-1"),
        occurred_at=OccurredAt(4.0),
    )
    delivery, schedules = select_context_delivery(active)
    retry_batch = decide_record_outcome_batch(
        outcome,
        delivery,
        schedules,
        policy,
    )
    assert tuple(message.meta.name for message in retry_batch) == (
        DELIVERY_FAILED,
        SCHEDULE_REGISTERED,
    )
    retry_wait = active
    for fact in retry_batch:
        retry_wait = _as_context(
            reduce_context_delivery(retry_wait, fact)
            if fact.meta.name == DELIVERY_FAILED
            else reduce_context_schedule(retry_wait, fact)
        )
    assert retry_wait.delivery.require(DeliveryId("delivery-1")).phase is (
        DeliveryPhase.RETRY_WAIT
    )

    fire = FireDeliveryRetry(
        delivery_id=DeliveryId("delivery-1"),
        attempt=AttemptOrdinal(2),
        schedule_id=ScheduleId("delivery-retry-1"),
        fired_at=OccurredAt(6.0),
        schedule_fired_message_id=MessageId("schedule-fired-1"),
        attempted_message_id=MessageId("attempt-2"),
    )
    delivery, schedules = select_context_delivery(retry_wait)
    fire_batch = decide_fire_retry_batch(
        fire,
        delivery,
        schedules,
        policy,
    )
    assert tuple(message.meta.name for message in fire_batch) == (
        SCHEDULE_FIRED,
        DELIVERY_ATTEMPTED,
    )
    fired = retry_wait
    for fact in fire_batch:
        fired = _as_context(
            reduce_context_schedule(fired, fact)
            if fact.meta.name == SCHEDULE_FIRED
            else reduce_context_delivery(fired, fact)
        )
    assert fired.schedules.require(ScheduleId("delivery-retry-1")).phase is (
        SchedulePhase.FIRED
    )
    assert fired.delivery.require(DeliveryId("delivery-1")).active_attempt == 2


def test_success_cancels_an_existing_pending_retry_in_the_same_batch() -> None:
    requested = _requested_state()
    policy = DeliveryPolicy(
        timeout_seconds=5.0,
        max_attempts=2,
        backoff_seconds=(2.0,),
    )
    start = StartDeliveryAttempt(
        delivery_id=DeliveryId("delivery-1"),
        attempt=AttemptOrdinal(1),
        message_id=MessageId("attempt-1"),
        occurred_at=OccurredAt(3.0),
    )
    delivery, schedules = select_context_delivery(requested)
    active = _as_context(
        reduce_context_delivery(
            requested,
            decide_start_attempt_batch(
                start,
                delivery,
                schedules,
                policy,
            )[0],
        )
    )
    with_pending_retry = _as_context(
        reduce_context_schedule(
            active,
            _message(
                SCHEDULE_REGISTERED,
                "registered-1",
                3.0,
                ScheduleRegistered(
                    schedule_id=ScheduleId("delivery-retry-1"),
                    purpose=SchedulePurpose.DELIVERY_RETRY,
                    due_at=OccurredAt(10.0),
                    target=DeliveryRetryTarget(
                        delivery_id=DeliveryId("delivery-1"),
                        next_attempt=AttemptOrdinal(2),
                    ),
                ),
            ),
        )
    )
    command = RecordDeliveryOutcome(
        delivery_id=DeliveryId("delivery-1"),
        attempt=AttemptOrdinal(1),
        outcome=AcknowledgedDeliveryOutcome(
            receipt=ProviderReceipt(receipt_id="provider-receipt")
        ),
        port_supports_idempotency=False,
        outcome_message_id=MessageId("succeeded-1"),
        companion_message_id=MessageId("cancelled-1"),
        retry_schedule_id=None,
        occurred_at=OccurredAt(4.0),
    )

    delivery, schedules = select_context_delivery(with_pending_retry)
    batch = decide_record_outcome_batch(
        command,
        delivery,
        schedules,
        policy,
    )

    assert tuple(message.meta.name for message in batch) == (
        DELIVERY_SUCCEEDED,
        SCHEDULE_CANCELLED,
    )
