"""Public Events views projected from ContextState and canonical Context Messages."""

from __future__ import annotations

from typing import Annotated, Literal, Protocol

from perdura.abi.execution.syscall import (
    EventOperationOrigin,
    OperationOutcome,
    OperationPhase,
    OperationRecord,
)
from perdura.abi.notice.message import revalidate_closed_frozen_model
from perdura.abi.notice.message_name import MessageName
from perdura.abi.plugin.events import (
    EventActionKind,
    EventActionSpec,
    EventSourceKind,
    EventSourceRuntimeStatus,
    EventSourceValue,
    EventSubscriptionOrigin,
    EventSubscriptionStatus,
    RuntimeEventSourceSpec,
    SpawnHoldReason,
)
from perdura.kernel.context.code_run_state import (
    CodeRunId,
    CodeRunOutcome,
    CodeRunSettlement,
    CodeRunState,
    code_run_id_forms,
    event_code_command_id,
)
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
    SpawnFireReference,
)
from perdura.kernel.context.events.source_failure import (
    EVENT_SOURCE_RESTORED,
    EVENT_SOURCE_UNAVAILABLE,
    SourceKind,
    SourceRestored,
    SourceUnavailable,
)
from perdura.kernel.context.events.spawn import spawn_operation_id
from perdura.kernel.context.scheduling.models import (
    EventTimerTarget,
    ScheduleState,
    SubscriptionId,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.messaging.message_log import MessageLogPage, PositionedMessage
from perdura.primitive.derived_index import DerivedIndex
from perdura.primitive.identities import ContextId, LogPosition, MessageId
from perdura.primitive.text import clip_cell
from pydantic import BaseModel, Field


class EventLastRunRecord(BaseModel, frozen=True):
    """The latest run a spawn subscription started: when, and how it ended.

    ``outcome`` is absent while the run has not ended. ``exit_code`` is the
    command's own exit status when it ran to an end.
    """

    fired_at: float
    outcome: OperationOutcome | None = None
    exit_code: int | None = None


class AgentEventRecord(BaseModel, frozen=True):
    """One retained source-to-action rule and its disposable runtime view."""

    event_id: str
    owner_context_id: str
    origin: EventSubscriptionOrigin
    source: RuntimeEventSourceSpec
    action: EventActionSpec
    status: EventSubscriptionStatus
    source_runtime: EventSourceRuntimeStatus
    fire_count: int = 0
    registered_at: float
    next_fire_at: float | None = None
    last_fired_at: float | None = None
    name: str | None = None
    last_run: EventLastRunRecord | None = None
    pause_reason: SpawnHoldReason | None = None


class EventMsgExecutionRecord(BaseModel, frozen=True):
    """The Context a message action addresses through canonical input admission."""

    kind: Literal[EventActionKind.MSG] = EventActionKind.MSG
    owner_context_id: str


class EventCodeExecutionRecord(BaseModel, frozen=True):
    """The durable Operation an event Code action started, if any.

    Live Code Resource execution is withdrawn. A historical CODE fire with
    no Operation reports ``error`` and ``OperationOutcome.OUTCOME_UNKNOWN``.
    """

    kind: Literal[EventActionKind.CODE] = EventActionKind.CODE
    operation_id: str | None = None
    phase: OperationPhase | None = None
    error: str | None = None


class EventSpawnExecutionRecord(BaseModel, frozen=True):
    """The command a spawn fire ran, if it was selected to run.

    ``exit_code`` is the command's exit status once it ran to an end, and
    ``stderr_line`` the first non-empty line it wrote to standard error.
    """

    kind: Literal[EventActionKind.SPAWN] = EventActionKind.SPAWN
    selected: bool
    operation_id: str | None = None
    phase: OperationPhase | None = None
    error: str | None = None
    exit_code: int | None = None
    stderr_line: str | None = None


EventExecutionRecord = Annotated[
    EventMsgExecutionRecord | EventCodeExecutionRecord | EventSpawnExecutionRecord,
    Field(discriminator="kind"),
]


class EventActivityRecord(BaseModel, frozen=True):
    """One occurrence and its canonical effect outcome when an execution record exists."""

    activity_id: str
    event_id: str
    occurred_at: float
    occurrence: EventSourceValue
    action: EventActionSpec | None = None
    rejection: str | None = None
    execution: EventExecutionRecord | None = None
    outcome: OperationOutcome | None = None


class EventQueryAccess(Protocol):
    async def context_snapshot(self, context_id: ContextId) -> ContextState: ...

    async def context_read_by_name(
        self,
        context_id: ContextId,
        name: MessageName,
        *,
        after: LogPosition,
        limit: int,
    ) -> MessageLogPage: ...


def next_fire_at_for_subscription(
    subscription_id: SubscriptionId, schedules: ScheduleState
) -> float | None:
    """This subscription's next pending Timer instant, or absent.

    The sole authority for "does this subscription have a next instant":
    `build_context_events` (the Job-scope Events read) and the instance-scope
    Dashboard traversal (`dashboard_job_use_cases._firings_for_job`)
    both call this rather than each walking `schedules` on its own, so the two
    surfaces cannot come to disagree about which subscriptions have one. A cancelled or exhausted subscription's schedule, if one is still
    `PENDING`, is not filtered out here -- callers gate on
    `EventSubscriptionRecord.status` themselves, the same way
    `build_context_events` already does below.
    """

    return _NEXT_FIRE_TIMES.of(schedules, lambda: _next_fire_times(schedules)).get(
        subscription_id
    )


def _next_fire_times(schedules: ScheduleState) -> dict[SubscriptionId, float]:
    by_subscription: dict[SubscriptionId, float] = {}
    for schedule in schedules.pending():
        if isinstance(schedule.target, EventTimerTarget):
            by_subscription.setdefault(
                schedule.target.subscription_id, float(schedule.due_at)
            )
    return by_subscription


_NEXT_FIRE_TIMES: DerivedIndex[ScheduleState, dict[SubscriptionId, float]] = (
    DerivedIndex()
)


def next_agent_timer_fire_at(state: ContextState) -> float | None:
    """The earliest next instant of the Context's active Agent timer subscriptions.

    Absent when it has none: file and webhook sources, cancelled or exhausted
    timers and runtime instruction watches do not count.
    """

    return min(
        (
            instant
            for record in state.events.subscriptions
            if record.status is EventSubscriptionStatus.ACTIVE
            and record.subscription.origin is EventSubscriptionOrigin.AGENT
            and record.subscription.source.kind is EventSourceKind.TIMER
            and (
                instant := next_fire_at_for_subscription(
                    record.subscription.subscription_id, state.schedules
                )
            )
            is not None
        ),
        default=None,
    )


async def build_context_events(
    access: EventQueryAccess,
    context_id: ContextId,
) -> list[AgentEventRecord]:
    """Project retained Event subscriptions. A task_id of None spans the whole Job.

    The snapshot and the fire history are Job-wide either way; the Task is only a
    filter over the Job's subscriptions.
    """
    state = await access.context_snapshot(context_id)
    registrations, fires, _rejections = await _event_history(access, context_id, state)
    file_events_unavailable = await _file_events_unavailable(access, context_id, state)
    records: list[AgentEventRecord] = []
    for record in state.events.subscriptions:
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
        next_fire_at = next_fire_at_for_subscription(
            subscription.subscription_id, state.schedules
        )
        records.append(
            AgentEventRecord(
                event_id=str(subscription.subscription_id),
                # Attribution comes from the subscription, not from the request, so an
                # aggregated list stays attributable per row.
                owner_context_id=str(subscription.owner_context_id),
                origin=subscription.origin,
                source=source,
                action=subscription.action,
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
                last_run=_last_run(
                    state, record, fires.get(subscription.subscription_id, ())
                ),
                pause_reason=record.spawn_hold,
            )
        )
    records.sort(
        key=lambda item: item.last_fired_at or item.registered_at, reverse=True
    )
    return records


def _last_run(
    state: ContextState,
    record: EventSubscriptionRecord,
    fires: tuple[_RecordedFire, ...],
) -> EventLastRunRecord | None:
    """The newest firing of a spawn subscription that started a run."""

    for fire in reversed(fires):
        if not (
            isinstance(fire.payload.action, SpawnFireReference)
            and fire.payload.action.selected
        ):
            continue
        operation = state.operations.get(
            spawn_operation_id(
                state.record.context_id,
                EventOperationOrigin(
                    subscription_id=record.subscription.subscription_id,
                    fired_message_id=MessageId(fire.message_id),
                ),
            )
        )
        if operation is None:
            continue
        value = None if operation.result is None else operation.result.value
        exit_code = value.get("exit_code") if isinstance(value, dict) else None
        return EventLastRunRecord(
            fired_at=fire.fired_at,
            outcome=operation.outcome,
            exit_code=exit_code if isinstance(exit_code, int) else None,
        )
    return None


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
    state = await access.context_snapshot(context_id)
    # An absent subscription is a caller error, not an empty result; require it
    # before the walk so the failure names the id rather than returning nothing.
    subscriptions = (
        state.events.subscriptions
        if event_id is None
        else (state.events.require(SubscriptionId(event_id)),)
    )
    selected = subscriptions
    if not selected:
        return []
    _registrations, fires, rejections = await _event_history(access, context_id, state)
    activities: list[EventActivityRecord] = []
    for record in selected:
        subscription_id = record.subscription.subscription_id
        current_event_id = str(subscription_id)
        for fire in fires.get(subscription_id, ()):
            activities.append(_activity_for_fire(state, current_event_id, record, fire))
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
    state: ContextState,
) -> tuple[
    dict[str, float],
    dict[str, tuple[_RecordedFire, ...]],
    dict[str, tuple[_RecordedRejection, ...]],
]:
    registrations: dict[str, float] = {}
    fires: dict[str, list[_RecordedFire]] = {}
    rejections: dict[str, list[_RecordedRejection]] = {}

    for _position, _schema_version, message in await _read_named(
        access, context_id, EVENT_SUBSCRIPTION_REGISTERED, state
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
        access, context_id, EVENT_FIRED, state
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
        access, context_id, EVENT_SOURCE_CONDITION_FAILED, state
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


# One message name, in log order, bounded by the snapshot the projection was
# taken against. A message committed after that snapshot is not part of the
# state being projected, so it is excluded rather than mixed in.
async def _file_events_unavailable(
    access: EventQueryAccess,
    context_id: ContextId,
    state: ContextState,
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
            access, context_id, name, state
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
    state: ContextState,
) -> MessageLogPage:
    collected: list[PositionedMessage] = []
    cursor = LogPosition(0)
    while cursor < state.log_position:
        page = await access.context_read_by_name(
            context_id, name, after=cursor, limit=256
        )
        if not page:
            break
        for entry in page:
            position = entry[0]
            if position > state.log_position:
                return tuple(collected)
            collected.append(entry)
            cursor = position
    return tuple(collected)


def _activity_for_fire(
    state: ContextState,
    event_id: str,
    record: EventSubscriptionRecord,
    fire: _RecordedFire,
) -> EventActivityRecord:
    execution, outcome = _execution_for_fire(state, record, fire)
    return EventActivityRecord(
        activity_id=str(fire.message_id),
        event_id=event_id,
        occurred_at=float(fire.fired_at),
        occurrence=fire.payload.source,
        action=None
        if isinstance(fire.payload.action, SpawnFireReference)
        else fire.payload.action,
        execution=execution,
        outcome=outcome,
    )


def _execution_for_fire(
    state: ContextState,
    record: EventSubscriptionRecord,
    fire: _RecordedFire,
) -> tuple[EventExecutionRecord, OperationOutcome | None]:
    subscription = record.subscription
    action_kind = fire.payload.action.kind
    if action_kind is EventActionKind.MSG:
        return _msg_execution(str(subscription.owner_context_id))
    if isinstance(fire.payload.action, SpawnFireReference):
        origin = EventOperationOrigin(
            subscription_id=subscription.subscription_id,
            fired_message_id=MessageId(fire.message_id),
        )
        operation = state.operations.get(
            spawn_operation_id(state.record.context_id, origin)
        )
        result = (
            None
            if operation is None or operation.result is None
            else operation.result.value
        )
        exit_code = result.get("exit_code") if isinstance(result, dict) else None
        stderr = result.get("stderr") if isinstance(result, dict) else None
        return EventSpawnExecutionRecord(
            selected=fire.payload.action.selected,
            operation_id=None if operation is None else str(operation.operation_id),
            phase=None if operation is None else operation.phase,
            error=None
            if operation is None or operation.error is None
            else operation.error.agent_sentence,
            exit_code=exit_code if isinstance(exit_code, int) else None,
            stderr_line=_first_line(stderr) if isinstance(stderr, str) else None,
        ), None if operation is None else operation.outcome
    return _code_execution(state, record, fire)


_STDERR_LINE_LIMIT = 300


def _first_line(text: str) -> str | None:
    """The first non-empty line of ``text``, cut to a length one row can hold."""

    line = next((line.strip() for line in text.splitlines() if line.strip()), None)
    return None if line is None else clip_cell(line, _STDERR_LINE_LIMIT)


def _msg_execution(
    owner_context_id: str,
) -> tuple[EventMsgExecutionRecord, OperationOutcome | None]:
    return EventMsgExecutionRecord(owner_context_id=owner_context_id), None


WITHDRAWN_CODE_RESOURCE = (
    "Code Resource is withdrawn; long-running isolated programs use "
    "session.spawn(...) on a ShellSessionHandle from "
    "shell.new_session()"
)


_SETTLED_CODE_RUNS: DerivedIndex[CodeRunState, dict[CodeRunId, CodeRunSettlement]] = (
    DerivedIndex()
)

_CODE_RUN_OUTCOMES = {
    CodeRunOutcome.SUCCEEDED: OperationOutcome.SUCCEEDED,
    CodeRunOutcome.FAILED: OperationOutcome.FAILED,
    CodeRunOutcome.CANCELLED: OperationOutcome.CANCELLED,
    CodeRunOutcome.INTERRUPTED: OperationOutcome.OUTCOME_UNKNOWN,
    # The handler finished by yielding a request for a separate inference.
    CodeRunOutcome.NEEDS_DECISION: OperationOutcome.SUCCEEDED,
}


def _code_execution(
    state: ContextState,
    record: EventSubscriptionRecord,
    fire: _RecordedFire,
) -> tuple[EventCodeExecutionRecord, OperationOutcome | None]:
    runs = state.code_runs
    settled_runs = _SETTLED_CODE_RUNS.of(
        runs, lambda: {item.claim.code_run_id: item for item in runs.settled}
    )
    short_code_run_id, legacy_code_run_id = code_run_id_forms(
        event_code_command_id(MessageId(fire.message_id))
    )
    code_run_id = (
        legacy_code_run_id
        if legacy_code_run_id in settled_runs
        or (runs.active is not None and runs.active.code_run_id == legacy_code_run_id)
        or any(item.code_run_id == legacy_code_run_id for item in runs.pending)
        else short_code_run_id
    )
    settled = settled_runs.get(code_run_id)
    if settled is not None:
        outcome = _CODE_RUN_OUTCOMES[settled.outcome]
        return EventCodeExecutionRecord(
            phase=OperationPhase.SETTLED,
            error=None
            if outcome is OperationOutcome.SUCCEEDED
            else settled.detail or None,
        ), outcome
    if runs.active is not None and runs.active.code_run_id == code_run_id:
        return EventCodeExecutionRecord(phase=OperationPhase.EXECUTING), None
    if any(item.code_run_id == code_run_id for item in runs.pending):
        return EventCodeExecutionRecord(phase=OperationPhase.REQUEST_COMMITTED), None

    if (
        record.code_goal_revision is not None
        and record.code_goal_revision != runs.goal_revision.value
    ):
        return EventCodeExecutionRecord(
            phase=OperationPhase.SETTLED,
            error="The Context goal changed before this handler could run.",
        ), OperationOutcome.CANCELLED

    operation = _event_operation(state, record, fire)
    if operation is None:
        return (
            EventCodeExecutionRecord(error=WITHDRAWN_CODE_RESOURCE),
            OperationOutcome.OUTCOME_UNKNOWN,
        )
    execution = EventCodeExecutionRecord(
        operation_id=str(operation.operation_id),
        phase=operation.phase,
        error=None if operation.error is None else operation.error.developer.summary,
    )
    # An Operation carries no outcome before it settles, and its outcome is
    # already an OperationOutcome once it does — this is a copy, not a mapping.
    return execution, operation.outcome


def _event_operation(
    state: ContextState,
    record: EventSubscriptionRecord,
    fire: _RecordedFire,
) -> OperationRecord | None:
    subscription_id = record.subscription.subscription_id
    fired_message_id = MessageId(fire.message_id)
    return next(
        (
            operation
            for operation in state.operations.operations
            if isinstance(operation.origin, EventOperationOrigin)
            and operation.origin.subscription_id == subscription_id
            and operation.origin.fired_message_id == fired_message_id
        ),
        None,
    )


__all__ = [
    "WITHDRAWN_CODE_RESOURCE",
    "AgentEventRecord",
    "EventActivityRecord",
    "EventCodeExecutionRecord",
    "EventExecutionRecord",
    "EventLastRunRecord",
    "EventMsgExecutionRecord",
    "EventQueryAccess",
    "build_context_event_activity",
    "build_context_events",
    "next_fire_at_for_subscription",
]
