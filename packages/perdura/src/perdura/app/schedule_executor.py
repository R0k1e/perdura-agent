"""Fire the timers of a Context at their times."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Set
from contextlib import ExitStack, suppress
from functools import partial
from time import time as wall_clock_time
from typing import Protocol

from opentelemetry import trace
from opentelemetry.trace import Span, Tracer
from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.observability import ContextOwnerFailure
from perdura.abi.plugin.events import (
    FIRE_EVENT_TIMER,
    FireEventTimer,
    SubscriptionId,
)
from perdura.abi.runtime_diagnostics import (
    RuntimeDiagnosticCode,
    RuntimeDiagnosticDraft,
    RuntimeDiagnosticSeverity,
)
from perdura.app.context_actor_access import ContextRuntimeUnavailableError
from perdura.app.event_pause import tell_damage
from perdura.app.refused_inputs import RefusedInputKind, RefusedInputs
from perdura.kernel.context.code_run_state import code_run_id_of
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.events.commands import (
    RECORD_MISSED_EVENT_TIMER,
    RecordMissedEventTimer,
)
from perdura.kernel.context.events.firing_rows import event_source
from perdura.kernel.context.events.models import EventSubscriptionRecord
from perdura.kernel.context.events.subscription_reads import (
    sound_subscriptions,
    stopped_by_damage,
)
from perdura.kernel.context.reads import ContextReads, ContextRows, StandingQuestion
from perdura.kernel.context.rows import CODE_RUN_RECORD
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import (
    derive_intent_digest,
    derive_message_id,
)
from perdura.kernel.messaging.message_log import AppendReceipt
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


class ScheduleRuntime(ContextReads, Protocol):
    def new_deadline(self) -> LocalDeadline: ...

    async def submit(
        self,
        context_id: ContextId,
        command: Command,
        *,
        deadline: LocalDeadline,
    ) -> AppendReceipt: ...

    def command_time(self) -> OccurredAt: ...


class RuntimeDiagnosticSink(Protocol):
    """Structural match for `perdura.infra.telemetry.runtime_diagnostics
    .RuntimeDiagnosticSink`: `perdura.app` cannot import that infra module, so
    this Protocol -- like `ScheduleRuntime`/`DeliveryScheduleCatchUp` above --
    names the port shape locally instead."""

    def publish(self, diagnostic: RuntimeDiagnosticDraft) -> None: ...


class DurableScheduleExecutor:
    """Fire every timer whose time has come, or tell that it was missed."""

    def __init__(
        self,
        *,
        runtime: ScheduleRuntime,
        diagnostic_sink: RuntimeDiagnosticSink | None = None,
        clock: Callable[[], float] = wall_clock_time,
        idle_maintenance: Callable[
            [ContextId, OccurredAt], Awaitable[OccurredAt | None]
        ]
        | None = None,
        refused_inputs: RefusedInputs | None = None,
    ) -> None:
        self._runtime = runtime
        self._diagnostic_sink = diagnostic_sink
        self._clock = clock
        self._idle_maintenance = idle_maintenance
        # Anything due before this instant came due while the Host was stopped.
        self._started_at = runtime.command_time()
        self._refused_inputs = refused_inputs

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
        fired: CommandId | None = None
        told: set[CommandId] = set()
        while True:
            nearest, damaged = await self._runtime.read(context_id, _timers)
            untold = (
                await self._runtime.read(
                    context_id,
                    partial(_untold_damage, at=self._runtime.command_time(), told=told),
                )
                if damaged
                else None
            )
            if untold is not None:
                told.add(untold.command_id)
                # The change that refuses it brings the next look.
                with suppress(ContextCommandRefused):
                    await self._runtime.submit(
                        context_id, untold, deadline=self._runtime.new_deadline()
                    )
                continue
            now = self._runtime.command_time()
            if nearest is None or nearest[0] > now:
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
                        for due in (idle_due, nearest[0] if nearest else None)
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
            due, record = nearest
            command = self._command(due, record, now)
            if command.command_id == fired:
                summary = (
                    "a due timer still waits for the time that was just fired; "
                    f"subscription_id={record.subscription.subscription_id!r} "
                    f"due_at={due!r}"
                )
                self._publish_diagnostic(summary=summary, span=reconcile_span)
                raise ValueError(summary)
            try:
                await self._runtime.submit(
                    context_id, command, deadline=self._runtime.new_deadline()
                )
            except ContextRuntimeUnavailableError as error:
                if (
                    error.context_id == context_id
                    and error.failure is not ContextOwnerFailure.RECORDS_INVALID
                ):
                    raise
                # It stays due, and is asked again when the Context next changes.
                if self._refused_inputs is not None:
                    self._refused_inputs.refused(
                        context_id,
                        RefusedInputKind.TIMER,
                        "A due timer did not fire.",
                        error,
                    )
                return None
            fired = command.command_id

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

    def _command(
        self, due: OccurredAt, record: EventSubscriptionRecord, now: OccurredAt
    ) -> Command:
        """Fire this time, or record that it passed with nobody to fire it."""

        # The time is part of the identity: a missed time and the one after it
        # are the same occurrence of the subscription.
        command_id = CommandId(
            derive_intent_digest("schedule-fire", record.schedule_id, repr(float(due)))
        )
        if due < self._started_at or now - due > MISSED_FIRING_GRACE_SECONDS:
            return Command(
                command_id=command_id,
                name=RECORD_MISSED_EVENT_TIMER,
                data=RecordMissedEventTimer(
                    schedule_id=record.schedule_id,
                    observed_at=now,
                    missed_message_id=derive_message_id(command_id, 0),
                ),
            )
        return Command(
            command_id=command_id,
            name=FIRE_EVENT_TIMER,
            data=FireEventTimer(
                schedule_id=record.schedule_id,
                fired_at=now,
                event_message_id=derive_message_id(command_id, 0),
            ),
        )


def _span_trace_id(span: Span) -> str | None:
    trace_id = span.get_span_context().trace_id
    return format(trace_id, "032x") if trace_id else None


@StandingQuestion
def _timers(
    rows: ContextRows,
) -> tuple[tuple[OccurredAt, EventSubscriptionRecord] | None, bool]:
    """The timer that fires next, and whether damage stopped a subscription.

    Of two timers at one time it is always the same one. A subscription that is
    stored damaged is told of here, where every live one is read.
    """

    waiting = [
        (due, record)
        for record in sound_subscriptions(rows)
        if (due := record.waits_until) is not None
    ]
    nearest = min(
        waiting, key=lambda timer: (timer[0], timer[1].schedule_id), default=None
    )
    return nearest, bool(stopped_by_damage(rows))


def _untold_damage(
    rows: ContextRows, *, at: OccurredAt, told: Set[CommandId]
) -> Command | None:
    """What tells of the next damaged subscription its Agent has not heard of.

    One that is asked for in `told` is not asked for again, refused or not. A
    paused Context hears of it when it is resumed.
    """

    if rows.context.paused or rows.context.lifecycle is not ContextLifecycle.OPEN:
        return None
    for damage in stopped_by_damage(rows):
        command = tell_damage(
            rows,
            SubscriptionId(damage.key),
            None,
            damage,
            at=at,
            source=event_source(),
            episode=str(damage),
        )
        if (
            command.command_id not in told
            and rows.number(CODE_RUN_RECORD, str(code_run_id_of(command.command_id)))
            is None
        ):
            return command
    return None


__all__ = [
    "MISSED_FIRING_GRACE_SECONDS",
    "DurableScheduleExecutor",
    "ScheduleRuntime",
]
