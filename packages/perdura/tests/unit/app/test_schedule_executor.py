"""A due schedule runs through the Command of its owner, once, or is told missed."""

from __future__ import annotations

import random
from collections.abc import Generator
from pathlib import Path
from typing import cast

import pytest
from helpers.context_store import CONTEXT, ContextStore, open_context_store
from helpers.damaged_rows import damaged_store_rows
from helpers.event_rows import (
    EVENT_COMMANDS,
    register,
    waiting_timers,
    whole_subscription,
)
from helpers.stored_context import StoredContext
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
    InMemorySpanExporter,
)
from perdura.abi.plugin.events import (
    CANCEL_EVENT_SUBSCRIPTION,
    FIRE_EVENT_TIMER,
    UPDATE_EVENT_SUBSCRIPTION,
    CancelEventSubscription,
    TimerAtSource,
    TimerEverySource,
    UpdateEventSubscription,
)
from perdura.abi.runtime_diagnostics import (
    RuntimeDiagnosticCode,
    RuntimeDiagnosticDraft,
    RuntimeDiagnosticSeverity,
)
from perdura.app.schedule_executor import (
    MISSED_FIRING_GRACE_SECONDS,
    DurableScheduleExecutor,
)
from perdura.kernel.context.code_run_commands import CODE_RUN_COMMANDS
from perdura.kernel.context.code_run_definitions import SUBMIT_CODE_RUN
from perdura.kernel.context.events.commands import RECORD_MISSED_EVENT_TIMER
from perdura.kernel.context.rows import SUBSCRIPTION
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.primitive.identities import (
    LogPosition,
    MessageId,
    OccurredAt,
)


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


async def _waiting(tmp_path: Path, *, timer_at: float) -> ContextStore:
    """A Context with a timer first due then."""

    store = await open_context_store(tmp_path / "domain.db")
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
    executor = DurableScheduleExecutor(runtime=context, diagnostic_sink=sink)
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
    executor = DurableScheduleExecutor(runtime=context)
    context.time = found_at

    due = await executor.reconcile(CONTEXT)
    assert due is not None and due > found_at
    assert await executor.reconcile(CONTEXT) == due

    assert [command.name for command in context.submitted] == [
        RECORD_MISSED_EVENT_TIMER
    ]
    assert context.submitted[0].data.observed_at == OccurredAt(found_at)
    await store.log.close()


async def test_a_timer_goes_on_after_a_missed_time(tmp_path: Path) -> None:
    """The time after a missed one is the same occurrence, and still fires."""

    store = await _waiting(tmp_path, timer_at=5.0)
    context = StoredContext(store, commands=EVENT_COMMANDS, time=8.0)
    executor = DurableScheduleExecutor(runtime=context)

    assert await executor.reconcile(CONTEXT) == OccurredAt(10.0)
    context.time = 10.0
    assert await executor.reconcile(CONTEXT) == OccurredAt(15.0)

    missed, fired = context.submitted
    assert (missed.name, fired.name) == (RECORD_MISSED_EVENT_TIMER, FIRE_EVENT_TIMER)
    assert missed.data.schedule_id == fired.data.schedule_id
    await store.log.close()


