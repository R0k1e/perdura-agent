"""Behavior contract for purpose-specific durable schedule execution."""

from __future__ import annotations

from collections.abc import Generator

import pytest
from helpers.actor_deadline import actor_test_deadline
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
    InMemorySpanExporter,
)
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.plugin.events import (
    FIRE_EVENT_TIMER,
    EventSubscription,
    EventSubscriptionOrigin,
    FireOrdinal,
    MsgActionSpec,
    SubscriptionId,
    TimerEverySource,
)
from perdura.abi.runtime_diagnostics import (
    RuntimeDiagnosticCode,
    RuntimeDiagnosticDraft,
    RuntimeDiagnosticSeverity,
)
from perdura.abi.tool.availability import AgentRole
from perdura.app.schedule_executor import (
    MISSED_FIRING_GRACE_SECONDS,
    DurableScheduleExecutor,
)
from perdura.kernel.context.events.commands import RECORD_MISSED_EVENT_TIMER
from perdura.kernel.context.events.models import EventState
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.scheduling.models import (
    DeliveryRetryTarget,
    EventTimerTarget,
    ScheduleCancelReason,
    SchedulePhase,
    SchedulePurpose,
    ScheduleRecord,
    ScheduleState,
    WorkDeadlineTarget,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.commands import FIRE_WORK_DEADLINE
from perdura.kernel.execution.models import (
    AttemptOrdinal,
)
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.primitive.identities import (
    ContextId,
    DeliveryId,
    LogPosition,
    MessageId,
    OccurredAt,
    ScheduleId,
    WorkItemId,
)


class _Runtime:
    def __init__(self, state: ContextState, now: OccurredAt) -> None:
        self.state = state
        self.now = now
        self.commands: list[Command] = []

    async def current(self, context_id: ContextId) -> ContextState:
        return (await self.snapshot(context_id)).current_view()

    async def snapshot(self, context_id: ContextId) -> ContextState:
        del context_id
        return self.state

    def command_time(self) -> OccurredAt:
        return self.now

    def new_deadline(self) -> LocalDeadline:
        return actor_test_deadline()

    async def submit(
        self,
        context_id: ContextId,
        command: Command,
        *,
        deadline: LocalDeadline,
    ) -> AppendReceipt:
        del context_id
        self.commands.append(command)
        schedule_id = ScheduleId(command.data.schedule_id)
        schedules = ScheduleState(
            schedules=tuple(
                schedule.model_copy(
                    update={"phase": SchedulePhase.FIRED, "fired_at": self.now}
                )
                if schedule.schedule_id == schedule_id
                else schedule
                for schedule in self.state.schedules.schedules
            )
        )
        self.state = self.state.model_copy(update={"schedules": schedules})
        return AppendReceipt(
            first_position=LogPosition(len(self.commands)),
            last_position=LogPosition(len(self.commands)),
            message_ids=(MessageId(f"message-{len(self.commands)}"),),
        )


class _StuckRuntime(_Runtime):
    """Reproduces the existing "owner did not terminalize" raise condition.

    `submit` accepts the fire Command like the owning domain reducer would,
    but -- mirroring a Command that failed to terminalize the schedule, the
    actual bug shape `schedule_executor.py`'s existing `ValueError` guards
    against -- never advances the schedule's phase off `PENDING`.
    """

    async def submit(
        self,
        context_id: ContextId,
        command: Command,
        *,
        deadline: LocalDeadline,
    ) -> AppendReceipt:
        del context_id
        self.commands.append(command)
        return AppendReceipt(
            first_position=LogPosition(len(self.commands)),
            last_position=LogPosition(len(self.commands)),
            message_ids=(MessageId(f"message-{len(self.commands)}"),),
        )


class _RecordingDiagnosticSink:
    def __init__(self) -> None:
        self.published: list[RuntimeDiagnosticDraft] = []

    def publish(self, diagnostic: RuntimeDiagnosticDraft) -> None:
        self.published.append(diagnostic)


class _Deliveries:
    def __init__(self, runtime: _Runtime) -> None:
        self._runtime = runtime
        self.contexts: list[ContextId] = []

    async def catch_up(self, context_id: ContextId) -> None:
        self.contexts.append(context_id)
        schedules = ScheduleState(
            schedules=tuple(
                schedule.model_copy(
                    update={
                        "phase": SchedulePhase.FIRED,
                        "fired_at": self._runtime.now,
                    }
                )
                if schedule.purpose is SchedulePurpose.DELIVERY_RETRY
                else schedule
                for schedule in self._runtime.state.schedules.schedules
            )
        )
        self._runtime.state = self._runtime.state.model_copy(
            update={"schedules": schedules}
        )


def _schedule(purpose: SchedulePurpose, *, due_at: float = 5.0) -> ScheduleRecord:
    if purpose is SchedulePurpose.EVENT_TIMER:
        target = EventTimerTarget(
            subscription_id=SubscriptionId("subscription-1"),
            fire_ordinal=FireOrdinal(1),
        )
    elif purpose is SchedulePurpose.DELIVERY_RETRY:
        target = DeliveryRetryTarget(
            delivery_id=DeliveryId("delivery-1"),
            next_attempt=AttemptOrdinal(2),
        )
    else:
        target = WorkDeadlineTarget(
            registration_id=MessageId("registration-1"),
            work_item_id=WorkItemId("work-1"),
        )
    return ScheduleRecord(
        schedule_id=ScheduleId(f"schedule-{purpose.value}"),
        purpose=purpose,
        due_at=OccurredAt(due_at),
        target=target,
    )


_CONTEXT_ID = ContextId("context-1")


def _state(*schedules: ScheduleRecord) -> ContextState:
    subscription = EventSubscription(
        filesystem_source=None,
        origin=EventSubscriptionOrigin.AGENT,
        subscription_id=SubscriptionId("subscription-1"),
        owner_context_id=_CONTEXT_ID,
        source=TimerEverySource(seconds=5.0, max_fires=2),
        action=MsgActionSpec(text="wake"),
    )
    return ContextState(
        record=ContextRecord(
            context_id=_CONTEXT_ID,
            parent_context_id=None,
            layer=AgentRole.PERSONAL,
            title="Context",
            goal="",
        ),
        schedules=ScheduleState(schedules=schedules),
        events=EventState().register(subscription, MessageId("registered")),
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("purpose", "command_name"),
    (
        (SchedulePurpose.EVENT_TIMER, FIRE_EVENT_TIMER),
        (SchedulePurpose.WORK_DEADLINE, FIRE_WORK_DEADLINE),
    ),
)
async def test_due_schedule_submits_its_owning_typed_command(
    purpose: SchedulePurpose,
    command_name: str,
) -> None:
    # The executor starts before the schedule comes due and finds it on time.
    runtime = _Runtime(_state(_schedule(purpose)), OccurredAt(1.0))
    deliveries = _Deliveries(runtime)
    executor = DurableScheduleExecutor(runtime=runtime, deliveries=deliveries)
    runtime.now = OccurredAt(10.0)

    assert await executor.reconcile(_CONTEXT_ID) is None

    assert [command.name for command in runtime.commands] == [command_name]
    assert runtime.commands[0].data.schedule_id == ScheduleId(
        f"schedule-{purpose.value}"
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("started_at", "found_at"),
    ((1.0, 5.0 + MISSED_FIRING_GRACE_SECONDS + 1.0), (10.0, 10.0)),
    ids=("found-after-a-sleep", "due-before-the-host-started"),
)
async def test_a_missed_timer_is_recorded_instead_of_fired(
    started_at: float, found_at: float
) -> None:
    runtime = _Runtime(
        _state(_schedule(SchedulePurpose.EVENT_TIMER)), OccurredAt(started_at)
    )
    executor = DurableScheduleExecutor(runtime=runtime, deliveries=_Deliveries(runtime))
    runtime.now = OccurredAt(found_at)

    await executor.reconcile(_CONTEXT_ID)

    assert [command.name for command in runtime.commands] == [RECORD_MISSED_EVENT_TIMER]
    assert runtime.commands[0].data.observed_at == OccurredAt(found_at)


@pytest.mark.anyio
async def test_delivery_retry_is_delegated_to_delivery_executor() -> None:
    runtime = _Runtime(
        _state(_schedule(SchedulePurpose.DELIVERY_RETRY)),
        OccurredAt(10.0),
    )
    deliveries = _Deliveries(runtime)

    await DurableScheduleExecutor(
        runtime=runtime,
        deliveries=deliveries,
    ).reconcile(_CONTEXT_ID)

    assert deliveries.contexts == [_CONTEXT_ID]
    assert runtime.commands == []


@pytest.mark.anyio
async def test_restart_fires_overdue_once_and_duplicate_notification_is_noop() -> None:
    runtime = _Runtime(
        _state(_schedule(SchedulePurpose.WORK_DEADLINE, due_at=1.0)),
        OccurredAt(20.0),
    )
    executor = DurableScheduleExecutor(runtime=runtime, deliveries=_Deliveries(runtime))

    await executor.reconcile(_CONTEXT_ID)
    command_id = runtime.commands[0].command_id
    await executor.reconcile(_CONTEXT_ID)

    assert len(runtime.commands) == 1
    assert runtime.commands[0].command_id == command_id


@pytest.mark.anyio
async def test_cancelled_schedule_is_ignored_and_nearest_pending_due_is_returned() -> (
    None
):
    cancelled = _schedule(SchedulePurpose.EVENT_TIMER).model_copy(
        update={
            "phase": SchedulePhase.CANCELLED,
            "cancel_reason": ScheduleCancelReason.REQUESTED,
        }
    )
    future = _schedule(SchedulePurpose.WORK_DEADLINE, due_at=30.0)
    runtime = _Runtime(_state(cancelled, future), OccurredAt(10.0))

    due_at = await DurableScheduleExecutor(
        runtime=runtime,
        deliveries=_Deliveries(runtime),
    ).reconcile(_CONTEXT_ID)

    assert due_at == OccurredAt(30.0)
    assert runtime.commands == []


@pytest.mark.anyio
async def test_reconcile_failure_publishes_dedicated_diagnostic_before_raising(
    recorded_schedule_spans: InMemorySpanExporter,
) -> None:
    """SCHEDULE-OBSERVE-SCENARIO-001: a reconcile call reproducing the
    existing "owner did not terminalize" raise condition publishes exactly
    one RuntimeDiagnosticRecord with the dedicated code, ERROR severity, and
    a trace_id matching the reconcile span that was open at the raise --
    before the exception propagates unchanged."""
    runtime = _StuckRuntime(
        _state(_schedule(SchedulePurpose.EVENT_TIMER)), OccurredAt(10.0)
    )
    sink = _RecordingDiagnosticSink()
    executor = DurableScheduleExecutor(
        runtime=runtime,
        deliveries=_Deliveries(runtime),
        diagnostic_sink=sink,
    )

    with pytest.raises(ValueError):
        await executor.reconcile(_CONTEXT_ID)

    assert len(sink.published) == 1
    published = sink.published[0]
    assert published.code is RuntimeDiagnosticCode.SCHEDULE_RECONCILE_FAILED
    assert published.severity is RuntimeDiagnosticSeverity.ERROR
    assert published.context_id is None
    assert published.run_id is None
    assert published.step_id is None
    assert published.trace_id is not None

    reconcile_span = next(
        span
        for span in recorded_schedule_spans.get_finished_spans()
        if span.name == "schedule.reconcile"
    )
    assert published.trace_id == format(reconcile_span.context.trace_id, "032x")


@pytest.mark.anyio
async def test_reconcile_without_a_diagnostic_sink_still_raises() -> None:
    """Today's behavior, preserved: a reconcile failure raises unchanged when
    no diagnostic sink is configured (proves the gap this plan closes was not
    filled by some other mechanism)."""
    runtime = _StuckRuntime(
        _state(_schedule(SchedulePurpose.EVENT_TIMER)), OccurredAt(10.0)
    )
    executor = DurableScheduleExecutor(runtime=runtime, deliveries=_Deliveries(runtime))

    with pytest.raises(ValueError):
        await executor.reconcile(_CONTEXT_ID)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("purpose", "command_name"),
    (
        (SchedulePurpose.EVENT_TIMER, FIRE_EVENT_TIMER),
        (SchedulePurpose.WORK_DEADLINE, FIRE_WORK_DEADLINE),
    ),
)
async def test_successful_reconcile_publishes_no_diagnostic(
    purpose: SchedulePurpose,
    command_name: str,
) -> None:
    """SCHEDULE-OBSERVE-SCENARIO-002 (no-regression half): an ordinary
    reconcile call that fires a due schedule and returns normally publishes
    no diagnostic."""
    del command_name
    runtime = _Runtime(_state(_schedule(purpose)), OccurredAt(10.0))
    sink = _RecordingDiagnosticSink()
    executor = DurableScheduleExecutor(
        runtime=runtime,
        deliveries=_Deliveries(runtime),
        diagnostic_sink=sink,
    )

    assert await executor.reconcile(_CONTEXT_ID) is None

    assert sink.published == []


