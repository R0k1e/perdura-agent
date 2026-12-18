"""Message-native application owner for the retained public Events surface."""

from __future__ import annotations

from contextlib import AbstractAsyncContextManager
from typing import Protocol

from perdura.abi.notice.message_name import MessageName
from perdura.abi.plugin.events import (
    CANCEL_EVENT_SUBSCRIPTION,
    RESUME_EVENT_SUBSCRIPTION,
    CancelEventSubscription,
    EventSubscriptionStatus,
    ResumeEventSubscription,
    RuntimeEventSourceSpec,
    SpawnActionSpec,
    TimerAtSource,
    TimerCronSource,
    TimerEverySource,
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
    EventLastRunView,
    EventMsgExecutionView,
    EventScheduleOccurrenceView,
    EventSourceRejectedView,
    EventSourceSpecView,
    EventSpawnExecutionView,
    SpawnActionView,
    WebhookEventSourceView,
)
from perdura.kernel.context.events.commands import resumed_timer_due
from perdura.kernel.context.events.models import EventSubscriptionResumed
from perdura.kernel.context.events.projections import (
    AgentEventRecord,
    EventActivityRecord,
    EventExecutionRecord,
    EventMsgExecutionRecord,
    EventSpawnExecutionRecord,
    build_context_event_activity,
    build_context_events,
)
from perdura.kernel.context.events.schedule_projections import (
    EventScheduleOccurrenceRecord,
    build_context_event_schedule,
)
from perdura.kernel.context.scheduling.models import SubscriptionId
from perdura.kernel.context.state import ContextState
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


class ContextEventRuntime(Protocol):
    def hold(self) -> AbstractAsyncContextManager[None]: ...

    def command_time(self) -> OccurredAt: ...

    async def snapshot(
        self, call_context: BoundaryCallContext, context_id: ContextId
    ) -> ContextState: ...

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

    async def context_snapshot(self, context_id: ContextId) -> ContextState:
        return await self._runtime.snapshot(self._call, context_id)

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


def _context_event(record: AgentEventRecord, public_base_url: str) -> ContextEvent:
    return ContextEvent(
        event_id=record.event_id,
        owner_context_id=ContextId(record.owner_context_id),
        origin=record.origin,
        source=source_view(record.source, public_base_url),
        action=SpawnActionView()
        if isinstance(record.action, SpawnActionSpec)
        else record.action,
        status=record.status,
        source_runtime=record.source_runtime,
        fire_count=record.fire_count,
        registered_at=record.registered_at,
        next_fire_at=record.next_fire_at,
        last_fired_at=record.last_fired_at,
        name=record.name,
        last_run=None
        if record.last_run is None
        else EventLastRunView.model_validate(record.last_run.model_dump()),
        pause_reason=record.pause_reason,
    )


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
    if isinstance(record, EventMsgExecutionRecord):
        return EventMsgExecutionView(
            owner_context_id=ContextId(record.owner_context_id)
        )
    if isinstance(record, EventSpawnExecutionRecord):
        return EventSpawnExecutionView(
            selected=record.selected,
            operation_id=record.operation_id,
            phase=record.phase,
            error=record.error,
            exit_code=record.exit_code,
            stderr_line=record.stderr_line,
        )
    return EventCodeExecutionView(
        operation_id=record.operation_id,
        phase=record.phase,
        error=record.error,
    )


class EventApplicationService(Protocol):
    async def list_events(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> Result[list[ContextEvent], BoundaryError]: ...
    async def list_event_activity(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        *,
        event_id: str | None = None,
        since: float | None = None,
        until: float | None = None,
    ) -> Result[list[EventActivityView], BoundaryError]: ...
    async def list_event_schedule(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        *,
        since: float,
        until: float,
    ) -> Result[list[EventScheduleOccurrenceView], BoundaryError]: ...
    async def cancel_event(
        self, call: MutationCallContext, context_id: ContextId, event_id: SubscriptionId
    ) -> Result[EventCancellation, BoundaryError]: ...
    async def resume_event(
        self, call: MutationCallContext, context_id: ContextId, event_id: SubscriptionId
    ) -> Result[EventResumption, BoundaryError]: ...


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
            records = await build_context_events(
                _AuthorizedEventRead(self._runtime, call), context_id
            )
            return [_context_event(record, self._public_base_url) for record in records]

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

    async def cancel_event(
        self,
        call: MutationCallContext,
        context_id: ContextId,
        event_id: SubscriptionId,
    ) -> Result[EventCancellation, BoundaryError]:
        async def commit() -> EventCancellation:
            async with self._runtime.hold():
                state = await self._runtime.snapshot(call.call, context_id)
                record = state.events.get(event_id)
                if record is None:
                    raise KeyError(
                        f"Event {event_id!r} is not in Context {context_id!r}"
                    )
                if record.subscription.owner_context_id != context_id:
                    raise ValueError("Event subscription belongs to another Context")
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
                state = await self._runtime.snapshot(call.call, context_id)
                record = state.events.get(event_id)
                if record is None:
                    raise KeyError(
                        f"Event {event_id!r} is not in Context {context_id!r}"
                    )
                if record.subscription.owner_context_id != context_id:
                    raise ValueError("Event subscription belongs to another Context")
                command_id = derive_ingress_command_id(
                    call.idempotency_key, RESUME_EVENT_SUBSCRIPTION
                )
                prior = await self._runtime.read_command_receipt(
                    call.call, context_id, command_id
                )
                if prior is not None:
                    return await self._replayed_resumption(
                        context_id, event_id, command_id, prior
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
                source = record.subscription.source
                has_next = isinstance(
                    source, (TimerAtSource, TimerEverySource, TimerCronSource)
                ) and (
                    resumed_timer_due(
                        source,
                        record.fire_count,
                        state.schedules,
                        event_id,
                        occurred_at,
                    )
                    is not None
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
                resumed = await self._runtime.snapshot(call.call, context_id)
                return Success(
                    EventResumption(
                        status=resumed.events.require(event_id).status,
                        context_id=context_id,
                        event_id=event_id,
                    )
                )

        return await boundary_result_passthrough(commit)

    async def _replayed_resumption(
        self,
        context_id: ContextId,
        event_id: SubscriptionId,
        command_id: CommandId,
        prior: CommandCommitReceipt,
    ) -> Result[EventResumption, BoundaryError]:
        """The answer a committed resume gave, read from what it committed.

        A resume that armed a next time left its subscription active; one with
        no firing left to arm left it exhausted.
        """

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
        armed = len(prior.receipt.message_ids) > 1
        return Success(
            EventResumption(
                status=EventSubscriptionStatus.ACTIVE
                if armed
                else EventSubscriptionStatus.EXHAUSTED,
                context_id=context_id,
                event_id=event_id,
            )
        )


__all__ = ["ContextEventRuntime", "EventUseCases", "event_source_view", "source_view"]
