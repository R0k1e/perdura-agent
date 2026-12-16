"""Pure event subscription Commands and atomic Message decisions."""

from __future__ import annotations

from datetime import datetime
from fnmatch import fnmatch
from hashlib import sha256
from zoneinfo import ZoneInfo

from apscheduler.triggers.cron import CronTrigger
from perdura.abi.execution.done_when import evaluate_condition
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_name import MessageName
from perdura.abi.plugin.events import (
    CancelEventSubscription,
    CodeActionSpec,
    EventSubscriptionStatus,
    FileEventSource,
    FileEventValue,
    FireEventTimer,
    FireOrdinal,
    RecordExternalEventFire,
    RecurringTimerEventSource,
    RegisterEventSubscription,
    ResumeEventSubscription,
    SpawnActionSpec,
    SubscriptionId,
    TimerAtSource,
    TimerCronSource,
    TimerEventSource,
    TimerEventValue,
    TimerEverySource,
    UpdateEventSubscription,
    WebhookEventSource,
    WebhookEventValue,
    WorkItemEventSource,
    WorkItemEventValue,
)
from perdura.kernel.communication.transform import MESSAGE_PREVIEW_CHARS
from perdura.kernel.context.events.messages import (
    EVENT_FIRED,
    EVENT_SOURCE_CONDITION_FAILED,
    EVENT_SUBSCRIPTION_CANCELLED,
    EVENT_SUBSCRIPTION_REGISTERED,
    EVENT_SUBSCRIPTION_RESUMED,
    EVENT_SUBSCRIPTION_UPDATED,
    EVENT_TIMER_MISSED,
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
    timer_fires_once,
)
from perdura.kernel.context.scheduling.messages import (
    SCHEDULE_CANCELLED,
    SCHEDULE_REGISTERED,
)
from perdura.kernel.context.scheduling.models import (
    EventTimerTarget,
    ScheduleCancelled,
    ScheduleCancelReason,
    ScheduleId,
    SchedulePhase,
    SchedulePurpose,
    ScheduleRecord,
    ScheduleRegistered,
    ScheduleState,
)
from perdura.kernel.messaging.idempotency import derive_intent_digest
from perdura.primitive.identities import (
    CommandName,
    MessageId,
    OccurredAt,
    RuntimeComponentId,
)
from perdura.primitive.text import clip_cell
from pydantic import BaseModel, ConfigDict
from returns.result import Failure


def decide_register_event_subscription(
    command: RegisterEventSubscription,
    events: EventState,
    schedules: ScheduleState,
    *,
    owner_ended: bool,
) -> tuple[Message, ...]:
    """Register one subscription, or record it closed when its owner has ended.

    A fire is delivered to the owning Task, so a subscription whose owner has
    already succeeded, failed, or been cancelled has nobody to deliver to.
    `close_subscriptions_of_ended_owners` closes the ones an owner held when it
    ended; a registration that commits afterwards -- the runtime's default
    resident-content watch, submitted from the Job's log observer after it read
    the Task as live, or an Agent operation still in flight when its Task was
    cancelled -- is this decision's to close. It is recorded and cancelled in
    the same batch, and a timer gets no schedule that would come due against
    it, so the owner's Job holds no watch or schedule for it.
    """

    subscription = command.subscription
    if events.get(subscription.subscription_id) is not None:
        raise ValueError(
            "event registration requires a unique subscription id; "
            f"subscription_id={subscription.subscription_id!r}"
        )
    source = subscription.source
    timer_armed = not owner_ended and isinstance(source, TimerEventSource)
    cron_due = (
        first_event_timer_due(source, command.occurred_at)
        if not owner_ended and isinstance(source, TimerCronSource)
        else None
    )
    registered = _message(
        EVENT_SUBSCRIPTION_REGISTERED,
        command.event_message_id,
        command.occurred_at,
        EventSubscriptionRegistered(
            subscription=subscription,
            code_goal_revision=command.code_goal_revision,
            timer_armed=timer_armed,
            timer_due_at=cron_due,
        ),
        content_authority=MessageAuthority.RUNTIME,
    )
    if owner_ended:
        return (
            registered,
            _message(
                EVENT_SUBSCRIPTION_CANCELLED,
                _derive_owner_ended_cancellation_id(command.event_message_id),
                command.occurred_at,
                EventSubscriptionCancelled(
                    subscription_id=subscription.subscription_id
                ),
                caused_by=command.event_message_id,
                content_authority=MessageAuthority.RUNTIME,
            ),
        )
    if timer_armed != (command.schedule_message_id is not None):
        raise ValueError("event registration schedule reservation must match its timer")
    if timer_armed:
        schedule_id = derive_event_schedule_id(
            subscription.subscription_id, FireOrdinal(1)
        )
        if schedules.get(schedule_id) is not None:
            raise ValueError(
                f"event timer schedule already exists; schedule_id={schedule_id!r}"
            )
    return (registered,)


