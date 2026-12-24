"""The public event read contract reports the schedule the kernel persists."""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.context_store import CONTEXT, open_context_store
from helpers.event_rows import EVENT_COMMANDS, register
from helpers.file_watch_authority import prepared_host_watch_source
from helpers.stored_context import StoredContext
from perdura.abi.plugin.events import (
    CANCEL_EVENT_SUBSCRIPTION,
    EventSubscriptionOrigin,
    EventSubscriptionStatus,
    FileChangeKind,
    FileEventSource,
    RuntimeEventSourceSpec,
    SubscriptionId,
    TimerAtSource,
    TimerCronSource,
    TimerEverySource,
    TimerScheduleKind,
    WebhookEventSource,
)
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundarySourcePlane,
    BoundaryTraceContext,
    ForbiddenBoundaryError,
    MutationCallContext,
    NotFoundBoundaryError,
)
from perdura.app.context_actor_access import ContextAccessDenied
from perdura.app.event_use_cases import EventUseCases
from perdura.contracts.dashboard.context_events import DashboardContextEvent
from perdura.contracts.public.events.views import (
    ContextEvent,
    EventScheduleOccurrenceView,
    WebhookEventSourceView,
)
from perdura.kernel.context.events.schedule_projections import (
    build_context_event_schedule,
)
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import PrincipalId, RequestId, RunId
from pydantic import ValidationError

_CALL = BoundaryCallContext(
    request_id=RequestId("request-1"),
    principal_id=PrincipalId("test"),
    capabilities=frozenset(),
    source_plane=BoundarySourcePlane.LOCAL_CLI,
    trace_context=BoundaryTraceContext(),
)


async def _events(
    tmp_path: Path, *sources: RuntimeEventSourceSpec, **fields: object
) -> StoredContext:
    """One Context subscribed to each source since time 10, in this order."""

    store = await open_context_store(tmp_path / "domain.db")
    for index, source in enumerate(sources):
        await register(store, f"subscription-{index}", source, **fields)
    return StoredContext(store, commands=EVENT_COMMANDS, time=100.0)


async def _list(
    tmp_path: Path,
    *sources: RuntimeEventSourceSpec,
    public_base_url: str = "",
    **fields: object,
) -> list[ContextEvent]:
    context = await _events(tmp_path, *sources, **fields)
    events = EventUseCases(context, public_base_url=public_base_url)
    listed = (await events.list_events(_CALL, CONTEXT)).unwrap()
    await context.store.log.close()
    return listed


async def _list_schedule(
    tmp_path: Path, *sources: RuntimeEventSourceSpec, since: float, until: float
) -> list[EventScheduleOccurrenceView]:
    context = await _events(tmp_path, *sources)
    events = EventUseCases(context, public_base_url="")
    planned = await events.list_event_schedule(_CALL, CONTEXT, since=since, until=until)
    await context.store.log.close()
    return planned.unwrap()


async def test_schedule_projection_expands_a_recurring_interval_from_the_pending_due_time(
    tmp_path: Path,
) -> None:
    occurrences = await _list_schedule(
        tmp_path,
        TimerEverySource(seconds=10.0, max_fires=3),
        since=20.0,
        until=45.0,
    )

    assert occurrences == [
        EventScheduleOccurrenceView(
            event_id="subscription-0", owner_context_id=CONTEXT, scheduled_at=20.0
        ),
        EventScheduleOccurrenceView(
            event_id="subscription-0", owner_context_id=CONTEXT, scheduled_at=30.0
        ),
        EventScheduleOccurrenceView(
            event_id="subscription-0", owner_context_id=CONTEXT, scheduled_at=40.0
        ),
    ]


async def test_schedule_projection_uses_half_open_range_and_max_fires(
    tmp_path: Path,
) -> None:
    occurrences = await _list_schedule(
        tmp_path,
        TimerEverySource(seconds=10.0, max_fires=3),
        since=20.0,
        until=40.0,
    )

    assert [item.scheduled_at for item in occurrences] == [20.0, 30.0]


