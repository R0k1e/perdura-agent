"""Public Events views of a Context: its subscriptions, and what its facts say fired."""

from __future__ import annotations

from collections.abc import Callable
from typing import Annotated, Literal, NamedTuple, Protocol

from perdura.abi.execution.code_run_notify import CodeRunNotify
from perdura.abi.execution.syscall import OperationOutcome, OperationPhase
from perdura.abi.notice.message import revalidate_closed_frozen_model
from perdura.abi.notice.message_name import MessageName
from perdura.abi.plugin.events import (
    EventExecutionKind,
    EventFunctionAction,
    EventSourceKind,
    EventSourceRuntimeStatus,
    EventSourceValue,
    EventSubscriptionOrigin,
    EventSubscriptionStatus,
    RuntimeEventSourceSpec,
    SubscriptionHoldReason,
)
from perdura.kernel.context.code_run_state import (
    FIRING_CODE_FOLLOWS,
    FIRING_EVENT_FOLLOWS,
    CodeRunOutcome,
    code_run_id_forms,
    event_code_command_id,
)
from perdura.kernel.context.events.firing_rows import last_judged_firing, pending_timers
from perdura.kernel.context.events.messages import (
    EVENT_FIRED,
    EVENT_SOURCE_CONDITION_FAILED,
    EVENT_SUBSCRIPTION_REGISTERED,
)
from perdura.kernel.context.events.models import (
    EventFired,
    EventSourceConditionFailed,
    EventSubscriptionRecord,
    EventSubscriptionRegistered,
)
from perdura.kernel.context.events.source_failure import (
    EVENT_SOURCE_RESTORED,
    EVENT_SOURCE_UNAVAILABLE,
    SourceKind,
    SourceRestored,
    SourceUnavailable,
)
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.rows import (
    CODE_RUN,
    CODE_RUN_CLAIM,
    CODE_RUN_SETTLEMENT,
    OPERATION,
    PENDING_FIRING,
    SUBSCRIPTION,
)
from perdura.kernel.context.scheduling.models import SubscriptionId
from perdura.kernel.messaging.message_log import MessageLogPage, PositionedMessage
from perdura.kernel.messaging.rows import RowReader
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.primitive.identities import ContextId, LogPosition, MessageId
from pydantic import BaseModel, Field


class AgentEventRecord(BaseModel, frozen=True):
    """One retained source-to-action rule and its disposable runtime view."""

    event_id: str
    owner_context_id: str
    origin: EventSubscriptionOrigin
    source: RuntimeEventSourceSpec
    action: EventFunctionAction | None = None
    notify: CodeRunNotify = CodeRunNotify.ON_FAILURE
    status: EventSubscriptionStatus
    source_runtime: EventSourceRuntimeStatus
    fire_count: int = 0
    registered_at: float
    next_fire_at: float | None = None
    last_fired_at: float | None = None
    name: str | None = None
    pause_reason: SubscriptionHoldReason | None = None
    # How the run that paused it failed.
    pause_error: str | None = None


class EventWakeExecutionRecord(BaseModel, frozen=True):
    """The Context whose model a firing without an action woke."""

    kind: Literal[EventExecutionKind.WAKE] = EventExecutionKind.WAKE
    owner_context_id: str


class EventCodeExecutionRecord(BaseModel, frozen=True):
    """The subscription CodeRun a firing submitted, and where it stands."""

    kind: Literal[EventExecutionKind.CODE] = EventExecutionKind.CODE
    phase: OperationPhase | None = None
    error: str | None = None


EventExecutionRecord = Annotated[
    EventWakeExecutionRecord | EventCodeExecutionRecord,
    Field(discriminator="kind"),
]


class EventActivityRecord(BaseModel, frozen=True):
    """One occurrence and its canonical effect outcome when an execution record exists."""

    activity_id: str
    event_id: str
    occurred_at: float
    occurrence: EventSourceValue
    action: EventFunctionAction | None = None
    rejection: str | None = None
    execution: EventExecutionRecord | None = None
    outcome: OperationOutcome | None = None