def decide_update_event_subscription(
    command: UpdateEventSubscription,
    events: EventState,
    schedules: ScheduleState,
) -> tuple[Message, ...]:
    record = events.require(command.subscription.subscription_id)
    if isinstance(record.subscription.source, WorkItemEventSource) or isinstance(
        command.subscription.source, WorkItemEventSource
    ):
        raise ValueError("WorkItem subscriptions use their original registration")
    if isinstance(record.subscription.action, SpawnActionSpec) or isinstance(
        command.subscription.action, SpawnActionSpec
    ):
        raise ValueError("Spawn subscriptions use their original registration")
    if record.cancelled:
        raise ValueError(
            "event_commands.decide_update_event_subscription: subscription "
            "was cancelled; "
            f"subscription_id={command.subscription.subscription_id!r}"
        )
    updated = _message(
        EVENT_SUBSCRIPTION_UPDATED,
        command.event_message_id,
        command.occurred_at,
        EventSubscriptionUpdated(subscription=command.subscription),
        content_authority=MessageAuthority.RUNTIME,
    )
    pending = _pending_timer_schedules(schedules, command.subscription.subscription_id)
    if len(pending) > 1:
        raise ValueError("event subscription has multiple pending timer schedules")
    messages: tuple[Message, ...] = (updated,)
    if pending:
        if command.cancel_schedule_message_id is None:
            raise ValueError("event update requires pending timer cancellation")
        messages = (
            *messages,
            _message(
                SCHEDULE_CANCELLED,
                command.cancel_schedule_message_id,
                command.occurred_at,
                ScheduleCancelled(
                    schedule_id=pending[0].schedule_id,
                    reason=ScheduleCancelReason.REPLACED,
                ),
                caused_by=command.event_message_id,
                content_authority=MessageAuthority.RUNTIME,
            ),
        )
    elif command.cancel_schedule_message_id is not None:
        raise ValueError("event update has no pending timer schedule to cancel")
    source = command.subscription.source
    if not isinstance(source, TimerEventSource):
        if command.register_schedule_message_id is not None:
            raise ValueError("non-timer event update cannot register a schedule")
        return messages
    if command.register_schedule_message_id is None:
        raise ValueError("timer event update requires schedule registration")
    next_ordinal = FireOrdinal(record.fire_count + 1)
    schedule_id = _derive_event_update_schedule_id(
        command.subscription.subscription_id,
        command.event_message_id,
    )
    if schedules.get(schedule_id) is not None:
        raise ValueError(
            f"event update schedule already exists; schedule_id={schedule_id!r}"
        )
    return (
        *messages,
        _message(
            SCHEDULE_REGISTERED,
            command.register_schedule_message_id,
            command.occurred_at,
            ScheduleRegistered(
                schedule_id=schedule_id,
                purpose=SchedulePurpose.EVENT_TIMER,
                due_at=first_event_timer_due(source, command.occurred_at),
                target=EventTimerTarget(
                    subscription_id=command.subscription.subscription_id,
                    fire_ordinal=next_ordinal,
                ),
            ),
            caused_by=command.event_message_id,
            content_authority=MessageAuthority.RUNTIME,
        ),
    )