@pytest.mark.anyio
async def test_delivery_retry_reconcile_publishes_no_diagnostic() -> None:
    runtime = _Runtime(
        _state(_schedule(SchedulePurpose.DELIVERY_RETRY)),
        OccurredAt(10.0),
    )
    sink = _RecordingDiagnosticSink()

    await DurableScheduleExecutor(
        runtime=runtime,
        deliveries=_Deliveries(runtime),
        diagnostic_sink=sink,
    ).reconcile(_CONTEXT_ID)

    assert sink.published == []


@pytest.mark.anyio
async def test_no_due_schedule_reconcile_publishes_no_diagnostic(
    recorded_schedule_spans: InMemorySpanExporter,
) -> None:
    future = _schedule(SchedulePurpose.WORK_DEADLINE, due_at=30.0)
    runtime = _Runtime(_state(future), OccurredAt(10.0))
    sink = _RecordingDiagnosticSink()

    due_at = await DurableScheduleExecutor(
        runtime=runtime,
        deliveries=_Deliveries(runtime),
        diagnostic_sink=sink,
    ).reconcile(_CONTEXT_ID)

    assert due_at == OccurredAt(30.0)
    assert sink.published == []
    assert recorded_schedule_spans.get_finished_spans() == ()


@pytest.fixture()
def recorded_schedule_spans(
    monkeypatch: pytest.MonkeyPatch,
) -> Generator[InMemorySpanExporter]:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracer = provider.get_tracer("perdura")
    monkeypatch.setattr(
        "perdura.app.schedule_executor.get_tracer",
        lambda: tracer,
    )
    yield exporter
    provider.shutdown()