async def test_schedule_projection_keeps_at_one_shot_every_and_cron_runtime_semantics(
    tmp_path: Path,
) -> None:
    occurrences = await _list_schedule(
        tmp_path,
        TimerAtSource(fire_at=20.0),
        TimerEverySource(seconds=20.0, max_fires=1),
        TimerCronSource(cron_expr="*/10 * * * *", timezone_name="UTC", max_fires=3),
        since=20.0,
        until=601.0,
    )

    assert [(item.event_id, item.scheduled_at) for item in occurrences] == [
        ("subscription-0", 20.0),
        ("subscription-1", 30.0),
        ("subscription-2", 600.0),
    ]


async def test_schedule_projection_rejects_an_invalid_range_before_expansion(
    tmp_path: Path,
) -> None:
    context = await _events(tmp_path, TimerEverySource(seconds=1.0, max_fires=3))
    with pytest.raises(ValidationError):
        await build_context_event_schedule(context, CONTEXT, since=20.0, until=20.0)
    await context.store.log.close()


@pytest.mark.parametrize(
    ("source", "schedule", "field", "value"),
    (
        (TimerAtSource(fire_at=1800.0), TimerScheduleKind.AT, "fire_at", 1800.0),
        # The durable spec's `seconds` (API-SHAPE-001) round-trips through the
        # public view under that view's own established field name -- the two
        # vocabularies are reconciled in `event_use_cases._public_source_payload`.
        (
            TimerEverySource(seconds=86400.0, max_fires=3),
            TimerScheduleKind.EVERY,
            "seconds",
            86400.0,
        ),
        # A one-shot relative timer (formerly its own `TimerAfterSource`
        # schedule value) is wire-visible under the same "every"/`interval_s`
        # shape as any other interval timer -- only `max_fires` distinguishes
        # it.
        (
            TimerEverySource(seconds=3.0, max_fires=1),
            TimerScheduleKind.EVERY,
            "seconds",
            3.0,
        ),
        (
            TimerCronSource(cron_expr="0 */6 * * *", max_fires=3),
            TimerScheduleKind.CRON,
            "cron_expr",
            "0 */6 * * *",
        ),
    ),
)
async def test_each_schedule_survives_the_public_projection(
    source: RuntimeEventSourceSpec,
    schedule: TimerScheduleKind,
    field: str,
    value: float | str,
    tmp_path: Path,
) -> None:
    events = await _list(tmp_path, source)

    assert len(events) == 1
    event = events[0]
    assert event.source.schedule is schedule
    assert getattr(event.source, field) == value
    assert event.next_fire_at is not None


async def test_the_three_schedules_stay_distinguishable_side_by_side(
    tmp_path: Path,
) -> None:
    events = await _list(
        tmp_path,
        TimerAtSource(fire_at=1800.0),
        TimerEverySource(seconds=86400.0, max_fires=3),
        TimerCronSource(cron_expr="0 */6 * * *", max_fires=3),
    )

    assert {event.source.schedule for event in events} == set(TimerScheduleKind)


async def test_a_one_shot_and_a_recurring_every_share_one_schedule_value(
    tmp_path: Path,
) -> None:
    """A one-shot relative timer is `every` with `max_fires=1`, not a fourth

    schedule value -- the public projection distinguishes the two cases by
    `max_fires` alone.
    """

    events = await _list(
        tmp_path,
        TimerEverySource(seconds=3.0, max_fires=1),
        TimerEverySource(seconds=86400.0, max_fires=3),
    )

    assert {event.source.schedule for event in events} == {TimerScheduleKind.EVERY}
    assert {event.source.max_fires for event in events} == {1, 3}


async def test_a_non_timer_source_carries_no_schedule(
    tmp_path: Path,
) -> None:
    events = await _list(tmp_path, WebhookEventSource(endpoint_id="webhook:hook-1"))

    assert len(events) == 1
    assert not hasattr(events[0].source, "schedule")
    assert events[0].next_fire_at is None


