"""Public Events views of a Context: its subscriptions, and what its facts say fired."""

from __future__ import annotations

from collections.abc import Callable
from typing import Annotated, Literal, Protocol

from perdura.abi.execution.syscall import OperationOutcome, OperationPhase
from perdura.abi.notice.message import revalidate_closed_frozen_model
from perdura.abi.notice.message_name import MessageName
from perdura.abi.plugin.events import (
    EventExecutionKind,
    EventFunctionAction,
    EventSourceKind,
    EventSourceValue,
    EventSubscriptionOrigin,
)
from perdura.kernel.context.code_run_state import (
    FIRING_CODE_FOLLOWS,
    FIRING_EVENT_FOLLOWS,
    CodeRunOutcome,
    code_run_id_of,
    event_code_command_id,
)
from perdura.kernel.context.events.firing_rows import last_judged_firing, pending_timers
from perdura.kernel.context.events.messages import (
    EVENT_FIRED,
    EVENT_SOURCE_CONDITION_FAILED,
)
from perdura.kernel.context.events.models import (
    EventFired,
    EventSourceConditionFailed,
)
from perdura.kernel.context.open_code import open_code_run
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.rows import (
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


def pause_error(rows: RowReader, subscription_id: SubscriptionId) -> str | None:
    """How the run that paused this subscription failed."""

    last = last_judged_firing(rows, subscription_id)
    if last is None or not last.progress_limited:
        return None
    failed = last.detail.partition(FIRING_CODE_FOLLOWS)[0]
    return failed.partition(FIRING_EVENT_FOLLOWS)[0] or None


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
    position, records = await access.read(
        context_id, lambda rows: (rows.position, rows.all(SUBSCRIPTION))
    )
    selected = records
    if event_id is not None:
        # An absent subscription is the caller's error, not an empty result.
        selected = tuple(
            record
            for record in records
            if record.subscription.subscription_id == event_id
        )
        if not selected:
            raise KeyError(
                f"Event subscription does not exist; subscription_id={event_id!r}"
            )
    if not selected:
        return []
    fires, rejections = await _event_history(access, context_id, position)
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
    dict[str, tuple[_RecordedFire, ...]],
    dict[str, tuple[_RecordedRejection, ...]],
]:
    fires: dict[str, list[_RecordedFire]] = {}
    rejections: dict[str, list[_RecordedRejection]] = {}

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
        {key: tuple(value) for key, value in fires.items()},
        {key: tuple(value) for key, value in rejections.items()},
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
    code_run_id = code_run_id_of(event_code_command_id(MessageId(fire.message_id)))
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
    if open_code_run(rows, code_run_id) is not None:
        return EventCodeExecutionRecord(phase=OperationPhase.REQUEST_COMMITTED), None
    return EventCodeExecutionRecord(), None


__all__ = [
    "EventActivityRecord",
    "EventCodeExecutionRecord",
    "EventExecutionRecord",
    "EventQueryAccess",
    "EventWakeExecutionRecord",
    "build_context_event_activity",
    "next_agent_timer_fire_at",
    "next_fire_at_for_subscription",
    "pause_error",
]
