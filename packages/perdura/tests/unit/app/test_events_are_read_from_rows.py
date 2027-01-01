"""What a Context waits for, and what fired, is asked of its rows and facts."""

from pathlib import Path
from typing import Any, Never, cast

import pytest
from helpers.context_store import CONTEXT, ContextStore, open_context_store
from helpers.event_rows import EVENT_COMMANDS, register
from helpers.file_watch_authority import prepared_host_watch_source
from helpers.rows_read import record_rows_read
from helpers.stored_context import StoredContext, all_files_heard
from perdura.abi.plugin.events import (
    RECORD_EXTERNAL_EVENT_FIRE,
    EventFunctionAction,
    EventSubscriptionStatus,
    FileEventSource,
    RecordExternalEventFire,
    RuntimeEventSourceSpec,
    SubscriptionHoldReason,
    SubscriptionId,
    TimerEverySource,
    WebhookEventSource,
    WebhookEventValue,
    WorkItemEventSource,
)
from perdura.app.application_boundary import MutationCallContext
from perdura.app.event_use_cases import EventUseCases
from perdura.app.schedule_executor import DurableScheduleExecutor
from perdura.contracts.public.events.views import (
    EventActivityView,
    EventCodeExecutionView,
    EventWakeExecutionView,
)
from perdura.kernel.context.events.firing_rows import hold_subscription
from perdura.kernel.context.events.source_failure import (
    RECORD_SOURCE_FAILURE,
    RecordSourceFailure,
    SourceHandling,
    SourceIdentity,
    SourceKind,
)
from perdura.kernel.context.events.subscription_reads import unavailable_file_events
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import MessageId, OccurredAt, WorkItemId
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

    events = EventUseCases(
        runtime, public_base_url="http://localhost", unheard_files=all_files_heard
    )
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
        unheard_files=all_files_heard,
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
        StoredContext(store, commands=EVENT_COMMANDS, time=125.0),
        public_base_url="",
        unheard_files=all_files_heard,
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

    events = EventUseCases(context, public_base_url="", unheard_files=all_files_heard)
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


async def test_a_long_past_costs_the_list_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The list reads the same rows, and no log entry, after one firing or many."""

    class RowsOnly(StoredContext):
        async def read_by_name(self, *asked: object, **page: object) -> Never:
            raise AssertionError(f"The list read the log; asked={asked!r}")

    store = await _watching(tmp_path)
    runtime = RowsOnly(store, commands=EVENT_COMMANDS, time=100.0)
    clock = DurableScheduleExecutor(runtime=runtime, clock=lambda: runtime.time)
    events = EventUseCases(runtime, public_base_url="", unheard_files=all_files_heard)
    seen = record_rows_read(monkeypatch)
    database = tmp_path / "domain.db"

    async def listed_after(firings: int) -> dict[str, int]:
        for _ in range(firings):
            runtime.time += 10.0
            await clock.reconcile(CONTEXT)
        seen.take(database)
        (event,) = (await events.list_events(_CALL, CONTEXT)).unwrap()
        assert (event.registered_at, event.last_fired_at) == (100.0, runtime.time)
        return seen.take(database)

    first = await listed_after(1)
    assert first
    assert await listed_after(200) == first
    await store.log.close()


async def test_the_activity_is_read_in_pages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A page reads itself, however much occurred, and the pages are the list."""

    store = await open_context_store(tmp_path / "domain.db")
    for name in ("watch", "other"):
        await register(store, name, TimerEverySource(seconds=10), at=100.0)
    hooks = {
        name: await register(store, name, WebhookEventSource(endpoint_id="hook"))
        for name in ("hook", "other-hook")
    }
    runtime = StoredContext(store, commands=EVENT_COMMANDS, time=100.0)
    clock = DurableScheduleExecutor(runtime=runtime)
    for _ in range(88):
        runtime.time += 10.0
        await clock.reconcile(CONTEXT)
    # The clock of the machine was set back before these.
    for number, at in enumerate((300.0, 200.0)):
        for name in ("hook", "other-hook"):
            await store.run(
                EVENT_COMMANDS,
                RECORD_EXTERNAL_EVENT_FIRE,
                RecordExternalEventFire(
                    subscription_id=hooks[name],
                    source=WebhookEventValue(
                        endpoint_id="hook",
                        event_name="push",
                        headers=(),
                        payload={},
                        occurred_at=OccurredAt(at),
                    ),
                    event_message_id=MessageId(f"{name}-{number}"),
                    occurred_at=OccurredAt(at),
                ),
                command_id=f"{name}-{number}",
            )
    events = EventUseCases(
        runtime, public_base_url="http://localhost", unheard_files=all_files_heard
    )

    for chosen, total in ((None, 180), (_WATCH, 88)):
        whole = (
            await events.list_event_activity(_CALL, CONTEXT, event_id=chosen)
        ).unwrap()
        assert len(whole) == total
        paged: list[EventActivityView] = []
        while page := (
            await events.list_event_activity(
                _CALL,
                CONTEXT,
                event_id=chosen,
                limit=70,
                before=paged[-1].activity_id if paged else None,
            )
        ).unwrap():
            assert len(page) <= 70
            paged += page
        assert sorted(paged, key=lambda item: -item.occurred_at) == whole
    seen = record_rows_read(monkeypatch)
    await events.list_event_activity(_CALL, CONTEXT, limit=5)
    assert seen.take(tmp_path / "domain.db").get("event_occurrence") == 5
    for wrong in ({"limit": 0}, {"before": MessageId("nothing")}):
        assert not is_successful(
            await events.list_event_activity(_CALL, CONTEXT, **wrong)
        )
    await store.log.close()


