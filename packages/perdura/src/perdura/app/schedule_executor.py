"""Purpose-specific execution of due Context schedules."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from contextlib import ExitStack
from time import time as wall_clock_time
from typing import Protocol

from opentelemetry import trace
from opentelemetry.trace import Span, Tracer
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.plugin.events import (
    FIRE_EVENT_TIMER,
    FireEventTimer,
    FireOrdinal,
    RecurringTimerEventSource,
    TimerEventSource,
)
from perdura.abi.runtime_diagnostics import (
    RuntimeDiagnosticCode,
    RuntimeDiagnosticDraft,
    RuntimeDiagnosticSeverity,
)
from perdura.kernel.context.events.commands import (
    RECORD_MISSED_EVENT_TIMER,
    RecordMissedEventTimer,
    missed_timer_resumes,
    within_max_fires,
)
from perdura.kernel.context.scheduling.models import (
    DeliveryRetryTarget,
    EventTimerTarget,
    SchedulePhase,
    SchedulePurpose,
    ScheduleRecord,
    WorkDeadlineTarget,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.commands import FIRE_WORK_DEADLINE
from perdura.kernel.context.work.models import FireWorkDeadline
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import derive_intent_digest, derive_message_id
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.kernel.run.suspend_deadline import (
    FIRE_SUSPEND_DEADLINE,
    FireSuspendDeadline,
)
from perdura.primitive.identities import CommandId, ContextId, OccurredAt

# Same instrumentation scope name `perdura.infra.telemetry.otel.get_tracer()` uses:
# reading the process-global TracerProvider directly, rather than importing that
# infra-owned wrapper, keeps `perdura.app` off the `perdura.infra` dependency edge the
# approved import DAG forbids (`test_python_packages_follow_the_approved_import_dag`)
# while still resolving to the exact same configured tracer.
_TRACER_NAME = "perdura"

# How late a timer occurrence may be found and still fire. One found later came
# due while the machine slept: the schedule clock notices a due time passed
# during a sleep within this bound of waking, so an occurrence later than this
# was not missed by load. One that came due before this executor started came
# due while the Host was stopped. Neither is run late; its owner is told.
MISSED_FIRING_GRACE_SECONDS = 60.0


def get_tracer() -> Tracer:
    return trace.get_tracer(_TRACER_NAME)


class ScheduleRuntime(Protocol):
    async def snapshot(self, context_id: ContextId) -> ContextState: ...

    async def current(self, context_id: ContextId) -> ContextState: ...

    def new_deadline(self) -> LocalDeadline: ...

    async def submit(
        self,
        context_id: ContextId,
        command: Command,
        *,
        deadline: LocalDeadline,
    ) -> AppendReceipt: ...

    def command_time(self) -> OccurredAt: ...


class DeliveryScheduleCatchUp(Protocol):
    async def catch_up(self, context_id: ContextId) -> None: ...


class RuntimeDiagnosticSink(Protocol):
    """Structural match for `perdura.infra.telemetry.runtime_diagnostics
    .RuntimeDiagnosticSink`: `perdura.app` cannot import that infra module, so
    this Protocol -- like `ScheduleRuntime`/`DeliveryScheduleCatchUp` above --
    names the port shape locally instead."""

    def publish(self, diagnostic: RuntimeDiagnosticDraft) -> None: ...


class DurableScheduleExecutor:
    """Fire every currently due schedule through its owning domain command."""

    def __init__(
        self,
        *,
        runtime: ScheduleRuntime,
        deliveries: DeliveryScheduleCatchUp,
        diagnostic_sink: RuntimeDiagnosticSink | None = None,
        clock: Callable[[], float] = wall_clock_time,
        idle_maintenance: Callable[
            [ContextId, OccurredAt], Awaitable[OccurredAt | None]
        ]
        | None = None,
    ) -> None:
        self._runtime = runtime
        self._deliveries = deliveries
        self._diagnostic_sink = diagnostic_sink
        self._clock = clock
        self._idle_maintenance = idle_maintenance
        # Anything due before this instant came due while the Host was stopped.
        self._started_at = runtime.command_time()

    async def reconcile(self, context_id: ContextId) -> OccurredAt | None:
        with ExitStack() as stack:
            return await self._reconcile(context_id, stack)

    async def _reconcile(
        self, context_id: ContextId, span_scope: ExitStack
    ) -> OccurredAt | None:
        # AOP seam: one span for the whole reconcile call, opened lazily the
        # first time this call is about to actually fire a due schedule. An
        # idle wake-up -- nothing pending, or the nearest schedule is not due
        # yet -- returns without ever opening a span, so a background poll
        # that finds nothing to do costs no trace-retention budget. Once a
        # fire is due, the span stays open for the rest of this call (a call
        # can fire more than one schedule in its while-loop), so a
        # non-crashing skip or a reconcile-time exception can still be
        # correlated to the exact attempt that produced it.
        reconcile_span: Span | None = None
        while True:
            # Schedules are current state; firing one reads the whole state.
            state = await self._runtime.current(context_id)
            pending = _pending_schedules(state)
            now = self._runtime.command_time()
            nearest = pending[0] if pending else None
            if nearest is None or nearest.due_at > now:
                idle_due = (
                    None
                    if self._idle_maintenance is None
                    else await self._idle_maintenance(
                        context_id, OccurredAt(self._clock())
                    )
                )
                return min(
                    (
                        due
                        for due in (idle_due, nearest.due_at if nearest else None)
                        if due is not None
                    ),
                    default=None,
                )
            if reconcile_span is None:
                reconcile_span = span_scope.enter_context(
                    get_tracer().start_as_current_span(
                        "schedule.reconcile",
                        attributes={"schedule.context_id": str(context_id)},
                    )
                )
            await self._fire(
                context_id, await self._runtime.snapshot(context_id), nearest, now
            )
            advanced_state = await self._runtime.current(context_id)
            advanced = advanced_state.schedules.require(nearest.schedule_id)
            if advanced.phase is SchedulePhase.PENDING:
                summary = (
                    "schedule executor owner did not terminalize due schedule; "
                    f"schedule_id={nearest.schedule_id!r} "
                    f"purpose={nearest.purpose.value!r}"
                )
                self._publish_diagnostic(summary=summary, span=reconcile_span)
                raise ValueError(summary)

    def _publish_diagnostic(self, *, summary: str, span: Span) -> None:
        if self._diagnostic_sink is None:
            return
        self._diagnostic_sink.publish(
            RuntimeDiagnosticDraft(
                severity=RuntimeDiagnosticSeverity.ERROR,
                code=RuntimeDiagnosticCode.SCHEDULE_RECONCILE_FAILED,
                occurred_at=self._clock(),
                summary=summary,
                trace_id=_span_trace_id(span),
            )
        )

    async def _fire(
        self,
        context_id: ContextId,
        state: ContextState,
        schedule: ScheduleRecord,
        fired_at: OccurredAt,
    ) -> None:
        command_id = _fire_command_id(schedule)
        if schedule.purpose is SchedulePurpose.EVENT_TIMER and self._missed(
            schedule, fired_at
        ):
            await self._runtime.submit(
                context_id,
                _missed_event_timer_command(state, schedule, command_id, fired_at),
                deadline=self._runtime.new_deadline(),
            )
            return
        if schedule.purpose is SchedulePurpose.EVENT_TIMER:
            await self._runtime.submit(
                context_id,
                _event_timer_command(state, schedule, command_id, fired_at),
                deadline=self._runtime.new_deadline(),
            )
            return
        if schedule.purpose is SchedulePurpose.WORK_DEADLINE:
            await self._runtime.submit(
                context_id,
                _work_deadline_command(schedule, command_id, fired_at),
                deadline=self._runtime.new_deadline(),
            )
            return
        if schedule.purpose is SchedulePurpose.SUSPEND_DEADLINE:
            await self._runtime.submit(
                context_id,
                Command(
                    command_id=command_id,
                    name=FIRE_SUSPEND_DEADLINE,
                    data=FireSuspendDeadline(
                        schedule_id=schedule.schedule_id,
                        fired_at=fired_at,
                        schedule_message_id=derive_message_id(command_id, 0),
                        reached_message_id=derive_message_id(command_id, 1),
                    ),
                ),
                deadline=self._runtime.new_deadline(),
            )
            return
        if schedule.purpose is SchedulePurpose.DELIVERY_RETRY:
            if not isinstance(schedule.target, DeliveryRetryTarget):
                raise ValueError(
                    "delivery retry schedule requires DeliveryRetryTarget; "
                    f"schedule_id={schedule.schedule_id!r}"
                )
            await self._deliveries.catch_up(context_id)
            return
        raise ValueError(
            "schedule executor received unsupported purpose; "
            f"schedule_id={schedule.schedule_id!r} purpose={schedule.purpose!r}"
        )

    def _missed(self, schedule: ScheduleRecord, now: OccurredAt) -> bool:
        return (
            schedule.due_at < self._started_at
            or float(now) - float(schedule.due_at) > MISSED_FIRING_GRACE_SECONDS
        )


def _span_trace_id(span: Span) -> str | None:
    trace_id = span.get_span_context().trace_id
    return format(trace_id, "032x") if trace_id else None


def _pending_schedules(state: ContextState) -> tuple[ScheduleRecord, ...]:
    return tuple(
        sorted(
            (
                schedule
                for schedule in state.schedules.schedules
                if schedule.phase is SchedulePhase.PENDING
            ),
            key=lambda schedule: (float(schedule.due_at), str(schedule.schedule_id)),
        )
    )


def _event_timer_command(
    state: ContextState,
    schedule: ScheduleRecord,
    command_id: CommandId,
    fired_at: OccurredAt,
) -> Command:
    target = schedule.target
    if not isinstance(target, EventTimerTarget):
        raise ValueError(
            "event timer schedule requires EventTimerTarget; "
            f"schedule_id={schedule.schedule_id!r}"
        )
    event = state.events.require(target.subscription_id)
    source = event.subscription.source
    if not isinstance(source, TimerEventSource):
        raise ValueError(
            "event timer schedule references a non-timer subscription; "
            f"schedule_id={schedule.schedule_id!r}"
        )
    next_ordinal = FireOrdinal(int(target.fire_ordinal) + 1)
    # The kernel decision refuses a next schedule id this predicate would have
    # allocated, so both sides must ask the same question of the same source.
    should_rearm = isinstance(source, RecurringTimerEventSource) and within_max_fires(
        source, next_ordinal
    )
    return Command(
        command_id=command_id,
        name=FIRE_EVENT_TIMER,
        data=FireEventTimer(
            schedule_id=schedule.schedule_id,
            fired_at=fired_at,
            schedule_message_id=derive_message_id(command_id, 0),
            event_message_id=derive_message_id(command_id, 1),
            next_schedule_message_id=(
                derive_message_id(command_id, 2) if should_rearm else None
            ),
        ),
    )


def _missed_event_timer_command(
    state: ContextState,
    schedule: ScheduleRecord,
    command_id: CommandId,
    observed_at: OccurredAt,
) -> Command:
    target = schedule.target
    if not isinstance(target, EventTimerTarget):
        raise ValueError(
            "event timer schedule requires EventTimerTarget; "
            f"schedule_id={schedule.schedule_id!r}"
        )
    source = state.events.require(target.subscription_id).subscription.source
    if not isinstance(source, TimerEventSource):
        raise ValueError(
            "event timer schedule references a non-timer subscription; "
            f"schedule_id={schedule.schedule_id!r}"
        )
    return Command(
        command_id=command_id,
        name=RECORD_MISSED_EVENT_TIMER,
        data=RecordMissedEventTimer(
            schedule_id=schedule.schedule_id,
            observed_at=observed_at,
            missed_message_id=derive_message_id(command_id, 0),
            schedule_message_id=derive_message_id(command_id, 1),
            next_schedule_message_id=(
                derive_message_id(command_id, 2)
                if missed_timer_resumes(source)
                else None
            ),
        ),
    )


def _work_deadline_command(
    schedule: ScheduleRecord,
    command_id: CommandId,
    fired_at: OccurredAt,
) -> Command:
    target = schedule.target
    if not isinstance(target, WorkDeadlineTarget):
        raise ValueError(
            "work deadline schedule requires WorkDeadlineTarget; "
            f"schedule_id={schedule.schedule_id!r}"
        )
    return Command(
        command_id=command_id,
        name=FIRE_WORK_DEADLINE,
        data=FireWorkDeadline(
            work_item_id=target.work_item_id,
            registration_id=target.registration_id,
            schedule_id=schedule.schedule_id,
            schedule_message_id=derive_message_id(command_id, 0),
            work_message_id=derive_message_id(command_id, 1),
            fired_at=fired_at,
        ),
    )


def _fire_command_id(schedule: ScheduleRecord) -> CommandId:
    return CommandId(derive_intent_digest("schedule-fire", str(schedule.schedule_id)))


__all__ = [
    "MISSED_FIRING_GRACE_SECONDS",
    "DeliveryScheduleCatchUp",
    "DurableScheduleExecutor",
    "ScheduleRuntime",
]