def decide_cancel_event_subscription(
    command: CancelEventSubscription,
    events: EventState,
    schedules: ScheduleState,
) -> tuple[Message, ...]:
    record = events.require(command.subscription_id)
    if record.cancelled:
        raise ValueError(
            "event_commands.decide_cancel_event_subscription: subscription "
            "was already cancelled; "
            f"subscription_id={command.subscription_id!r}"
        )
    cancelled = _message(
        EVENT_SUBSCRIPTION_CANCELLED,
        command.event_message_id,
        command.occurred_at,
        EventSubscriptionCancelled(subscription_id=command.subscription_id),
        content_authority=MessageAuthority.RUNTIME,
    )
    pending = _pending_timer_schedules(schedules, command.subscription_id)
    if len(pending) > 1:
        raise ValueError("event subscription has multiple pending timer schedules")
    if not pending:
        # The timer's last firing may commit between the caller's read and
        # this decision; the subscription is still cancelled.
        return (cancelled,)
    if command.schedule_message_id is None:
        raise ValueError("timer cancellation requires schedule_message_id")
    schedule_cancelled = _message(
        SCHEDULE_CANCELLED,
        command.schedule_message_id,
        command.occurred_at,
        ScheduleCancelled(
            schedule_id=pending[0].schedule_id,
            reason=ScheduleCancelReason.OWNER_CANCELLED,
        ),
        caused_by=command.event_message_id,
        content_authority=MessageAuthority.RUNTIME,
    )
    return cancelled, schedule_cancelled


def resumed_timer_due(
    source: TimerEventSource,
    fire_count: int,
    schedules: ScheduleState,
    subscription_id: SubscriptionId,
    resumed_at: OccurredAt,
) -> OccurredAt | None:
    """The next regular time a resumed timer fires at, or None if none is left.

    A paused timer keeps its rhythm: an interval counts on from the last time
    it was scheduled for, a cron names its next time after the resume. A timer
    whose firings are used up has nothing to arm.
    """

    if not isinstance(source, RecurringTimerEventSource) or not within_max_fires(
        source, FireOrdinal(fire_count + 1)
    ):
        return None
    if isinstance(source, TimerCronSource):
        return next_recurring_due(source, resumed_at)
    scheduled = [
        float(schedule.due_at)
        for schedule in schedules.schedules
        if isinstance(schedule.target, EventTimerTarget)
        and schedule.target.subscription_id == subscription_id
    ]
    due = max(scheduled, default=float(resumed_at))
    while due <= float(resumed_at):
        due += source.seconds
    return OccurredAt(due)


def decide_resume_event_subscription(
    command: ResumeEventSubscription,
    events: EventState,
    schedules: ScheduleState,
) -> tuple[Message, ...]:
    record = events.require(command.subscription_id)
    if record.status is not EventSubscriptionStatus.PAUSED:
        raise ValueError(
            "event_commands.decide_resume_event_subscription: subscription is "
            f"not paused; subscription_id={command.subscription_id!r} "
            f"status={record.status.value!r}"
        )
    if _pending_timer_schedules(schedules, command.subscription_id):
        raise ValueError("a paused subscription holds no pending timer schedule")
    source = record.subscription.source
    if not isinstance(source, TimerEventSource):
        raise ValueError("only a timer subscription pauses")
    resumed = _message(
        EVENT_SUBSCRIPTION_RESUMED,
        command.event_message_id,
        command.occurred_at,
        EventSubscriptionResumed(subscription_id=command.subscription_id),
        content_authority=MessageAuthority.RUNTIME,
    )
    due = resumed_timer_due(
        source,
        record.fire_count,
        schedules,
        command.subscription_id,
        command.occurred_at,
    )
    if (due is None) != (command.schedule_message_id is None):
        raise ValueError("resume schedule reservation must match its next time")
    if due is None or command.schedule_message_id is None:
        return (resumed,)
    schedule_id = _derive_resume_schedule_id(
        command.subscription_id, command.event_message_id
    )
    if schedules.get(schedule_id) is not None:
        raise ValueError(f"resume schedule already exists; schedule_id={schedule_id!r}")
    return (
        resumed,
        _message(
            SCHEDULE_REGISTERED,
            command.schedule_message_id,
            command.occurred_at,
            ScheduleRegistered(
                schedule_id=schedule_id,
                purpose=SchedulePurpose.EVENT_TIMER,
                due_at=due,
                target=EventTimerTarget(
                    subscription_id=command.subscription_id,
                    fire_ordinal=FireOrdinal(record.fire_count + 1),
                ),
            ),
            caused_by=command.event_message_id,
            content_authority=MessageAuthority.RUNTIME,
        ),
    )