class EventQueryAccess(Protocol):
    async def read[AnswerT](
        self, context_id: ContextId, question: Callable[[ContextRows], AnswerT]
    ) -> AnswerT: ...

    async def context_read_by_name(
        self,
        context_id: ContextId,
        name: MessageName,
        *,
        after: LogPosition,
        limit: int,
    ) -> MessageLogPage: ...


def next_fire_at_for_subscription(
    rows: RowReader, subscription_id: SubscriptionId
) -> float | None:
    """The time this subscription's timer waits for, or None.

    Every view that shows a next time asks this. It does not look at the
    status: an ended subscription can still have a time, so callers show it
    only for an active one.
    """

    pending = pending_timers(rows, subscription_id)
    return float(pending[0].due_at) if pending else None


def next_agent_timer_fire_at(rows: RowReader) -> float | None:
    """The earliest next time of the Context's active Agent timers.

    None when it has none: file and webhook sources, cancelled or exhausted
    timers and runtime instruction watches do not count.
    """

    return min(
        (
            instant
            for record in rows.where(SUBSCRIPTION, "live", "1")
            if record.subscription.origin is EventSubscriptionOrigin.AGENT
            and record.subscription.source.kind is EventSourceKind.TIMER
            and (
                instant := next_fire_at_for_subscription(
                    rows, record.subscription.subscription_id
                )
            )
            is not None
        ),
        default=None,
    )


class _Subscriptions(NamedTuple):
    """The subscriptions at one position; their facts are read up to it."""

    position: LogPosition
    records: tuple[EventSubscriptionRecord, ...]
    next_fire_at: dict[SubscriptionId, float]
    pause_errors: dict[SubscriptionId, str]


def _subscriptions(rows: ContextRows) -> _Subscriptions:
    records = rows.all(SUBSCRIPTION)
    return _Subscriptions(
        rows.position,
        records,
        {
            subscription_id: instant
            for record in records
            if (
                instant := next_fire_at_for_subscription(
                    rows, subscription_id := record.subscription.subscription_id
                )
            )
            is not None
        },
        {
            subscription_id: error
            for record in records
            if record.hold is not None
            and (
                error := _pause_error(
                    rows, subscription_id := record.subscription.subscription_id
                )
            )
        },
    )


def _command_pause_errors(
    rows: RowReader,
    paused: tuple[SubscriptionId, ...],
    fires: dict[str, tuple[_RecordedFire, ...]],
) -> dict[SubscriptionId, str]:
    """How the last command of each subscription a release paused ended.

    No CodeRun of these states it; the newest command that ran does.
    """

    errors: dict[SubscriptionId, str] = {}
    for subscription_id in paused:
        for fire in reversed(fires.get(subscription_id, ())):
            if (
                fire.payload.command_selected
                and (command := _command_operation(rows, fire)) is not None
            ):
                if (error := _command_end(command)[1]) is not None:
                    errors[subscription_id] = error
                break
    return errors


def _pause_error(rows: RowReader, subscription_id: SubscriptionId) -> str | None:
    """How the run that paused this subscription failed."""

    last = last_judged_firing(rows, subscription_id)
    if last is None or not last.progress_limited:
        return None
    failed = last.detail.partition(FIRING_CODE_FOLLOWS)[0]
    return failed.partition(FIRING_EVENT_FOLLOWS)[0] or None


