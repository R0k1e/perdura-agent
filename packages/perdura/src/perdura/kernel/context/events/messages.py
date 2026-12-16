"""Canonical Job event Messages and state reducer."""

from __future__ import annotations

from functools import reduce

from perdura.abi.notice.message import Message, require_closed_frozen_model_instance
from perdura.abi.notice.message_name import MessageName, parse_message_name
from perdura.abi.plugin.events import (
    EventSubscriptionStatus,
    SpawnActionSpec,
    TimerEventValue,
)
from perdura.kernel.context.events.models import (
    EventFired,
    EventSourceConditionFailed,
    EventState,
    EventSubscriptionCancelled,
    EventSubscriptionRegistered,
    EventSubscriptionResumed,
    EventSubscriptionUpdated,
    EventTimerMissed,
    SpawnFireReference,
)
from perdura.kernel.context.events.source_failure import (
    SOURCE_FAILURE_MESSAGE_NAMES,
    SOURCE_FAILURE_PAYLOADS,
)
from perdura.kernel.context.scheduling.models import (
    EventTimerTarget,
    ScheduleCancelled,
    ScheduleCancelReason,
    ScheduleId,
    SchedulePhase,
    ScheduleState,
)
from perdura.kernel.context.scheduling.reducer import reduce_schedule_cancelled
from perdura.primitive.identities import ContextId
from pydantic import BaseModel

EVENT_SUBSCRIPTION_REGISTERED = parse_message_name("event.subscription_registered")
EVENT_SUBSCRIPTION_UPDATED = parse_message_name("event.subscription_updated")
EVENT_SUBSCRIPTION_CANCELLED = parse_message_name("event.subscription_cancelled")
EVENT_SUBSCRIPTION_RESUMED = parse_message_name("event.subscription_resumed")
EVENT_FIRED = parse_message_name("event.fired")
EVENT_SOURCE_CONDITION_FAILED = parse_message_name("event.source_condition_failed")
EVENT_TIMER_MISSED = parse_message_name("event.timer_missed")

EVENT_PAYLOADS: tuple[tuple[MessageName, type[BaseModel]], ...] = (
    (EVENT_SUBSCRIPTION_REGISTERED, EventSubscriptionRegistered),
    (EVENT_SUBSCRIPTION_UPDATED, EventSubscriptionUpdated),
    (EVENT_SUBSCRIPTION_CANCELLED, EventSubscriptionCancelled),
    (EVENT_SUBSCRIPTION_RESUMED, EventSubscriptionResumed),
    (EVENT_FIRED, EventFired),
    (EVENT_SOURCE_CONDITION_FAILED, EventSourceConditionFailed),
    (EVENT_TIMER_MISSED, EventTimerMissed),
    *SOURCE_FAILURE_PAYLOADS,
)
_SOURCE_FAILURE_MODELS = dict(SOURCE_FAILURE_PAYLOADS)


