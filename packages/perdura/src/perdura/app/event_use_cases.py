"""Message-native application owner for the retained public Events surface."""

from __future__ import annotations

import math
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from typing import Protocol

from perdura.abi.execution.syscall import OperationOutcome, OperationPhase
from perdura.abi.plugin.events import (
    CANCEL_EVENT_SUBSCRIPTION,
    RESUME_EVENT_SUBSCRIPTION,
    EventSourceKind,
    EventSourceRuntimeStatus,
    EventSubscriptionStatus,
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
from perdura.contracts.messaging.channels import UnreadableRecord
from perdura.contracts.public.events.commands import (
    EventCancellation,
    EventResumption,
)
from perdura.contracts.public.events.views import (
    CommandSummary,
    ContextEvent,
    EventActionExecutionView,
    EventActivityView,
    EventCodeExecutionView,
    EventFiredView,
    EventScheduleOccurrenceView,
    EventSourceRejectedView,
    EventSourceSpecView,
    EventUnreadableView,
    EventWakeExecutionView,
    UnreadableContextEvent,
    WebhookEventSourceView,
)
from perdura.kernel.context.code_run_state import CodeRunId, CodeRunOutcome
from perdura.kernel.context.events.commands import (
    cancel_subscription_command,
    resume_subscription_command,
)
from perdura.kernel.context.events.models import (
    EventSubscriptionCancelled,
    EventSubscriptionRecord,
    EventSubscriptionResumed,
)
from perdura.kernel.context.events.occurrences import EventOccurrence
from perdura.kernel.context.events.projections import occurrences, pause_error
from perdura.kernel.context.events.registration import readable_action
from perdura.kernel.context.events.released_commands import (
    command_end,
    released_command,
)
from perdura.kernel.context.events.schedule_projections import (
    EventScheduleOccurrenceRecord,
    build_context_event_schedule,
)
from perdura.kernel.context.events.subscription_reads import (
    damaged_subscriptions,
    readable_subscription,
    sound_subscriptions,
    unavailable_file_events,
)
from perdura.kernel.context.open_code import open_code_run
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.rows import (
    CODE_RUN_CLAIM,
    CODE_RUN_RECORD,
    CODE_RUN_SETTLEMENT,
    EVENT_OCCURRENCE,
    context_of,
)
from perdura.kernel.context.scheduling.models import SubscriptionId
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import (
    derive_ingress_command_id,
    stored_message_id,
)
from perdura.kernel.messaging.message_log import (
    AppendReceipt,
    CommandCommitReceipt,
    PositionedMessage,
    StoredRowInvalid,
)
from perdura.kernel.messaging.rows import RowPage, RowReader
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    MessageId,
    OccurredAt,
)
from pydantic import TypeAdapter
from returns.result import Failure, Result, Success


class ContextEventRuntime(OperatorRowReads, Protocol):
    def hold(self) -> AbstractAsyncContextManager[None]: ...

    def command_time(self) -> OccurredAt: ...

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


def command_summary(
    rows: ContextRows, record: EventSubscriptionRecord
) -> CommandSummary | None:
    """Count only recorded command firings, keeping their own elapsed time."""

    attempts = skipped = 0
    duration: float | None = None
    fired_at = exit_code = status = None
    for occurrence in occurrences(
        rows, subscription_id=record.subscription.subscription_id
    ):
        if (
            isinstance(occurrence, StoredRowInvalid)
            or occurrence.command_selected is None
        ):
            continue
        command = released_command(rows, occurrence)
        if command is None:
            skipped += int(
                not occurrence.waits
                and rows.get(CODE_RUN_RECORD, str(occurrence.code_run_id)) is None
            )
            continue
        attempts += 1
        if command.started_at is not None and command.terminal_at is not None:
            duration = (duration or 0.0) + (
                command.terminal_at - command.started_at
            ) * 1000
        if fired_at is None:
            fired_at = occurrence.occurred_at
            status, _ = command_end(command)
            value = None if command.result is None else command.result.value
            if isinstance(value, dict) and isinstance(value.get("exit_code"), int):
                exit_code = value["exit_code"]
    if not attempts and not skipped:
        return None
    return CommandSummary(
        attempts=attempts,
        skipped=skipped,
        duration_ms=duration,
        fired_at=fired_at,
        exit_code=exit_code,
        status=status,
        pause_reason=record.hold,
    )


