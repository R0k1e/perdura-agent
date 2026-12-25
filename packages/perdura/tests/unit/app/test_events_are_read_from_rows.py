"""What a Context waits for, and what fired, is asked of its rows and facts."""

from pathlib import Path
from typing import Any, cast

import pytest
from helpers.context_store import CONTEXT, ContextStore, open_context_store
from helpers.event_rows import EVENT_COMMANDS, register
from helpers.file_watch_authority import prepared_host_watch_source
from helpers.stored_context import StoredContext
from perdura.abi.plugin.events import (
    EventFunctionAction,
    EventSubscriptionStatus,
    FileEventSource,
    RuntimeEventSourceSpec,
    SubscriptionHoldReason,
    SubscriptionId,
    TimerEverySource,
    WebhookEventSource,
    WorkItemEventSource,
)
from perdura.app.application_boundary import MutationCallContext
from perdura.app.event_use_cases import EventUseCases
from perdura.app.schedule_executor import DurableScheduleExecutor
from perdura.contracts.public.events.views import (
    EventCodeExecutionView,
    EventWakeExecutionView,
)
from perdura.kernel.context.events.firing_rows import hold_subscription
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import WorkItemId
from returns.pipeline import is_successful

_WATCH = SubscriptionId("watch")
_CALL = cast("Any", None)
_ACTION = EventFunctionAction(name="react", code="async def react(event):\n    pass\n")


def _place(source: RuntimeEventSourceSpec, directory: Path) -> dict[str, object]:
    """Where a file source watches; no other source has a place."""

    if not isinstance(source, FileEventSource):
        return {}
    return {"filesystem_source": prepared_host_watch_source(directory)}


async def _watching(tmp_path: Path) -> ContextStore:
    store = await open_context_store(tmp_path / "domain.db")
    await register(store, "watch", TimerEverySource(seconds=10), at=100.0)
    return store


async def test_a_due_timer_fires_once_and_shows_what_it_did(tmp_path: Path) -> None:
    store = await _watching(tmp_path)
    runtime = StoredContext(store, commands=EVENT_COMMANDS, time=105.0)
    clock = DurableScheduleExecutor(
        runtime=runtime,
        clock=lambda: runtime.time,
    )
    assert await clock.reconcile(CONTEXT) == 110.0
    runtime.time = 111.0
    assert await clock.reconcile(CONTEXT) == 120.0

    events = EventUseCases(runtime, public_base_url="http://localhost")
    (listed,) = (await events.list_events(_CALL, CONTEXT)).unwrap()
    assert (listed.fire_count, listed.registered_at, listed.next_fire_at) == (
        1,
        100.0,
        120.0,
    )
    (fired,) = (await events.list_event_activity(_CALL, CONTEXT)).unwrap()
    assert fired.event_id == _WATCH
    assert fired.occurrence.kind.value == "timer"
    planned = (
        await events.list_event_schedule(_CALL, CONTEXT, since=0.0, until=141.0)
    ).unwrap()
    assert [item.scheduled_at for item in planned] == [120.0, 130.0, 140.0]
    absent = await events.list_event_activity(_CALL, CONTEXT, event_id="nothing")
    assert not is_successful(absent)
    await store.log.close()


@pytest.mark.parametrize("held", (True, False))
async def test_only_a_paused_timer_resumes_from_its_next_time(
    tmp_path: Path, held: bool
) -> None:
    store = await _watching(tmp_path)
    if held:
        await store.step(
            lambda tx: hold_subscription(
                tx, _WATCH, reason=next(iter(SubscriptionHoldReason))
            )
        )
    events = EventUseCases(
        StoredContext(store, commands=EVENT_COMMANDS, time=125.0),
        public_base_url="http://localhost",
    )
    call = MutationCallContext.model_construct(
        call=_CALL, idempotency_key=IdempotencyKey("resume-1")
    )
    resumed = await events.resume_event(call, CONTEXT, _WATCH)
    assert is_successful(resumed) is held
    if held:
        assert resumed.unwrap().status is EventSubscriptionStatus.ACTIVE
    (listed,) = (await events.list_events(_CALL, CONTEXT)).unwrap()
    assert listed.next_fire_at == (130.0 if held else 110.0)
    cancelled = await events.cancel_event(call, CONTEXT, _WATCH)
    assert is_successful(cancelled)
    (listed,) = (await events.list_events(_CALL, CONTEXT)).unwrap()
    assert (listed.status, listed.next_fire_at) == (
        EventSubscriptionStatus.CANCELLED,
        None,
    )
    await store.log.close()


@pytest.mark.parametrize(
    "source",
    (
        TimerEverySource(seconds=10),
        WebhookEventSource(endpoint_id="hook"),
        FileEventSource(paths=("*.txt",)),
        WorkItemEventSource(work_item_id=WorkItemId("work-1")),
    ),
    ids=lambda source: source.kind.value,
)
async def test_the_same_request_to_resume_answers_the_same_twice(
    tmp_path: Path, source: RuntimeEventSourceSpec
) -> None:
    store = await open_context_store(tmp_path / "domain.db")
    await register(store, "watch", source, at=100.0, **_place(source, tmp_path))
    await store.step(
        lambda tx: hold_subscription(
            tx, _WATCH, reason=SubscriptionHoldReason.CONSECUTIVE_FAILURES
        )
    )
    events = EventUseCases(
        StoredContext(store, commands=EVENT_COMMANDS, time=125.0), public_base_url=""
    )
    call = MutationCallContext.model_construct(
        call=_CALL, idempotency_key=IdempotencyKey("resume-1")
    )
    first = (await events.resume_event(call, CONTEXT, _WATCH)).unwrap()
    assert first.status is EventSubscriptionStatus.ACTIVE
    assert (await events.resume_event(call, CONTEXT, _WATCH)).unwrap() == first
    await store.log.close()


async def test_a_firing_wakes_its_owner_or_runs_its_code(tmp_path: Path) -> None:
    """Code that has not been submitted yet has no phase and no outcome."""

    store = await open_context_store(tmp_path / "domain.db")
    once = TimerEverySource(seconds=5.0, max_fires=1)
    await register(store, "wakes", once)
    await register(store, "runs", once, action=_ACTION)
    context = StoredContext(store, commands=EVENT_COMMANDS, time=12.0)
    clock = DurableScheduleExecutor(runtime=context)
    context.time = 16.0
    assert await clock.reconcile(CONTEXT) is None

    events = EventUseCases(context, public_base_url="")
    listed = (await events.list_events(_CALL, CONTEXT)).unwrap()
    assert {(item.status, item.fire_count) for item in listed} == {
        (EventSubscriptionStatus.EXHAUSTED, 1)
    }
    activity = (await events.list_event_activity(_CALL, CONTEXT)).unwrap()
    fired = {item.event_id: item for item in activity}
    assert set(fired) == {"wakes", "runs"}
    woken, running = fired["wakes"].execution, fired["runs"].execution
    assert isinstance(woken, EventWakeExecutionView)
    assert woken.owner_context_id == CONTEXT
    assert isinstance(running, EventCodeExecutionView)
    assert running.phase is None
    assert {item.outcome for item in activity} == {None}
    await store.log.close()