async def build_context_events(
    access: EventQueryAccess,
    context_id: ContextId,
) -> list[AgentEventRecord]:
    """Every subscription of the Context with its times, last fired first."""

    held = await access.read(context_id, _subscriptions)
    registrations, fires, _rejections = await _event_history(
        access, context_id, held.position
    )
    unexplained = tuple(
        record.subscription.subscription_id
        for record in held.records
        if record.hold is not None
        and record.subscription.subscription_id not in held.pause_errors
    )
    pause_errors = held.pause_errors | (
        await access.read(
            context_id, lambda rows: _command_pause_errors(rows, unexplained, fires)
        )
        if unexplained
        else {}
    )
    file_events_unavailable = await _file_events_unavailable(
        access, context_id, held.position
    )
    records: list[AgentEventRecord] = []
    for record in held.records:
        subscription = record.subscription
        source = subscription.source
        registered_at = registrations.get(subscription.subscription_id)
        if registered_at is None:
            raise ValueError(
                "event_projections: retained subscription has no registration message; "
                f"subscription_id={subscription.subscription_id!r}"
            )
        last_fire = fires.get(subscription.subscription_id, ())[-1:]
        last_fired_at = float(last_fire[0].fired_at) if last_fire else None
        next_fire_at = held.next_fire_at.get(subscription.subscription_id)
        records.append(
            AgentEventRecord(
                event_id=str(subscription.subscription_id),
                # Attribution comes from the subscription, not from the request, so an
                # aggregated list stays attributable per row.
                owner_context_id=str(subscription.owner_context_id),
                origin=subscription.origin,
                source=source,
                action=subscription.action,
                notify=subscription.notify,
                status=record.status,
                source_runtime=(
                    EventSourceRuntimeStatus.READY
                    if record.status is EventSubscriptionStatus.ACTIVE
                    and not (
                        file_events_unavailable and source.kind is EventSourceKind.FILE
                    )
                    else EventSourceRuntimeStatus.UNAVAILABLE
                ),
                fire_count=record.fire_count,
                registered_at=registered_at,
                next_fire_at=next_fire_at
                if record.status is EventSubscriptionStatus.ACTIVE
                else None,
                last_fired_at=last_fired_at,
                name=subscription.name,
                pause_reason=record.hold,
                pause_error=pause_errors.get(subscription.subscription_id),
            )
        )
    records.sort(
        key=lambda item: item.last_fired_at or item.registered_at, reverse=True
    )
    return records


async def build_context_event_activity(
    access: EventQueryAccess,
    context_id: ContextId,
    *,
    event_id: str | None = None,
    since: float | None = None,
    until: float | None = None,
) -> list[EventActivityRecord]:
    """Project committed occurrences across one Job, narrowed by its filters.

    One walk of the Job's event history answers every scope: the filters select
    from what that walk produced rather than each running a walk of its own.
    """
    held = await access.read(context_id, _subscriptions)
    selected = held.records
    if event_id is not None:
        # An absent subscription is the caller's error, not an empty result.
        selected = tuple(
            record
            for record in held.records
            if record.subscription.subscription_id == event_id
        )
        if not selected:
            raise KeyError(
                f"Event subscription does not exist; subscription_id={event_id!r}"
            )
    if not selected:
        return []
    _registrations, fires, rejections = await _event_history(
        access, context_id, held.position
    )
    # A CodeRun can have moved on since; the facts say only that it was asked.
    ran = await access.read(
        context_id,
        lambda rows: {
            fire.message_id: _execution(rows, fire)
            for record in selected
            for fire in fires.get(record.subscription.subscription_id, ())
            if fire.payload.action is not None
            or fire.payload.command_selected is not None
        },
    )
    activities: list[EventActivityRecord] = []
    for record in selected:
        subscription_id = record.subscription.subscription_id
        current_event_id = str(subscription_id)
        for fire in fires.get(subscription_id, ()):
            if fire.message_id in ran and ran[fire.message_id] is None:
                activities.append(
                    EventActivityRecord(
                        activity_id=fire.message_id,
                        event_id=current_event_id,
                        occurred_at=fire.fired_at,
                        occurrence=fire.payload.source,
                        rejection=_COMMAND_NOT_RUN,
                    )
                )
                continue
            execution, outcome = ran.get(fire.message_id) or (
                EventWakeExecutionRecord(
                    owner_context_id=str(record.subscription.owner_context_id)
                ),
                None,
            )
            activities.append(
                EventActivityRecord(
                    activity_id=fire.message_id,
                    event_id=current_event_id,
                    occurred_at=fire.fired_at,
                    occurrence=fire.payload.source,
                    action=fire.payload.action,
                    execution=execution,
                    outcome=outcome,
                )
            )
        activities.extend(
            EventActivityRecord(
                activity_id=str(rejection.message_id),
                event_id=current_event_id,
                occurred_at=float(rejection.occurred_at),
                occurrence=rejection.payload.source,
                rejection=(
                    f"{rejection.payload.reason.value}: {rejection.payload.detail}"
                ),
            )
            for rejection in rejections.get(subscription_id, ())
        )
    within = [
        activity
        for activity in activities
        if (since is None or activity.occurred_at >= since)
        and (until is None or activity.occurred_at <= until)
    ]
    within.sort(key=lambda item: item.occurred_at, reverse=True)
    return within