def _derive_resume_schedule_id(
    subscription_id: SubscriptionId, event_message_id: MessageId
) -> ScheduleId:
    digest = sha256(
        f"event-resume-schedule\x00{subscription_id}\x00{event_message_id}".encode()
    ).hexdigest()
    return ScheduleId(digest[:32])


def decide_fire_event_timer(
    command: FireEventTimer,
    events: EventState,
    schedules: ScheduleState,
) -> tuple[Message, ...]:
    schedule = schedules.require(command.schedule_id)
    if schedule.phase is not SchedulePhase.PENDING:
        raise ValueError("event timer fire requires a pending schedule")
    if not isinstance(schedule.target, EventTimerTarget):
        raise ValueError("event timer fire requires an event timer target")
    if command.fired_at < schedule.due_at:
        raise ValueError("event timer schedule is not due")
    record = events.require(schedule.target.subscription_id)
    if record.status is not EventSubscriptionStatus.ACTIVE:
        raise ValueError(
            "event_commands.decide_fire_event_timer: subscription was "
            "cancelled; "
            f"subscription_id={schedule.target.subscription_id!r} "
            f"schedule_id={command.schedule_id!r}"
        )
    source = record.subscription.source
    if not isinstance(source, TimerEventSource):
        raise ValueError("event timer target points to a non-timer subscription")
    if schedule.target.fire_ordinal != record.fire_count + 1:
        raise ValueError("event timer fire must use the next occurrence ordinal")
    next_ordinal = FireOrdinal(record.fire_count + 2)
    should_rearm = isinstance(source, RecurringTimerEventSource) and within_max_fires(
        source, next_ordinal
    )
    if should_rearm != (command.next_schedule_message_id is not None):
        raise ValueError("event fire schedule reservation must match its renewal")
    cron_due = (
        next_recurring_due(source, schedule.due_at)
        if should_rearm and isinstance(source, TimerCronSource)
        else None
    )
    action = record.subscription.action
    return (
        _message(
            EVENT_FIRED,
            command.event_message_id,
            command.fired_at,
            EventFired(
                subscription_id=record.subscription.subscription_id,
                source=TimerEventValue(
                    schedule_id=schedule.schedule_id,
                    fired_at=command.fired_at,
                    fire_ordinal=schedule.target.fire_ordinal,
                ),
                action=(
                    SpawnFireReference(
                        registration_id=record.registered_message_id,
                        selected=record.pending_spawn_fire_id is None,
                    )
                    if isinstance(action, SpawnActionSpec)
                    else action
                ),
                timer_due_at=cron_due,
                last_firing=not should_rearm,
            ),
            content_authority=MessageAuthority.RUNTIME,
        ),
    )


RECORD_MISSED_EVENT_TIMER = CommandName("event.record_missed_timer")