async def test_a_file_trigger_is_listed_as_unheard_while_its_events_are_missing(
    tmp_path: Path,
) -> None:
    store = await open_context_store(tmp_path / "domain.db")
    files = FileEventSource(paths=("*.txt",))
    await register(store, "files", files, **_place(files, tmp_path))
    await register(store, "other-files", files, **_place(files, tmp_path))
    await register(store, "timer", TimerEverySource(seconds=10))
    fails_now: set[str] = set()
    events = EventUseCases(
        StoredContext(store, commands=EVENT_COMMANDS, time=12.0),
        public_base_url="",
        unheard_files=lambda _context_id: frozenset(fails_now),
    )

    async def states(
        step: str, kind: SourceKind, handling: SourceHandling, name: str = ""
    ) -> None:
        await store.run(
            EVENT_COMMANDS,
            RECORD_SOURCE_FAILURE,
            RecordSourceFailure(
                owner_context_id=CONTEXT,
                source=SourceIdentity(kind=kind, name=name),
                handling=handling,
                reason="" if handling is SourceHandling.RESTORED else "It is down.",
                message_id=MessageId(step),
                occurred_at=OccurredAt(12.0),
            ),
            command_id=step,
        )

    async def runtime_of() -> dict[str, str]:
        listed = (await events.list_events(_CALL, CONTEXT)).unwrap()
        return {str(item.event_id): item.source_runtime.value for item in listed}

    heard = {"files": "ready", "other-files": "ready", "timer": "ready"}
    await states("mail", SourceKind.EMAIL, SourceHandling.UNAVAILABLE)
    assert await runtime_of() == heard
    await states("lost", SourceKind.FILE_EVENTS, SourceHandling.UNAVAILABLE)
    await states("lost-again", SourceKind.FILE_EVENTS, SourceHandling.UNAVAILABLE)
    assert await runtime_of() == heard | {
        "files": "unavailable",
        "other-files": "unavailable",
    }
    # A restarted Host can say again that the source works.
    for step in ("back", "back-again"):
        await states(step, SourceKind.FILE_EVENTS, SourceHandling.RESTORED)
        assert await runtime_of() == heard
    # A watch that fails now is shown before anybody is told of it.
    fails_now.add("files")
    assert await runtime_of() == heard | {"files": "unavailable"}
    fails_now.clear()
    assert await runtime_of() == heard
    # One watch that cannot be read says nothing of the others.
    await states("one", SourceKind.FILE_EVENTS, SourceHandling.UNAVAILABLE, "files")
    assert await runtime_of() == heard | {"files": "unavailable"}
    await states("read", SourceKind.FILE_EVENTS, SourceHandling.RESTORED, "files")
    assert await runtime_of() == heard
    # What a cancelled watch was told of ends with it.
    await states("two", SourceKind.FILE_EVENTS, SourceHandling.UNAVAILABLE, "files")
    call = MutationCallContext.model_construct(
        call=_CALL, idempotency_key=IdempotencyKey("cancel-files")
    )
    assert is_successful(
        await events.cancel_event(call, CONTEXT, SubscriptionId("files"))
    )
    assert await store.read(unavailable_file_events) == frozenset()
    await store.log.close()