class _RecordedFire:
    def __init__(
        self, *, message_id: str, fired_at: float, payload: EventFired
    ) -> None:
        self.message_id = message_id
        self.fired_at = fired_at
        self.payload = payload


class _RecordedRejection:
    def __init__(
        self,
        *,
        message_id: str,
        occurred_at: float,
        payload: EventSourceConditionFailed,
    ) -> None:
        self.message_id = message_id
        self.occurred_at = occurred_at
        self.payload = payload


async def _event_history(
    access: EventQueryAccess,
    context_id: ContextId,
    until: LogPosition,
) -> tuple[
    dict[str, float],
    dict[str, tuple[_RecordedFire, ...]],
    dict[str, tuple[_RecordedRejection, ...]],
]:
    registrations: dict[str, float] = {}
    fires: dict[str, list[_RecordedFire]] = {}
    rejections: dict[str, list[_RecordedRejection]] = {}

    for _position, _schema_version, message in await _read_named(
        access, context_id, EVENT_SUBSCRIPTION_REGISTERED, until
    ):
        payload = revalidate_closed_frozen_model(
            message.data,
            model_type=EventSubscriptionRegistered,
            location=f"event_projections.registered message_id={message.meta.id!r}",
        )
        registrations[str(payload.subscription.subscription_id)] = float(
            message.meta.at
        )

    for _position, _schema_version, message in await _read_named(
        access, context_id, EVENT_FIRED, until
    ):
        fired = revalidate_closed_frozen_model(
            message.data,
            model_type=EventFired,
            location=f"event_projections.fired message_id={message.meta.id!r}",
        )
        fires.setdefault(str(fired.subscription_id), []).append(
            _RecordedFire(
                message_id=str(message.meta.id),
                fired_at=float(message.meta.at),
                payload=fired,
            )
        )

    for _position, _schema_version, message in await _read_named(
        access, context_id, EVENT_SOURCE_CONDITION_FAILED, until
    ):
        rejected = revalidate_closed_frozen_model(
            message.data,
            model_type=EventSourceConditionFailed,
            location=f"event_projections.rejected message_id={message.meta.id!r}",
        )
        rejections.setdefault(str(rejected.subscription_id), []).append(
            _RecordedRejection(
                message_id=str(message.meta.id),
                occurred_at=float(message.meta.at),
                payload=rejected,
            )
        )

    return (
        registrations,
        {key: tuple(value) for key, value in fires.items()},
        {key: tuple(value) for key, value in rejections.items()},
    )


async def _file_events_unavailable(
    access: EventQueryAccess,
    context_id: ContextId,
    until: LogPosition,
) -> bool:
    """Whether the latest file-events source fact says they are unavailable.

    The binding states an unavailability episode once and its end once, so
    the later of the two last facts is the current answer.
    """

    latest: dict[bool, LogPosition] = {}
    for name, model, unavailable in (
        (EVENT_SOURCE_UNAVAILABLE, SourceUnavailable, True),
        (EVENT_SOURCE_RESTORED, SourceRestored, False),
    ):
        for position, _schema_version, message in await _read_named(
            access, context_id, name, until
        ):
            payload = revalidate_closed_frozen_model(
                message.data,
                model_type=model,
                location=f"event_projections.source message_id={message.meta.id!r}",
            )
            if payload.source.kind is SourceKind.FILE_EVENTS:
                latest[unavailable] = position
    unavailable_at = latest.get(True)
    return unavailable_at is not None and unavailable_at > latest.get(
        False, LogPosition(0)
    )