class RecordMissedEventTimer(BaseModel):
    """Command: a due timer occurrence came due while the Host was stopped or
    the machine slept; record the missed occurrences instead of firing them.

    ``observed_at`` is when the schedule executor found it. Every occurrence
    due by then is missed, and a subscription with a next regular time is
    re-armed for it with the occurrence ordinal it had.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    schedule_id: ScheduleId
    observed_at: OccurredAt
    missed_message_id: MessageId
    schedule_message_id: MessageId
    next_schedule_message_id: MessageId | None


def missed_timer_resumes(source: TimerEventSource) -> bool:
    """Whether a timer whose time passed unfired has a next regular time."""

    return not timer_fires_once(source)


def decide_record_missed_event_timer(
    command: RecordMissedEventTimer,
    events: EventState,
    schedules: ScheduleState,
) -> tuple[Message, ...]:
    schedule = schedules.require(command.schedule_id)
    if schedule.phase is not SchedulePhase.PENDING:
        raise ValueError("missed timer firings require a pending schedule")
    target = schedule.target
    if not isinstance(target, EventTimerTarget):
        raise ValueError("missed timer firings require an event timer target")
    if command.observed_at < schedule.due_at:
        raise ValueError("event timer schedule is not due")
    record = events.require(target.subscription_id)
    if record.status is not EventSubscriptionStatus.ACTIVE:
        raise ValueError(
            "event_commands.decide_record_missed_event_timer: subscription is "
            f"not active; subscription_id={target.subscription_id!r}"
        )
    source = record.subscription.source
    if not isinstance(source, TimerEventSource):
        raise ValueError("event timer target points to a non-timer subscription")
    if target.fire_ordinal != record.fire_count + 1:
        raise ValueError("missed timer firings must hold the next ordinal")
    if missed_timer_resumes(source) != (command.next_schedule_message_id is not None):
        raise ValueError("missed timer reservation must match its next regular time")
    count, last, next_due = _missed_occurrences(
        source, schedule.due_at, command.observed_at, record.fire_count
    )
    missed = _message(
        EVENT_TIMER_MISSED,
        command.missed_message_id,
        command.observed_at,
        EventTimerMissed(
            subscription_id=target.subscription_id,
            owner_context_id=record.subscription.owner_context_id,
            schedule_id=schedule.schedule_id,
            missed_count=count,
            first_missed_at=schedule.due_at,
            last_missed_at=last,
            next_due_at=next_due,
        ),
        content_authority=MessageAuthority.RUNTIME,
    )
    cancelled = _message(
        SCHEDULE_CANCELLED,
        command.schedule_message_id,
        command.observed_at,
        ScheduleCancelled(
            schedule_id=schedule.schedule_id, reason=ScheduleCancelReason.MISSED
        ),
        caused_by=command.missed_message_id,
        content_authority=MessageAuthority.RUNTIME,
    )
    if next_due is None or command.next_schedule_message_id is None:
        return missed, cancelled
    next_schedule_id = _derive_missed_resume_schedule_id(
        target.subscription_id, command.missed_message_id
    )
    if schedules.get(next_schedule_id) is not None:
        raise ValueError(
            f"missed timer schedule already exists; schedule_id={next_schedule_id!r}"
        )
    return (
        missed,
        cancelled,
        _message(
            SCHEDULE_REGISTERED,
            command.next_schedule_message_id,
            command.observed_at,
            ScheduleRegistered(
                schedule_id=next_schedule_id,
                purpose=SchedulePurpose.EVENT_TIMER,
                due_at=next_due,
                target=target,
            ),
            caused_by=command.missed_message_id,
            content_authority=MessageAuthority.RUNTIME,
        ),
    )


def _missed_occurrences(
    source: TimerEventSource,
    first_due: OccurredAt,
    observed_at: OccurredAt,
    fire_count: int,
) -> tuple[int, OccurredAt, OccurredAt | None]:
    """The missed count, the last missed instant and the next regular time.

    Only occurrences the subscription would still have fired count: a counted
    subscription misses at most its remaining firings. The next regular time
    is the first one after ``observed_at``.
    """

    if not isinstance(source, RecurringTimerEventSource) or timer_fires_once(source):
        return 1, first_due, None
    remaining = source.max_fires - fire_count
    if isinstance(source, TimerEverySource):
        passed = int((float(observed_at) - float(first_due)) // source.seconds) + 1
        next_due = float(first_due) + passed * source.seconds
        while next_due <= float(observed_at):
            passed += 1
            next_due = float(first_due) + passed * source.seconds
        count = min(passed, remaining)
        last = float(first_due) + (count - 1) * source.seconds
        return count, OccurredAt(last), OccurredAt(next_due)
    count = 1
    last = first_due
    upcoming = next_recurring_due(source, first_due)
    while upcoming <= observed_at and count < remaining:
        count += 1
        last = upcoming
        upcoming = next_recurring_due(source, upcoming)
    if upcoming <= observed_at:
        upcoming = next_recurring_due(source, observed_at)
    return count, last, upcoming


def _derive_missed_resume_schedule_id(
    subscription_id: SubscriptionId, missed_message_id: MessageId
) -> ScheduleId:
    digest = sha256(
        f"event-missed-schedule\x00{subscription_id}\x00{missed_message_id}".encode()
    ).hexdigest()
    return ScheduleId(digest[:32])


def decide_record_external_event_fire(
    command: RecordExternalEventFire,
    events: EventState,
) -> tuple[Message, ...]:
    record = events.require(command.subscription_id)
    action = record.subscription.action
    if isinstance(action, SpawnActionSpec):
        raise ValueError("Spawn actions require a timer occurrence")
    if record.cancelled:
        raise ValueError(
            "event_commands.decide_record_external_event_fire: subscription "
            "was cancelled; "
            f"subscription_id={command.subscription_id!r}"
        )
    if record.subscription.source.kind is not command.source.kind:
        raise ValueError("external fire source kind does not match subscription")
    configured_source = record.subscription.source
    if isinstance(command.source, WorkItemEventValue):
        raise ValueError("WorkItem events require a committed local transition")
    if isinstance(command.source, FileEventValue):
        if not isinstance(configured_source, FileEventSource):
            raise ValueError("file ingress requires a file subscription")
        if command.source.change not in configured_source.changes or not any(
            fnmatch(command.source.path, pattern) for pattern in configured_source.paths
        ):
            raise ValueError("file ingress does not match the subscription")
    if isinstance(command.source, WebhookEventValue):
        if not isinstance(configured_source, WebhookEventSource):
            raise ValueError("webhook ingress requires a webhook subscription")
        if command.source.endpoint_id != configured_source.endpoint_id:
            raise ValueError("webhook ingress endpoint does not match subscription")
        condition = configured_source.condition
        if condition is not None:
            evaluated = evaluate_condition(
                condition,
                {
                    "webhook": {
                        "event_name": command.source.event_name,
                        "allowed_headers": {
                            header.name: header.value
                            for header in command.source.headers
                        },
                        "payload": command.source.payload,
                    }
                },
            )
            if isinstance(evaluated, Failure):
                failure = evaluated.failure()
                return (
                    _message(
                        EVENT_SOURCE_CONDITION_FAILED,
                        command.event_message_id,
                        command.occurred_at,
                        EventSourceConditionFailed(
                            subscription_id=command.subscription_id,
                            source=command.source,
                            reason=failure.reason,
                            detail=clip_cell(failure.detail, MESSAGE_PREVIEW_CHARS),
                        ),
                        caused_by=_job_log_caused_by(command),
                        content_authority=MessageAuthority.RUNTIME,
                    ),
                )
            if evaluated.unwrap() is False:
                return ()
    webhook_fire = isinstance(command.source, WebhookEventValue)
    return (
        _message(
            EVENT_FIRED,
            command.event_message_id,
            command.occurred_at,
            EventFired(
                subscription_id=command.subscription_id,
                source=command.source,
                action=action,
            ),
            caused_by=_job_log_caused_by(command),
            content_authority=(
                MessageAuthority.EXTERNAL if webhook_fire else MessageAuthority.RUNTIME
            ),
        ),
    )


def work_item_event_fires(
    events: EventState, source: WorkItemEventValue, *, goal_revision: int
) -> tuple[Message, ...]:
    """Bind a just-decided terminal fact to matching one-shot registrations."""
    return tuple(
        _message(
            EVENT_FIRED,
            MessageId(
                derive_intent_digest(
                    "event.work-item-terminal",
                    str(source.terminal_message_id),
                    str(record.subscription.subscription_id),
                )
            ),
            source.occurred_at,
            EventFired(
                subscription_id=record.subscription.subscription_id,
                source=source,
                action=record.subscription.action,
            ),
            caused_by=source.terminal_message_id,
            content_authority=MessageAuthority.RUNTIME,
        )
        for record in events.subscriptions
        if isinstance(record.subscription.source, WorkItemEventSource)
        and isinstance(record.subscription.action, CodeActionSpec)
        and record.subscription.source.work_item_id == source.work_item_id
        and record.code_goal_revision == goal_revision
        and not record.cancelled
        and record.fire_count == 0
    )


def derive_event_schedule_id(
    subscription_id: SubscriptionId, fire_ordinal: FireOrdinal
) -> ScheduleId:
    digest = sha256(
        f"event-schedule\x00{subscription_id}\x00{fire_ordinal}".encode()
    ).hexdigest()
    return ScheduleId(digest[:32])


def _derive_event_update_schedule_id(
    subscription_id: SubscriptionId,
    event_message_id: MessageId,
) -> ScheduleId:
    digest = sha256(
        f"event-update-schedule\x00{subscription_id}\x00{event_message_id}".encode()
    ).hexdigest()
    return ScheduleId(digest[:32])


def _derive_owner_ended_cancellation_id(event_message_id: MessageId) -> MessageId:
    """The cancellation a registration for an ended owner commits with.

    Derived from the registration it closes, which is already unique and
    stable across a retried Command, so the pair is replayed as one.
    """

    digest = sha256(
        f"event-owner-ended-cancellation\x00{event_message_id}".encode()
    ).hexdigest()
    return MessageId(digest[:32])


def _pending_timer_schedules(
    schedules: ScheduleState,
    subscription_id: SubscriptionId,
) -> tuple[ScheduleRecord, ...]:
    return tuple(
        schedule
        for schedule in schedules.schedules
        if schedule.phase is SchedulePhase.PENDING
        and isinstance(schedule.target, EventTimerTarget)
        and schedule.target.subscription_id == subscription_id
    )


def first_event_timer_due(
    source: TimerEventSource, registered_at: OccurredAt
) -> OccurredAt:
    """Return the canonical initial due time for an Event timer source.

    Registration operations call this before submitting a Command so an
    impossible cron expression is refused at the operation boundary instead
    of failing the Context Actor while it decides the Command.
    """

    if isinstance(source, TimerAtSource):
        return OccurredAt(source.fire_at)
    if isinstance(source, TimerEverySource):
        # Covers both the bounded one-shot case (`max_fires=1`, formerly
        # `TimerAfterSource`) and the recurring case with the one formula.
        return OccurredAt(float(registered_at) + source.seconds)
    return _next_cron_due(source, registered_at, first=True)


def next_recurring_due(
    source: RecurringTimerEventSource, prior_due: OccurredAt
) -> OccurredAt:
    if isinstance(source, TimerCronSource):
        return _next_cron_due(source, prior_due, first=False)
    return OccurredAt(float(prior_due) + source.seconds)


def _next_cron_due(
    source: TimerCronSource, prior_due: OccurredAt, *, first: bool
) -> OccurredAt:
    timezone = (
        ZoneInfo(source.timezone_name) if source.timezone_name else ZoneInfo("UTC")
    )
    trigger = CronTrigger.from_crontab(source.cron_expr, timezone=timezone)
    anchor = datetime.fromtimestamp(float(prior_due), tz=timezone)
    next_fire = trigger.get_next_fire_time(None if first else anchor, anchor)
    if next_fire is None:
        raise ValueError(
            "event_commands._next_cron_due: cron expression names no next fire "
            f"time; cron_expr={source.cron_expr!r} "
            f"timezone_name={source.timezone_name!r} anchor={anchor.isoformat()}"
        )
    return OccurredAt(next_fire.timestamp())


def within_max_fires(
    source: RecurringTimerEventSource, next_ordinal: FireOrdinal
) -> bool:
    return int(next_ordinal) <= source.max_fires


def _job_log_caused_by(command: RecordExternalEventFire) -> MessageId | None:
    # A webhook's instance_delivery_message_id names an Instance log row.
    # Job caused_by must name a prior Job message.
    if isinstance(command.source, WebhookEventValue):
        return None
    return command.instance_delivery_message_id


def _message(
    name: MessageName,
    message_id: MessageId,
    occurred_at: OccurredAt,
    data: BaseModel,
    *,
    caused_by: MessageId | None = None,
    content_authority: MessageAuthority,
) -> Message:
    return Message(
        meta=MessageMeta(
            id=message_id,
            name=name,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                component_id=RuntimeComponentId("actor:job:event"),
                content_authority=content_authority,
            ),
            at=occurred_at,
            caused_by=caused_by,
        ),
        data=data,
    )


__all__ = [
    "RECORD_MISSED_EVENT_TIMER",
    "CancelEventSubscription",
    "FireEventTimer",
    "RecordExternalEventFire",
    "RecordMissedEventTimer",
    "RegisterEventSubscription",
    "UpdateEventSubscription",
    "decide_cancel_event_subscription",
    "decide_fire_event_timer",
    "decide_record_external_event_fire",
    "decide_record_missed_event_timer",
    "decide_register_event_subscription",
    "decide_resume_event_subscription",
    "decide_update_event_subscription",
    "derive_event_schedule_id",
    "first_event_timer_due",
    "missed_timer_resumes",
    "next_recurring_due",
    "within_max_fires",
]