def _context_events(
    rows: ContextRows, public_base_url: str, unheard_now: frozenset[str]
) -> list[ContextEvent]:
    """Every subscription of the Context with its times, last fired first."""

    # A Context at rest watches nothing now, and what it was told stands.
    unheard_files = unheard_now | unavailable_file_events(rows)
    events: list[ContextEvent] = []
    for record in sound_subscriptions(rows, RowPage()):
        subscription, status = record.subscription, record.status
        identity, source = subscription.subscription_id, subscription.source
        active = status is EventSubscriptionStatus.ACTIVE
        action = readable_action(rows, subscription.action)
        damaged = isinstance(action, StoredRowInvalid)
        unheard = source.kind is EventSourceKind.FILE and not (
            unheard_files.isdisjoint(("", str(identity)))
        )
        events.append(
            ContextEvent(
                event_id=identity,
                owner_context_id=subscription.owner_context_id,
                origin=subscription.origin,
                source=source_view(source, public_base_url),
                action=None if damaged else action,
                unreadable=UnreadableRecord(kind=action.kind, key=action.key)
                if damaged
                else None,
                notify=subscription.notify,
                status=status,
                source_runtime=EventSourceRuntimeStatus.READY
                if active and not unheard
                else EventSourceRuntimeStatus.UNAVAILABLE,
                fire_count=record.fire_count,
                command_summary=command_summary(rows, record),
                registered_at=record.registered_at,
                next_fire_at=record.waits_until,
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


_CODE_RUN_OUTCOMES = {
    CodeRunOutcome.SUCCEEDED: OperationOutcome.SUCCEEDED,
    CodeRunOutcome.FAILED: OperationOutcome.FAILED,
    CodeRunOutcome.CANCELLED: OperationOutcome.CANCELLED,
    CodeRunOutcome.INTERRUPTED: OperationOutcome.OUTCOME_UNKNOWN,
    # The handler finished by yielding a request for a separate inference.
    CodeRunOutcome.NEEDS_DECISION: OperationOutcome.SUCCEEDED,
}


# A release ran one command of a subscription at a time and kept one waiting.
_COMMAND_NOT_RUN = (
    "The command did not run for this firing: an earlier firing's command had "
    "not finished, or the subscription stopped first."
)


def _code_execution(
    rows: RowReader, code_run_id: CodeRunId
) -> tuple[EventCodeExecutionView, OperationOutcome | None]:
    """Where the code of a firing stands, and how it ended."""

    settled = rows.get(CODE_RUN_SETTLEMENT, str(code_run_id))
    if settled is not None:
        outcome = _CODE_RUN_OUTCOMES[settled.outcome]
        return EventCodeExecutionView(
            phase=OperationPhase.SETTLED,
            error=None
            if outcome is OperationOutcome.SUCCEEDED
            else settled.detail or None,
        ), outcome
    if rows.where(CODE_RUN_CLAIM, "code_run", str(code_run_id)):
        return EventCodeExecutionView(phase=OperationPhase.EXECUTING), None
    if open_code_run(rows, code_run_id) is not None:
        return EventCodeExecutionView(phase=OperationPhase.REQUEST_COMMITTED), None
    return EventCodeExecutionView(), None


def _command_execution(
    rows: RowReader, occurrence: EventOccurrence
) -> tuple[EventCodeExecutionView, OperationOutcome | None] | None:
    """How the command of a released firing ended, or None when none ran."""

    if (command := released_command(rows, occurrence)) is not None:
        outcome, error = command_end(command)
        return EventCodeExecutionView(phase=command.phase, error=error), outcome
    # A command selected and not started runs once after the upgrade, as code.
    execution, outcome = _code_execution(rows, occurrence.code_run_id)
    if execution.phase is None and not occurrence.waits:
        return None
    return execution, outcome


def _event_activity(
    rows: RowReader, occurrence: EventOccurrence | StoredRowInvalid
) -> EventActivityView:
    if isinstance(occurrence, StoredRowInvalid):
        number = occurrence.number
        fired = (
            None
            if number is None
            else rows.found_by(EVENT_OCCURRENCE, number, "subscription")
        )
        return EventUnreadableView(
            activity_id=MessageId(occurrence.key),
            event_id=None if fired is None else SubscriptionId(fired),
            unreadable=UnreadableRecord(kind=occurrence.kind, key=occurrence.key),
        )
    if (refused := occurrence.refused) is not None:
        return EventSourceRejectedView(
            activity_id=occurrence.message_id,
            event_id=occurrence.subscription_id,
            occurred_at=occurrence.occurred_at,
            occurrence=occurrence.source,
            rejection=f"{refused.reason.value}: {refused.detail}",
        )
    execution: EventActionExecutionView
    if occurrence.command_selected is not None:
        ran = _command_execution(rows, occurrence)
        if ran is None:
            return EventSourceRejectedView(
                activity_id=occurrence.message_id,
                event_id=occurrence.subscription_id,
                occurred_at=occurrence.occurred_at,
                occurrence=occurrence.source,
                rejection=_COMMAND_NOT_RUN,
            )
        execution, outcome = ran
    elif occurrence.action is None:
        # A subscription is stored in the Context that owns it.
        execution, outcome = (
            EventWakeExecutionView(owner_context_id=context_of(rows).context_id),
            None,
        )
    else:
        execution, outcome = _code_execution(rows, occurrence.code_run_id)
    return EventFiredView(
        activity_id=occurrence.message_id,
        event_id=occurrence.subscription_id,
        occurred_at=occurrence.occurred_at,
        occurrence=occurrence.source,
        execution=execution,
        outcome=outcome,
    )


def _newest_first(listed: list[EventActivityView]) -> list[EventActivityView]:
    """In the order of their times; a damaged one has none and stays by its neighbour."""

    at, timed = math.inf, []
    for item in listed:
        if not isinstance(item, EventUnreadableView):
            at = item.occurred_at
        timed.append((at, item))
    return [item for _at, item in sorted(timed, key=lambda one: one[0], reverse=True)]


def _event_schedule_occurrence(
    record: EventScheduleOccurrenceRecord,
) -> EventScheduleOccurrenceView:
    return EventScheduleOccurrenceView(
        event_id=SubscriptionId(record.event_id),
        owner_context_id=ContextId(record.owner_context_id),
        scheduled_at=record.scheduled_at,
    )


def _not_resumable(
    event_id: SubscriptionId, damage: StoredRowInvalid
) -> ConflictBoundaryError:
    return ConflictBoundaryError(
        problem=BoundaryProblem(
            message=(
                "This subscription is stored damaged, so it cannot be resumed. "
                "Cancel it and let the Agent subscribe again."
            ),
            detail={"event_id": str(event_id), "unreadable": str(damage)},
        )
    )


class EventUseCases:
    def __init__(
        self,
        runtime: ContextEventRuntime,
        *,
        public_base_url: str,
        unheard_files: Callable[[ContextId], frozenset[str]],
    ) -> None:
        self._runtime = runtime
        self._unheard_files = unheard_files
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
                lambda rows: _context_events(
                    rows, self._public_base_url, self._unheard_files(context_id)
                ),
            )

        return await boundary_result(read)

    async def list_unreadable_events(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> Result[list[UnreadableContextEvent], BoundaryError]:
        """The subscriptions `list_events` cannot show: their own row is damaged."""

        async def read() -> list[UnreadableContextEvent]:
            return await self._runtime.read(
                call,
                context_id,
                lambda rows: [
                    UnreadableContextEvent(
                        event_id=SubscriptionId(damage.key),
                        unreadable=UnreadableRecord(kind=damage.kind, key=damage.key),
                    )
                    for damage in damaged_subscriptions(rows)
                ],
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
        limit: int | None = None,
        before: MessageId | None = None,
    ) -> Result[list[EventActivityView], BoundaryError]:
        async def read() -> list[EventActivityView]:
            def within(at: OccurredAt) -> bool:
                return (since is None or at >= since) and (until is None or at <= until)

            def activity(rows: ContextRows) -> list[EventActivityView]:
                found = occurrences(
                    rows,
                    subscription_id=None
                    if event_id is None
                    else SubscriptionId(event_id),
                    before=before,
                    within=within,
                    limit=limit,
                )
                return [_event_activity(rows, occurrence) for occurrence in found]

            if limit is not None and limit < 1:
                raise ValueError(f"A page holds at least one entry; limit={limit!r}")
            listed = await self._runtime.read(call, context_id, activity)
            if limit is not None:
                # The last entry of a page is where the next one goes on.
                return listed
            # One clock can go back, so the order of recording is not that of time.
            return _newest_first(listed)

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
    ) -> EventSubscriptionRecord | StoredRowInvalid:
        record = await self._runtime.read(
            call, context_id, lambda rows: readable_subscription(rows, event_id)
        )
        if record is None:
            raise KeyError(f"Event {event_id!r} is not in Context {context_id!r}")
        if (
            not isinstance(record, StoredRowInvalid)
            and record.subscription.owner_context_id != context_id
        ):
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
                command_id = derive_ingress_command_id(
                    call.idempotency_key, CANCEL_EVENT_SUBSCRIPTION
                )
                try:
                    record = await self._owned(call.call, context_id, event_id)
                except KeyError:
                    # A damaged one is gone once it was cancelled.
                    if not await self._cancelled_by(
                        call.call, context_id, command_id, event_id
                    ):
                        raise
                    record = None
                if record is not None and (
                    isinstance(record, StoredRowInvalid) or not record.cancelled
                ):
                    await self._runtime.submit(
                        call,
                        context_id,
                        cancel_subscription_command(
                            command_id, event_id, self._runtime.command_time()
                        ),
                    )
                return EventCancellation(
                    status=EventSubscriptionStatus.CANCELLED,
                    context_id=context_id,
                    event_id=event_id,
                )

        return await boundary_result(commit)

    async def _cancelled_by(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        command_id: CommandId,
        event_id: SubscriptionId,
    ) -> bool:
        """Whether this request already ended this subscription."""

        prior = await self._runtime.read_command_receipt(call, context_id, command_id)
        message_id = (
            None
            if prior is None
            else stored_message_id(command_id, prior.receipt.message_ids)
        )
        if message_id is None:
            return False
        positioned = await self._runtime.get_message(context_id, message_id)
        fact = None if positioned is None else positioned[2].data
        return (
            isinstance(fact, EventSubscriptionCancelled)
            and fact.subscription_id == event_id
        )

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
                if isinstance(record, StoredRowInvalid):
                    return Failure(_not_resumable(event_id, record))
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
                await self._runtime.submit(
                    call,
                    context_id,
                    resume_subscription_command(
                        command_id, event_id, self._runtime.command_time()
                    ),
                )
                resumed = await self._owned(call.call, context_id, event_id)
                if isinstance(resumed, StoredRowInvalid):
                    return Failure(_not_resumable(event_id, resumed))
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

        A resumed timer was active if it had a next time. Another source waits
        for no time: it was active unless it fires only once.
        """

        event_id = record.subscription.subscription_id

        message_id = stored_message_id(command_id, prior.receipt.message_ids)
        if message_id is None:
            raise RuntimeError("Resume receipt does not identify its resumed fact")
        positioned = await self._runtime.get_message(context_id, message_id)
        fact = None if positioned is None else positioned[2].data
        if not isinstance(fact, EventSubscriptionResumed):
            raise RuntimeError("Resume receipt does not identify its resumed fact")
        if fact.subscription_id != event_id:
            return Failure(
                IdempotencyConflictBoundaryError(
                    problem=BoundaryProblem(
                        message="Idempotency-Key was reused with different input.",
                        detail={"command_id": str(command_id)},
                    )
                )
            )
        if record.subscription.source.kind is EventSourceKind.TIMER:
            # A resume of v0.1.4 stated the next time in a second fact.
            active = fact.next_due_at is not None or len(prior.receipt.message_ids) > 1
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