@pytest.mark.parametrize("seed", range(8))
async def test_each_time_of_an_interval_fires_or_is_told_missed_once(
    tmp_path: Path, seed: int
) -> None:
    """Through waits, sleeps and Host restarts, no time is lost or used twice."""

    chance = random.Random(seed)
    seconds = chance.choice((7.0, 12.0, 45.0))
    store = await open_context_store(tmp_path / "domain.db")
    timer = await register(store, "timer", TimerEverySource(seconds=seconds), at=0.0)
    context = StoredContext(store, commands=EVENT_COMMANDS, time=0.0)
    executor = DurableScheduleExecutor(runtime=context)
    for _ in range(40):
        context.time += chance.choice((0.0, 1.0, seconds, 30.0, 61.0, 5_000.0))
        if chance.random() < 0.25:
            executor = DurableScheduleExecutor(runtime=context)
        passed = int(context.time // seconds)
        assert await executor.reconcile(CONTEXT) == (passed + 1) * seconds
        record = await store.read(lambda rows: rows.get(SUBSCRIPTION, str(timer)))
        assert record is not None
        assert record.fire_count + record.missed_count == passed
    assert record.fire_count and record.missed_count
    await store.log.close()


async def test_a_replacement_that_can_never_fire_waits_for_nothing(
    tmp_path: Path,
) -> None:
    """A timer that fired and is replaced by a one-time one has used its firing."""

    store = await _waiting(tmp_path, timer_at=5.0)
    context = StoredContext(store, commands=EVENT_COMMANDS, time=1.0)
    executor = DurableScheduleExecutor(runtime=context)
    context.time = 5.0
    await executor.reconcile(CONTEXT)
    (timer,) = await store.read(waiting_timers)
    whole = await store.read(
        lambda rows: whole_subscription(rows, timer.subscription.subscription_id)
    )
    await store.run(
        EVENT_COMMANDS,
        UPDATE_EVENT_SUBSCRIPTION,
        UpdateEventSubscription(
            subscription=whole.model_copy(
                update={"source": TimerAtSource(fire_at=7.0)}
            ),
            event_message_id=MessageId("updated"),
            occurred_at=OccurredAt(6.0),
        ),
        command_id="update",
    )
    context.time = 8.0

    assert await executor.reconcile(CONTEXT) is None
    assert len(context.submitted) == 1
    await store.log.close()


async def test_a_damaged_subscription_is_told_once_and_stops_no_timer(
    tmp_path: Path,
) -> None:
    store = await open_context_store(tmp_path / "domain.db")
    for name in ("timer", "harmed", "also-harmed"):
        await register(store, name, TimerEverySource(seconds=5.0), at=0.0)
    commands = {**EVENT_COMMANDS, **CODE_RUN_COMMANDS}

    async def paused(value: bool) -> None:
        await store.step(
            lambda tx: tx.put(tx.context.model_copy(update={"paused": value}))
        )

    async def told(at: float) -> list[str]:
        """Which rows a Host started then names, after it looked twice."""

        context = StoredContext(store, commands=commands, time=1.0)
        executor = DurableScheduleExecutor(runtime=context)
        context.time = at
        for _look in range(2):
            await executor.reconcile(CONTEXT)
        named = [
            command.data.submission.unreadable.key
            for command in context.submitted
            if command.name == SUBMIT_CODE_RUN
        ]
        names = [command.name for command in context.submitted]
        assert names.count(FIRE_EVENT_TIMER) == 1
        return named

    with damaged_store_rows(
        tmp_path / "domain.db", SUBSCRIPTION.name, keys=("harmed", "also-harmed")
    ):
        # A paused Context runs no code; its Agent hears of it at the resume.
        await paused(True)
        assert await told(at=5.0) == []
        await paused(False)
        assert sorted(await told(at=10.0)) == ["also-harmed", "harmed"]
        assert await told(at=15.0) == []
    await store.log.close()


async def test_nothing_fires_before_the_nearest_time_that_is_still_waited_for(
    tmp_path: Path, recorded_schedule_spans: InMemorySpanExporter
) -> None:
    store = await _waiting(tmp_path, timer_at=30.0)
    # An earlier time, of a timer that was cancelled.
    ended = await register(store, "ended", TimerEverySource(seconds=5.0), at=0.0)
    await store.run(
        EVENT_COMMANDS,
        CANCEL_EVENT_SUBSCRIPTION,
        CancelEventSubscription(
            subscription_id=ended,
            event_message_id=MessageId("cancelled"),
            occurred_at=OccurredAt(1.0),
        ),
        command_id="cancel",
    )
    context = StoredContext(store, commands=EVENT_COMMANDS, time=10.0)
    sink = _RecordingDiagnosticSink()

    due_at = await DurableScheduleExecutor(
        runtime=context, diagnostic_sink=sink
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
            diagnostic_sink=reports,
        )
        with pytest.raises(ValueError, match="still waits"):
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