def reduce_event_message(state: BaseModel, message: Message) -> EventState:
    current = require_closed_frozen_model_instance(
        state,
        model_type=EventState,
        location="event_messages.reduce_event_message.state",
    )
    if message.meta.name == EVENT_SUBSCRIPTION_REGISTERED:
        payload = _payload(message, EventSubscriptionRegistered)
        return current.register(
            payload.subscription,
            message.meta.id,
            code_goal_revision=payload.code_goal_revision,
        )
    if message.meta.name == EVENT_SUBSCRIPTION_UPDATED:
        payload = _payload(message, EventSubscriptionUpdated)
        return current.update(payload.subscription)
    if message.meta.name == EVENT_SUBSCRIPTION_CANCELLED:
        payload = _payload(message, EventSubscriptionCancelled)
        return current.cancel(frozenset({payload.subscription_id}))
    if message.meta.name == EVENT_SUBSCRIPTION_RESUMED:
        resumed = _payload(message, EventSubscriptionResumed)
        return current.resume(resumed.subscription_id)
    if message.meta.name == EVENT_FIRED:
        payload = _payload(message, EventFired)
        record = current.require(payload.subscription_id)
        if record.status is not EventSubscriptionStatus.ACTIVE:
            raise ValueError(
                "event fire requires a subscription that was not cancelled; "
                f"subscription_id={payload.subscription_id!r}"
            )
        pending = record.pending_spawn_fire_id
        pending_at = record.pending_spawn_fired_at
        if isinstance(payload.action, SpawnFireReference):
            if (
                not isinstance(record.subscription.action, SpawnActionSpec)
                or not isinstance(payload.source, TimerEventValue)
                or payload.action.registration_id != record.registered_message_id
                or payload.action.selected != (pending is None)
            ):
                raise ValueError(
                    "Spawn fire does not match its retained subscription slot"
                )
            if payload.action.selected:
                pending = message.meta.id
                pending_at = message.meta.at
        elif payload.action != record.subscription.action:
            raise ValueError(
                "event fire action snapshot diverges from active subscription; "
                f"subscription_id={payload.subscription_id!r}"
            )
        return current.replace(
            record.model_copy(
                update={
                    "fire_count": record.fire_count + 1,
                    "last_fired_message_id": message.meta.id,
                    "pending_spawn_fire_id": pending,
                    "pending_spawn_fired_at": pending_at,
                }
            ),
        )
    if message.meta.name == EVENT_TIMER_MISSED:
        missed = _payload(message, EventTimerMissed)
        record = current.require(missed.subscription_id)
        if record.status is not EventSubscriptionStatus.ACTIVE:
            raise ValueError(
                "missed timer firings require an active subscription; "
                f"subscription_id={missed.subscription_id!r}"
            )
        return current.replace(
            record.model_copy(
                update={"missed_count": record.missed_count + missed.missed_count}
            )
        )
    if message.meta.name == EVENT_SOURCE_CONDITION_FAILED:
        _payload(message, EventSourceConditionFailed)
        return current
    if message.meta.name in SOURCE_FAILURE_MESSAGE_NAMES:
        # A source fact tells a Context about its source; it holds no state.
        _payload(message, _SOURCE_FAILURE_MODELS[message.meta.name])
        return current
    raise ValueError(
        "event_messages.reduce_event_message: unexpected Message; "
        f"message_id={message.meta.id!r} name={message.meta.name!r}"
    )


def close_subscriptions_of_ended_owners(
    *,
    events: EventState,
    schedules: ScheduleState,
    ended_context_ids: frozenset[ContextId],
) -> tuple[EventState, ScheduleState]:
    """Cancel every still-active subscription these ended Tasks owned.

    Delivery is addressed to the owning Task, so once that Task has ended the
    system records the cancellation its owner is no longer there to request and
    releases the pending timer schedule that would otherwise come due against a
    subscription nobody can act on. A subscription that is already cancelled or
    exhausted is left exactly as it is: it is not active, and how it stopped
    being active is the one thing still worth reading.
    """

    if not ended_context_ids:
        return events, schedules
    orphaned = frozenset(
        record.subscription.subscription_id
        for record in events.subscriptions
        if record.subscription.owner_context_id in ended_context_ids
        and not record.cancelled
        and (
            record.status is EventSubscriptionStatus.ACTIVE
            or record.pending_spawn_fire_id is not None
            or record.active_spawn_operation_id is not None
        )
    )
    if not orphaned:
        return events, schedules
    due_schedule_ids = sorted(
        schedule.schedule_id
        for schedule in schedules.schedules
        if schedule.phase is SchedulePhase.PENDING
        and isinstance(schedule.target, EventTimerTarget)
        and schedule.target.subscription_id in orphaned
    )
    return (
        events.cancel(orphaned),
        reduce(_release_owner_schedule, due_schedule_ids, schedules),
    )


def _release_owner_schedule(
    schedules: ScheduleState, schedule_id: ScheduleId
) -> ScheduleState:
    return reduce_schedule_cancelled(
        schedules,
        ScheduleCancelled(
            schedule_id=schedule_id,
            reason=ScheduleCancelReason.OWNER_CANCELLED,
        ),
    )


def _payload[PayloadT: BaseModel](message: Message, model: type[PayloadT]) -> PayloadT:
    return require_closed_frozen_model_instance(
        message.data,
        model_type=model,
        location=f"event_messages.payload message_id={message.meta.id!r}",
    )


__all__ = [
    "EVENT_FIRED",
    "EVENT_PAYLOADS",
    "EVENT_SOURCE_CONDITION_FAILED",
    "EVENT_SUBSCRIPTION_CANCELLED",
    "EVENT_SUBSCRIPTION_REGISTERED",
    "EVENT_SUBSCRIPTION_RESUMED",
    "EVENT_SUBSCRIPTION_UPDATED",
    "EVENT_TIMER_MISSED",
    "close_subscriptions_of_ended_owners",
    "reduce_event_message",
]
