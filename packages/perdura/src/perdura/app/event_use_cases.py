"""Message-native application owner for the retained public Events surface."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from typing import Protocol

from perdura.abi.notice.message_name import MessageName
from perdura.abi.plugin.events import (
    CANCEL_EVENT_SUBSCRIPTION,
    RESUME_EVENT_SUBSCRIPTION,
    CancelEventSubscription,
    EventSourceKind,
    EventSourceRuntimeStatus,
    EventSubscriptionStatus,
    ResumeEventSubscription,
    RuntimeEventSourceSpec,
    WebhookEventSource,
)
from perdura.abi.plugin.webhook import WebhookEndpointId, build_webhook_ingress_url
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundaryError,
    BoundaryProblem,
    ConflictBoundaryError,
    IdempotencyConflictBoundaryError,
    MutationCallContext,
    boundary_result,
    boundary_result_passthrough,
)
from perdura.app.context_row_reads import OperatorRowReads
from perdura.contracts.public.events.commands import (
    EventCancellation,
    EventResumption,
)
from perdura.contracts.public.events.views import (
    ContextEvent,
    EventActionExecutionView,
    EventActivityView,
    EventCodeExecutionView,
    EventFiredView,
    EventScheduleOccurrenceView,
    EventSourceRejectedView,
    EventSourceSpecView,
    EventWakeExecutionView,
    WebhookEventSourceView,
)
from perdura.kernel.context.events.models import (
    EventSubscriptionRecord,
    EventSubscriptionResumed,
)
from perdura.kernel.context.events.projections import (
    EventActivityRecord,
    EventExecutionRecord,
    EventWakeExecutionRecord,
    build_context_event_activity,
    next_fire_at_for_subscription,
    pause_error,
)
from perdura.kernel.context.events.schedule_projections import (
    EventScheduleOccurrenceRecord,
    build_context_event_schedule,
)
from perdura.kernel.context.events.source_failure import SourceKind
from perdura.kernel.context.events.subscription_rows import resumed_timer_due
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.rows import SUBSCRIPTION, UNAVAILABLE_SOURCE
from perdura.kernel.context.scheduling.models import SubscriptionId
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import (
    derive_ingress_command_id,
    derive_message_id,
    stored_message_id,
)
from perdura.kernel.messaging.message_log import (
    AppendReceipt,
    CommandCommitReceipt,
    MessageLogPage,
    PositionedMessage,
)
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
)
from pydantic import TypeAdapter
from returns.result import Failure, Result, Success


class ContextEventRuntime(OperatorRowReads, Protocol):
    def hold(self) -> AbstractAsyncContextManager[None]: ...

    def command_time(self) -> OccurredAt: ...

    async def read_by_name(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        name: MessageName,
        *,
        after: LogPosition,
        limit: int,
    ) -> MessageLogPage: ...

    async def submit(
        self,
        call_context: MutationCallContext,
        context_id: ContextId,
        command: Command,
    ) -> AppendReceipt: ...

    async def read_command_receipt(
        self,
        call_context: BoundaryCallContext,
        context_id: ContextId,
        command_id: CommandId,
    ) -> CommandCommitReceipt | None: ...

    async def get_message(
        self, context_id: ContextId, message_id: MessageId
    ) -> PositionedMessage | None: ...


class _AuthorizedEventRead:
    def __init__(self, runtime: ContextEventRuntime, call: BoundaryCallContext) -> None:
        self._runtime = runtime
        self._call = call

    async def read[AnswerT](
        self, context_id: ContextId, question: Callable[[ContextRows], AnswerT]
    ) -> AnswerT:
        return await self._runtime.read(self._call, context_id, question)

    async def context_read_by_name(
        self,
        context_id: ContextId,
        name: MessageName,
        *,
        after: LogPosition,
        limit: int,
    ) -> MessageLogPage:
        return await self._runtime.read_by_name(
            self._call, context_id, name, after=after, limit=limit
        )


_SOURCE_SPEC_VIEW = TypeAdapter(EventSourceSpecView)


def event_source_view(source: RuntimeEventSourceSpec) -> EventSourceSpecView:
    """Project a durable source without transport-specific webhook discovery."""
    return _SOURCE_SPEC_VIEW.validate_python(source.model_dump(mode="json"))


def source_view(
    source: RuntimeEventSourceSpec, public_base_url: str
) -> EventSourceSpecView:
    """Add the live ingress URL to a webhook source read."""
    if isinstance(source, WebhookEventSource):
        return WebhookEventSourceView(
            endpoint_id=source.endpoint_id,
            condition=source.condition,
            ingress_url=build_webhook_ingress_url(
                public_base_url, WebhookEndpointId(source.endpoint_id)
            ),
        )
    return event_source_view(source)


def _context_events(rows: ContextRows, public_base_url: str) -> list[ContextEvent]:
    """Every subscription of the Context with its times, last fired first."""

    file_events_missing = (
        rows.get(UNAVAILABLE_SOURCE, SourceKind.FILE_EVENTS.value) is not None
    )
    events: list[ContextEvent] = []
    for record in rows.all(SUBSCRIPTION):
        subscription, status = record.subscription, record.status
        identity, source = subscription.subscription_id, subscription.source
        active = status is EventSubscriptionStatus.ACTIVE
        unheard = file_events_missing and source.kind is EventSourceKind.FILE
        events.append(
            ContextEvent(
                event_id=identity,
                owner_context_id=subscription.owner_context_id,
                origin=subscription.origin,
                source=source_view(source, public_base_url),
                action=subscription.action,
                notify=subscription.notify,
                status=status,
                source_runtime=EventSourceRuntimeStatus.READY
                if active and not unheard
                else EventSourceRuntimeStatus.UNAVAILABLE,
                fire_count=record.fire_count,
                registered_at=record.registered_at,
                next_fire_at=next_fire_at_for_subscription(rows, identity)
                if active
                else None,
                last_fired_at=record.last_fired_at,
                name=subscription.name,
                pause_reason=record.hold,
                pause_error=None
                if record.hold is None
                else pause_error(rows, identity),
            )
        )
    events.sort(key=lambda item: item.last_fired_at or item.registered_at, reverse=True)
    return events


# The projection already decided what executed and how it ended; this restates
# those values in the public shape and decides nothing of its own.
def _event_activity(record: EventActivityRecord) -> EventActivityView:
    if record.rejection is not None:
        return EventSourceRejectedView(
            activity_id=record.activity_id,
            event_id=record.event_id,
            occurred_at=record.occurred_at,
            occurrence=record.occurrence,
            rejection=record.rejection,
        )
    if record.execution is None:
        raise ValueError(
            "event_use_cases._event_activity: fired activity has no execution; "
            f"activity_id={record.activity_id!r} event_id={record.event_id!r}"
        )
    return EventFiredView(
        activity_id=record.activity_id,
        event_id=record.event_id,
        occurred_at=record.occurred_at,
        occurrence=record.occurrence,
        execution=_execution_view(record.execution),
        outcome=record.outcome,
    )


def _event_schedule_occurrence(
    record: EventScheduleOccurrenceRecord,
) -> EventScheduleOccurrenceView:
    return EventScheduleOccurrenceView(
        event_id=SubscriptionId(record.event_id),
        owner_context_id=ContextId(record.owner_context_id),
        scheduled_at=record.scheduled_at,
    )


def _execution_view(record: EventExecutionRecord) -> EventActionExecutionView:
    if isinstance(record, EventWakeExecutionRecord):
        return EventWakeExecutionView(
            owner_context_id=ContextId(record.owner_context_id)
        )
    return EventCodeExecutionView(phase=record.phase, error=record.error)


class EventUseCases:
    def __init__(self, runtime: ContextEventRuntime, *, public_base_url: str) -> None:
        self._runtime = runtime
        self._public_base_url = public_base_url

    async def list_events(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
    ) -> Result[list[ContextEvent], BoundaryError]:
        async def read() -> list[ContextEvent]:
            return await self._runtime.read(
                call,
                context_id,
                lambda rows: _context_events(rows, self._public_base_url),
            )

        return await boundary_result(read)

    async def list_event_activity(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        *,
        event_id: str | None = None,
        since: float | None = None,
        until: float | None = None,
    ) -> Result[list[EventActivityView], BoundaryError]:
        async def read() -> list[EventActivityView]:
            records = await build_context_event_activity(
                _AuthorizedEventRead(self._runtime, call),
                context_id,
                event_id=event_id,
                since=since,
                until=until,
            )
            return [_event_activity(record) for record in records]

        return await boundary_result(read)

    async def list_event_schedule(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        *,
        since: float,
        until: float,
    ) -> Result[list[EventScheduleOccurrenceView], BoundaryError]:
        async def read() -> list[EventScheduleOccurrenceView]:
            records = await build_context_event_schedule(
                _AuthorizedEventRead(self._runtime, call),
                context_id,
                since=since,
                until=until,
            )
            return [_event_schedule_occurrence(record) for record in records]

        return await boundary_result(read)

    async def _owned(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        event_id: SubscriptionId,
    ) -> EventSubscriptionRecord:
        record = await self._runtime.read(
            call, context_id, lambda rows: rows.get(SUBSCRIPTION, str(event_id))
        )
        if record is None:
            raise KeyError(f"Event {event_id!r} is not in Context {context_id!r}")
        if record.subscription.owner_context_id != context_id:
            raise ValueError("Event subscription belongs to another Context")
        return record

    async def cancel_event(
        self,
        call: MutationCallContext,
        context_id: ContextId,
        event_id: SubscriptionId,
    ) -> Result[EventCancellation, BoundaryError]:
        async def commit() -> EventCancellation:
            async with self._runtime.hold():
                record = await self._owned(call.call, context_id, event_id)
                if not record.cancelled:
                    command_id = derive_ingress_command_id(
                        call.idempotency_key, CANCEL_EVENT_SUBSCRIPTION
                    )
                    await self._runtime.submit(
                        call,
                        context_id,
                        Command(
                            command_id=command_id,
                            name=CANCEL_EVENT_SUBSCRIPTION,
                            data=CancelEventSubscription(
                                subscription_id=event_id,
                                event_message_id=derive_message_id(command_id, 0),
                                schedule_message_id=derive_message_id(command_id, 1),
                                occurred_at=self._runtime.command_time(),
                            ),
                        ),
                    )
                return EventCancellation(
                    status=EventSubscriptionStatus.CANCELLED,
                    context_id=context_id,
                    event_id=event_id,
                )

        return await boundary_result(commit)

    async def resume_event(
        self,
        call: MutationCallContext,
        context_id: ContextId,
        event_id: SubscriptionId,
    ) -> Result[EventResumption, BoundaryError]:
        """Resume a paused subscription with the command its Agent's resume uses.

        It fires again from its next regular time, its failure count reset.
        A subscription that is not paused is refused and nothing changes. A
        replay of a request that resumed it answers what that request answered.
        """

        async def commit() -> Result[EventResumption, BoundaryError]:
            async with self._runtime.hold():
                record = await self._owned(call.call, context_id, event_id)
                command_id = derive_ingress_command_id(
                    call.idempotency_key, RESUME_EVENT_SUBSCRIPTION
                )
                prior = await self._runtime.read_command_receipt(
                    call.call, context_id, command_id
                )
                if prior is not None:
                    return await self._replayed_resumption(
                        context_id, record, command_id, prior
                    )
                status = record.status
                if status is not EventSubscriptionStatus.PAUSED:
                    return Failure(
                        ConflictBoundaryError(
                            problem=BoundaryProblem(
                                message=(
                                    "Only a paused subscription resumes, and "
                                    "this one is not paused, so nothing changed."
                                ),
                                detail={
                                    "event_id": str(event_id),
                                    "status": status.value,
                                },
                            )
                        )
                    )
                occurred_at = self._runtime.command_time()
                has_next = await self._runtime.read(
                    call.call,
                    context_id,
                    lambda rows: (
                        resumed_timer_due(rows, record, occurred_at) is not None
                    ),
                )
                await self._runtime.submit(
                    call,
                    context_id,
                    Command(
                        command_id=command_id,
                        name=RESUME_EVENT_SUBSCRIPTION,
                        data=ResumeEventSubscription(
                            subscription_id=event_id,
                            event_message_id=derive_message_id(command_id, 0),
                            schedule_message_id=(
                                derive_message_id(command_id, 1) if has_next else None
                            ),
                            occurred_at=occurred_at,
                        ),
                    ),
                )
                resumed = await self._owned(call.call, context_id, event_id)
                return Success(
                    EventResumption(
                        status=resumed.status,
                        context_id=context_id,
                        event_id=event_id,
                    )
                )

        return await boundary_result_passthrough(commit)

    async def _replayed_resumption(
        self,
        context_id: ContextId,
        record: EventSubscriptionRecord,
        command_id: CommandId,
        prior: CommandCommitReceipt,
    ) -> Result[EventResumption, BoundaryError]:
        """The answer a committed resume gave, read from what it committed.

        A resumed timer was active if the resume armed a next time. Another
        source waits for no time: it was active unless it fires only once.
        """

        event_id = record.subscription.subscription_id

        message_id = stored_message_id(command_id, prior.receipt.message_ids)
        if message_id is None:
            raise RuntimeError("Resume receipt does not identify its resumed fact")
        positioned = await self._runtime.get_message(context_id, message_id)
        if positioned is None or not isinstance(
            positioned[2].data, EventSubscriptionResumed
        ):
            raise RuntimeError("Resume receipt does not identify its resumed fact")
        if positioned[2].data.subscription_id != event_id:
            return Failure(
                IdempotencyConflictBoundaryError(
                    problem=BoundaryProblem(
                        message="Idempotency-Key was reused with different input.",
                        detail={"command_id": str(command_id)},
                    )
                )
            )
        if record.subscription.source.kind is EventSourceKind.TIMER:
            active = len(prior.receipt.message_ids) > 1
        else:
            running = record.model_copy(update={"cancelled": False, "hold": None})
            active = running.status is EventSubscriptionStatus.ACTIVE
        return Success(
            EventResumption(
                status=EventSubscriptionStatus.ACTIVE
                if active
                else EventSubscriptionStatus.EXHAUSTED,
                context_id=context_id,
                event_id=event_id,
            )
        )


__all__ = ["ContextEventRuntime", "EventUseCases", "event_source_view", "source_view"]
