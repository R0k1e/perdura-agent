"""A due schedule runs through the Command of its owner, once, or is told missed."""

from __future__ import annotations

from collections.abc import Generator
from pathlib import Path
from typing import cast

import pytest
from helpers.context_store import CONTEXT, ContextStore, open_context_store
from helpers.event_rows import EVENT_COMMANDS, register
from helpers.stored_context import StoredContext
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
    InMemorySpanExporter,
)
from perdura.abi.plugin.events import FIRE_EVENT_TIMER, TimerEverySource
from perdura.abi.runtime_diagnostics import (
    RuntimeDiagnosticCode,
    RuntimeDiagnosticDraft,
    RuntimeDiagnosticSeverity,
)
from perdura.app.schedule_executor import (
    MISSED_FIRING_GRACE_SECONDS,
    DurableScheduleExecutor,
)
from perdura.kernel.context.events.commands import RECORD_MISSED_EVENT_TIMER
from perdura.kernel.context.scheduling.models import (
    DeliveryRetryTarget,
    ScheduleCancelReason,
    SchedulePhase,
    SchedulePurpose,
    ScheduleRecord,
)
from perdura.kernel.execution.models import AttemptOrdinal
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.primitive.identities import (
    ContextId,
    DeliveryId,
    LogPosition,
    MessageId,
    OccurredAt,
    ScheduleId,
)
from pydantic import BaseModel


class _StuckContext(StoredContext):
    """A Context whose Command leaves the due schedule waiting."""

    async def submit(self, *sent: object, **_deadline: object) -> AppendReceipt:
        self.submitted.append(cast("Command", sent[-1]))
        return AppendReceipt(
            first_position=LogPosition(1),
            last_position=LogPosition(1),
            message_ids=(MessageId("message-1"),),
        )


class _RecordingDiagnosticSink:
    def __init__(self) -> None:
        self.published: list[RuntimeDiagnosticDraft] = []

    def publish(self, diagnostic: RuntimeDiagnosticDraft) -> None:
        self.published.append(diagnostic)


class _Deliveries:
    """Sends again what waited, and so uses up its schedule."""

    def __init__(self, store: ContextStore) -> None:
        self._store = store
        self.contexts: list[ContextId] = []

    async def catch_up(self, context_id: ContextId) -> None:
        self.contexts.append(context_id)
        await self._store.step(
            lambda tx: tx.put(
                _RETRY.model_copy(
                    update={"phase": SchedulePhase.FIRED, "fired_at": OccurredAt(10.0)}
                )
            )
        )


_RETRY = ScheduleRecord(
    schedule_id=ScheduleId("retry"),
    purpose=SchedulePurpose.DELIVERY_RETRY,
    due_at=OccurredAt(5.0),
    target=DeliveryRetryTarget(
        delivery_id=DeliveryId("delivery-1"), next_attempt=AttemptOrdinal(2)
    ),
)


async def _waiting(tmp_path: Path, *rows: BaseModel, timer_at: float | None = None):
    """A Context with these rows and, if asked, a timer first due then."""

    store = await open_context_store(tmp_path / "domain.db", *rows)
    if timer_at is not None:
        await register(
            store, "timer", TimerEverySource(seconds=5.0, max_fires=2), at=timer_at - 5
        )
    return store


async def test_a_due_timer_fires_once_and_waits_for_its_next_time(
    tmp_path: Path,
) -> None:
    # The executor starts before the timer comes due and finds it on time.
    store = await _waiting(tmp_path, timer_at=5.0)
    context = StoredContext(store, commands=EVENT_COMMANDS, time=1.0)
    sink = _RecordingDiagnosticSink()
    executor = DurableScheduleExecutor(
        runtime=context, deliveries=_Deliveries(store), diagnostic_sink=sink
    )
    context.time = 7.0

    assert await executor.reconcile(CONTEXT) == OccurredAt(10.0)

    assert [command.name for command in context.submitted] == [FIRE_EVENT_TIMER]
    assert sink.published == []
    await store.log.close()


@pytest.mark.parametrize(
    ("started_at", "found_at"),
    ((1.0, 5.0 + MISSED_FIRING_GRACE_SECONDS + 1.0), (10.0, 10.0)),
    ids=("found-after-a-sleep", "due-before-the-host-started"),
)
async def test_a_missed_timer_is_recorded_once_instead_of_fired(
    tmp_path: Path, started_at: float, found_at: float
) -> None:
    store = await _waiting(tmp_path, timer_at=5.0)
    context = StoredContext(store, commands=EVENT_COMMANDS, time=started_at)
    executor = DurableScheduleExecutor(runtime=context, deliveries=_Deliveries(store))
    context.time = found_at

    due = await executor.reconcile(CONTEXT)
    assert due is not None and due > found_at
    assert await executor.reconcile(CONTEXT) == due

    assert [command.name for command in context.submitted] == [
        RECORD_MISSED_EVENT_TIMER
    ]
    assert context.submitted[0].data.observed_at == OccurredAt(found_at)
    await store.log.close()


async def test_a_delivery_retry_is_left_to_the_delivery_executor(
    tmp_path: Path,
) -> None:
    store = await _waiting(tmp_path, _RETRY)
    context = StoredContext(store, time=10.0)
    deliveries = _Deliveries(store)
    sink = _RecordingDiagnosticSink()

    await DurableScheduleExecutor(
        runtime=context, deliveries=deliveries, diagnostic_sink=sink
    ).reconcile(CONTEXT)

    assert deliveries.contexts == [CONTEXT]
    assert context.submitted == []
    assert sink.published == []
    await store.log.close()


async def test_nothing_fires_before_the_nearest_time_that_is_still_waited_for(
    tmp_path: Path, recorded_schedule_spans: InMemorySpanExporter
) -> None:
    cancelled = _RETRY.model_copy(
        update={
            "phase": SchedulePhase.CANCELLED,
            "cancel_reason": ScheduleCancelReason.REQUESTED,
        }
    )
    store = await _waiting(tmp_path, cancelled, timer_at=30.0)
    context = StoredContext(store, commands=EVENT_COMMANDS, time=10.0)
    sink = _RecordingDiagnosticSink()

    due_at = await DurableScheduleExecutor(
        runtime=context, deliveries=_Deliveries(store), diagnostic_sink=sink
    ).reconcile(CONTEXT)

    assert due_at == OccurredAt(30.0)
    assert context.submitted == []
    assert sink.published == []
    assert recorded_schedule_spans.get_finished_spans() == ()
    await store.log.close()


async def test_a_schedule_its_command_left_waiting_is_reported_and_raised(
    tmp_path: Path, recorded_schedule_spans: InMemorySpanExporter
) -> None:
    """One diagnostic names the reconcile span that was open at the raise."""

    store = await _waiting(tmp_path, timer_at=5.0)
    sink = _RecordingDiagnosticSink()

    for reports in (sink, None):
        executor = DurableScheduleExecutor(
            runtime=_StuckContext(store, time=10.0),
            deliveries=_Deliveries(store),
            diagnostic_sink=reports,
        )
        with pytest.raises(ValueError, match="did not terminalize"):
            await executor.reconcile(CONTEXT)

    (published,) = sink.published
    assert published.code is RuntimeDiagnosticCode.SCHEDULE_RECONCILE_FAILED
    assert published.severity is RuntimeDiagnosticSeverity.ERROR
    assert published.context_id is None
    assert published.inference_id is None
    assert published.code_run_id is None
    first, _second = recorded_schedule_spans.get_finished_spans()
    assert first.name == "schedule.reconcile"
    assert published.trace_id == format(first.context.trace_id, "032x")
    await store.log.close()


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