async def test_a_webhook_source_states_the_url_its_calls_arrive_on(
    tmp_path: Path,
) -> None:
    """A reader wants the URL to call; only the instance can derive it."""
    events = await _list(
        tmp_path,
        WebhookEventSource(endpoint_id="hook-1"),
        public_base_url="https://perdura.local:8443",
    )

    assert len(events) == 1
    source = events[0].source
    assert isinstance(source, WebhookEventSourceView)
    assert source.endpoint_id == "hook-1"
    assert source.ingress_url == "https://perdura.local:8443/ingress/v1/webhooks/hook-1"


async def test_a_file_source_states_its_paths_and_change_kinds(
    tmp_path: Path,
) -> None:
    events = await _list(
        tmp_path,
        FileEventSource(
            paths=("src/", "docs/"), changes=(FileChangeKind.MODIFIED,), recursive=False
        ),
        filesystem_source=prepared_host_watch_source(tmp_path),
        registered_by_run_id=RunId("file-registration"),
    )

    assert len(events) == 1
    source = events[0].source
    assert isinstance(source, FileEventSource)
    assert source.paths == ("src/", "docs/")
    assert source.changes == (FileChangeKind.MODIFIED,)
    assert source.recursive is False


async def test_an_event_is_cancelled_once_and_reports_its_status(
    tmp_path: Path,
) -> None:
    context = await _events(tmp_path, WebhookEventSource(endpoint_id="hook"))
    service = EventUseCases(context, public_base_url="")
    call = MutationCallContext(call=_CALL, idempotency_key=IdempotencyKey("cancel"))
    watched = SubscriptionId("subscription-0")

    first = (await service.cancel_event(call, CONTEXT, watched)).unwrap()
    repeated = (await service.cancel_event(call, CONTEXT, watched)).unwrap()

    assert first == repeated
    assert first.context_id == CONTEXT
    assert first.status is EventSubscriptionStatus.CANCELLED
    (listed,) = (await service.list_events(_CALL, CONTEXT)).unwrap()
    assert listed.status is EventSubscriptionStatus.CANCELLED
    assert [command.name for command in context.submitted] == [
        CANCEL_EVENT_SUBSCRIPTION
    ]
    missing = await service.cancel_event(call, CONTEXT, SubscriptionId("missing"))
    assert isinstance(missing.failure(), NotFoundBoundaryError)
    await context.store.log.close()


async def test_a_refused_read_is_not_an_empty_list(tmp_path: Path) -> None:
    class Denied(StoredContext):
        async def read[AnswerT](self, *asked: object) -> AnswerT:
            raise ContextAccessDenied("Read is not authorized")

    store = (await _events(tmp_path)).store
    result = await EventUseCases(Denied(store), public_base_url="").list_events(
        _CALL, CONTEXT
    )
    assert isinstance(result.failure(), ForbiddenBoundaryError)
    await store.log.close()


@pytest.mark.parametrize("origin", tuple(EventSubscriptionOrigin))
async def test_an_origin_is_read_as_stored_through_both_http_contracts(
    tmp_path: Path, origin: EventSubscriptionOrigin
) -> None:
    (row,) = await _list(tmp_path, TimerAtSource(fire_at=100), origin=origin)
    assert row.model_dump()["origin"] is origin
    dashboard = DashboardContextEvent.model_validate(row.model_dump(mode="python"))
    assert dashboard.model_dump()["origin"] is origin


async def test_a_name_stays_apart_from_source_and_action(tmp_path: Path) -> None:
    source = TimerEverySource(seconds=86400, max_fires=3)
    (row,) = await _list(tmp_path, source, name="Morning export")
    dashboard = DashboardContextEvent.model_validate(row.model_dump(mode="python"))
    for view in (row, dashboard):
        assert view.name == "Morning export"
        assert view.action is None
        assert isinstance(view.source, TimerEverySource)
        assert view.source.seconds == 86400