async def _read_named(
    access: EventQueryAccess,
    context_id: ContextId,
    name: MessageName,
    until: LogPosition,
) -> MessageLogPage:
    """The facts of one name up to the position the rows were read at."""

    collected: list[PositionedMessage] = []
    cursor = LogPosition(0)
    while cursor < until:
        page = await access.context_read_by_name(
            context_id, name, after=cursor, limit=256
        )
        if not page:
            break
        for entry in page:
            position = entry[0]
            if position > until:
                return tuple(collected)
            collected.append(entry)
            cursor = position
    return tuple(collected)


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
# The end of a failed command's error output that is shown.
_COMMAND_STDERR_CHARS = 2000


def _execution(
    rows: RowReader, fire: _RecordedFire
) -> tuple[EventCodeExecutionRecord, OperationOutcome | None] | None:
    """What a firing ran and how it ended, or None when a release ran nothing."""

    if fire.payload.command_selected is None:
        return _code_execution(rows, fire)
    if (command := _command_operation(rows, fire)) is not None:
        outcome, error = _command_end(command)
        return EventCodeExecutionRecord(phase=command.phase, error=error), outcome
    # A command selected and not started runs once after the upgrade, as code.
    execution, outcome = _code_execution(rows, fire)
    if (
        execution.phase is None
        and rows.get(PENDING_FIRING, str(fire.message_id)) is None
    ):
        return None
    return execution, outcome


def _command_operation(
    rows: RowReader, fire: _RecordedFire
) -> NativeOperationRecord | None:
    """The Operation that ran a released subscription's command for a firing."""

    ran = rows.where(OPERATION, "claim", str(fire.message_id))
    return ran[0] if ran else None


def _command_end(
    command: NativeOperationRecord,
) -> tuple[OperationOutcome | None, str | None]:
    """How a command ended; one that exits with another status than 0 failed."""

    if command.error is not None:
        return command.outcome, command.error.developer.summary
    value = None if command.result is None else command.result.value
    exit_code = value.get("exit_code") if isinstance(value, dict) else None
    if not isinstance(value, dict) or exit_code in (None, 0):
        return command.outcome, None
    stderr = str(value.get("stderr") or "").strip()[-_COMMAND_STDERR_CHARS:]
    return OperationOutcome.FAILED, f"The command exited with {exit_code}" + (
        f": {stderr}" if stderr else ""
    )


def _code_execution(
    rows: RowReader, fire: _RecordedFire
) -> tuple[EventCodeExecutionRecord, OperationOutcome | None]:
    # A CodeRun of an older build keeps the longer id it was submitted under.
    for code_run_id in code_run_id_forms(
        event_code_command_id(MessageId(fire.message_id))
    ):
        settled = rows.get(CODE_RUN_SETTLEMENT, str(code_run_id))
        if settled is not None:
            outcome = _CODE_RUN_OUTCOMES[settled.outcome]
            return EventCodeExecutionRecord(
                phase=OperationPhase.SETTLED,
                error=None
                if outcome is OperationOutcome.SUCCEEDED
                else settled.detail or None,
            ), outcome
        if rows.where(CODE_RUN_CLAIM, "code_run", str(code_run_id)):
            return EventCodeExecutionRecord(phase=OperationPhase.EXECUTING), None
        if rows.get(CODE_RUN, str(code_run_id)) is not None:
            return EventCodeExecutionRecord(
                phase=OperationPhase.REQUEST_COMMITTED
            ), None
    return EventCodeExecutionRecord(), None


__all__ = [
    "AgentEventRecord",
    "EventActivityRecord",
    "EventCodeExecutionRecord",
    "EventExecutionRecord",
    "EventQueryAccess",
    "EventWakeExecutionRecord",
    "build_context_event_activity",
    "build_context_events",
    "next_agent_timer_fire_at",
    "next_fire_at_for_subscription",
]
