"""The public event read contract reports the schedule the kernel persists."""

from __future__ import annotations

from contextlib import AbstractAsyncContextManager, nullcontext
from pathlib import Path

import anyio
import pytest
from helpers.file_watch_authority import prepared_host_watch_source
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.driver_spec import LlmDriverSpec
from perdura.abi.execution.process_boundary import SandboxMode
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_name import MessageName
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.abi.plugin.events import (
    CANCEL_EVENT_SUBSCRIPTION,
    CancelEventSubscription,
    EventSubscription,
    EventSubscriptionOrigin,
    FileChangeKind,
    FileEventSource,
    FilesystemWatchSource,
    MsgActionSpec,
    RuntimeEventSourceSpec,
    SubscriptionId,
    TimerAtSource,
    TimerCronSource,
    TimerEverySource,
    TimerScheduleKind,
    WebhookEventSource,
)
from perdura.abi.tool.availability import AgentRole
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
from perdura.kernel.context.events.commands import decide_cancel_event_subscription
from perdura.kernel.context.events.messages import (
    EVENT_SUBSCRIPTION_REGISTERED,
    reduce_event_message,
)
from perdura.kernel.context.events.models import (
    EventState,
    EventSubscriptionRecord,
    EventSubscriptionRegistered,
)
from perdura.kernel.context.events.schedule_projections import (
    build_context_event_schedule,
)
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.context.scheduling.models import (
    EventTimerTarget,
    ScheduleId,
    SchedulePhase,
    SchedulePurpose,
    ScheduleRecord,
    ScheduleState,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.models import AttemptOrdinal
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import AppendReceipt, MessageLogPage
from perdura.kernel.run.models import RunInvocation, RunRecord
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import (
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    PrincipalId,
    RequestId,
    RunId,
    RuntimeComponentId,
    SchemaVersion,
)
from pydantic import ValidationError

_CONTEXT_ID = ContextId("research")

_SCHEDULE_FIELDS = ("fire_at", "delay_s", "seconds", "cron_expr")


class _Access:
    """State-only query access; the projection reads no log below position 1."""

    def __init__(self, state: ContextState, entries: MessageLogPage) -> None:
        self._state = state
        self._entries = entries

    async def context_snapshot(self, context_id: ContextId) -> ContextState:
        del context_id
        return self._state

    async def context_read_by_name(
        self,
        context_id: ContextId,
        name: MessageName,
        *,
        after: LogPosition,
        limit: int,
    ) -> MessageLogPage:
        del context_id
        selected = tuple(
            entry
            for entry in self._entries
            if entry[0] > after and entry[2].meta.name == name
        )
        return selected[:limit]

    async def snapshot(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> ContextState:
        assert call == _call_context()
        return await self.context_snapshot(context_id)

    async def read_by_name(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        name: MessageName,
        *,
        after: LogPosition,
        limit: int,
    ) -> MessageLogPage:
        assert call == _call_context()
        return await self.context_read_by_name(
            context_id, name, after=after, limit=limit
        )

    def command_time(self) -> OccurredAt:
        return OccurredAt(100.0)

    def hold(self) -> AbstractAsyncContextManager[None]:
        return nullcontext()

    async def submit(
        self, call: MutationCallContext, context_id: ContextId, command: Command
    ) -> AppendReceipt:
        raise NotImplementedError("Read fixture refuses mutation")


def _call_context() -> BoundaryCallContext:
    return BoundaryCallContext(
        request_id=RequestId("request-1"),
        principal_id=PrincipalId("test"),
        capabilities=frozenset(),
        source_plane=BoundarySourcePlane.LOCAL_CLI,
        trace_context=BoundaryTraceContext(),
    )


def _state(
    *sources: RuntimeEventSourceSpec, file_source: FilesystemWatchSource | None = None
) -> ContextState:
    record = ContextRecord(
        context_id=_CONTEXT_ID,
        parent_context_id=None,
        layer=AgentRole.PERSONAL,
        title="Research",
        goal="Investigate",
        opened_message_id=MessageId("opened"),
    )
    runs = (
        (
            RunRecord(
                permission_goal_epoch=record.permission_goal_epoch,
                invocation=RunInvocation(
                    context_id=_CONTEXT_ID,
                    run_id=RunId("file-registration"),
                    operation_id=OperationId("register-file-event"),
                ),
                responsible_endpoint_id=context_endpoint_id(_CONTEXT_ID),
                driver=LlmDriverSpec(model_id=None, description="Register file event"),
                configuration=resolve_context(
                    ContextLineage(nodes=(record,)),
                    defaults=ExecutionSettings(sandbox=SandboxMode.WORKSPACE_WRITE),
                ),
                phase=RunPhase.SUCCEEDED,
                attempt=AttemptOrdinal(1),
                admitted_message_id=MessageId("file-run-admitted"),
                admitted_at=OccurredAt(1),
                transition_message_id=MessageId("file-run-settled"),
                transitioned_at=OccurredAt(3),
                started_at=OccurredAt(2),
                settled_at=OccurredAt(3),
                system_recovery_ceiling=3,
            ),
        )
        if any(isinstance(source, FileEventSource) for source in sources)
        else ()
    )
    return ContextState(
        log_position=LogPosition(len(sources)),
        record=record,
        runs=runs,
        events=EventState(
            subscriptions=tuple(
                EventSubscriptionRecord(
                    subscription=EventSubscription(
                        origin=EventSubscriptionOrigin.AGENT,
                        subscription_id=SubscriptionId(f"subscription-{index}"),
                        owner_context_id=_CONTEXT_ID,
                        source=source,
                        filesystem_source=file_source
                        if isinstance(source, FileEventSource)
                        else None,
                        registered_by_run_id=RunId("file-registration")
                        if isinstance(source, FileEventSource)
                        else None,
                        action=MsgActionSpec(text="fired"),
                    ),
                    registered_message_id=MessageId(f"event-registered-{index}"),
                )
                for index, source in enumerate(sources)
            )
        ),
    )


def _list(
    *sources: RuntimeEventSourceSpec,
    public_base_url: str = "",
    file_source: FilesystemWatchSource | None = None,
) -> list[ContextEvent]:
    async def _run() -> list[ContextEvent]:
        state = _state(*sources, file_source=file_source)
        entries = tuple(
            (
                LogPosition(index + 1),
                SchemaVersion(1),
                Message(
                    meta=MessageMeta(
                        id=MessageId(f"event-registered-{index}"),
                        name=EVENT_SUBSCRIPTION_REGISTERED,
                        source=RuntimeMessageSource(
                            kind=MessageSourceKind.RUNTIME,
                            content_authority=MessageAuthority.RUNTIME,
                            component_id=RuntimeComponentId("test:event"),
                        ),
                        at=OccurredAt(float(index + 1)),
                    ),
                    data=EventSubscriptionRegistered(
                        subscription=state.events.subscriptions[index].subscription
                    ),
                ),
            )
            for index in range(len(sources))
        )
        result = await EventUseCases(
            _Access(state, entries), public_base_url=public_base_url
        ).list_events(_call_context(), _CONTEXT_ID)
        return result.unwrap()

    return anyio.run(_run)


def _schedule_state(state: ContextState, *due_at: float) -> ContextState:
    schedules = tuple(
        ScheduleRecord(
            schedule_id=ScheduleId(f"schedule-{index}"),
            purpose=SchedulePurpose.EVENT_TIMER,
            due_at=OccurredAt(at),
            target=EventTimerTarget(
                subscription_id=state.events.subscriptions[
                    index
                ].subscription.subscription_id,
                fire_ordinal=1,
            ),
            phase=SchedulePhase.PENDING,
        )
        for index, at in enumerate(due_at)
    )
    return state.model_copy(update={"schedules": ScheduleState(schedules=schedules)})


def _list_schedule(
    *sources: RuntimeEventSourceSpec,
    due_at: tuple[float, ...],
    since: float,
    until: float,
) -> list[EventScheduleOccurrenceView]:
    async def _run() -> list[EventScheduleOccurrenceView]:
        base_state = _state(*sources)
        state = _schedule_state(base_state, *due_at)
        entries = tuple(
            (
                LogPosition(index + 1),
                SchemaVersion(1),
                Message(
                    meta=MessageMeta(
                        id=MessageId(f"event-registered-{index}"),
                        name=EVENT_SUBSCRIPTION_REGISTERED,
                        source=RuntimeMessageSource(
                            kind=MessageSourceKind.RUNTIME,
                            content_authority=MessageAuthority.RUNTIME,
                            component_id=RuntimeComponentId("test:event"),
                        ),
                        at=OccurredAt(float(index + 1)),
                    ),
                    data=EventSubscriptionRegistered(
                        subscription=state.events.subscriptions[index].subscription
                    ),
                ),
            )
            for index in range(len(sources))
        )
        result = await EventUseCases(
            _Access(state, entries), public_base_url=""
        ).list_event_schedule(_call_context(), _CONTEXT_ID, since=since, until=until)
        return result.unwrap()

    return anyio.run(_run)


def test_schedule_projection_expands_a_recurring_interval_from_the_pending_due_time() -> (
    None
):
    occurrences = _list_schedule(
        TimerEverySource(seconds=10.0, max_fires=3),
        due_at=(20.0,),
        since=20.0,
        until=45.0,
    )

    assert occurrences == [
        EventScheduleOccurrenceView(
            event_id="subscription-0", owner_context_id=_CONTEXT_ID, scheduled_at=20.0
        ),
        EventScheduleOccurrenceView(
            event_id="subscription-0", owner_context_id=_CONTEXT_ID, scheduled_at=30.0
        ),
        EventScheduleOccurrenceView(
            event_id="subscription-0", owner_context_id=_CONTEXT_ID, scheduled_at=40.0
        ),
    ]


def test_schedule_projection_uses_half_open_range_and_max_fires() -> None:
    occurrences = _list_schedule(
        TimerEverySource(seconds=10.0, max_fires=3),
        due_at=(20.0,),
        since=20.0,
        until=40.0,
    )

    assert [item.scheduled_at for item in occurrences] == [20.0, 30.0]


def test_schedule_projection_keeps_at_one_shot_every_and_cron_runtime_semantics() -> (
    None
):
    occurrences = _list_schedule(
        TimerAtSource(fire_at=20.0),
        TimerEverySource(seconds=10.0, max_fires=1),
        TimerCronSource(cron_expr="*/10 * * * *", timezone_name="UTC", max_fires=3),
        due_at=(20.0, 30.0, 600.0),
        since=20.0,
        until=601.0,
    )

    assert [(item.event_id, item.scheduled_at) for item in occurrences] == [
        ("subscription-0", 20.0),
        ("subscription-1", 30.0),
        ("subscription-2", 600.0),
    ]


def test_schedule_projection_rejects_an_invalid_range_before_expansion() -> None:
    async def _run() -> None:
        state = _schedule_state(
            _state(TimerEverySource(seconds=1.0, max_fires=3)), 20.0
        )
        with pytest.raises(ValidationError):
            await build_context_event_schedule(
                _Access(state, ()), _CONTEXT_ID, since=20.0, until=20.0
            )

    anyio.run(_run)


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
def test_each_schedule_survives_the_public_projection(
    source: RuntimeEventSourceSpec,
    schedule: TimerScheduleKind,
    field: str,
    value: float | str,
) -> None:
    events = _list(source)

    assert len(events) == 1
    event = events[0]
    assert event.source.schedule is schedule
    assert getattr(event.source, field) == value
    assert event.next_fire_at is None


def test_the_three_schedules_stay_distinguishable_side_by_side() -> None:
    events = _list(
        TimerAtSource(fire_at=1800.0),
        TimerEverySource(seconds=86400.0, max_fires=3),
        TimerCronSource(cron_expr="0 */6 * * *", max_fires=3),
    )

    assert {event.source.schedule for event in events} == set(TimerScheduleKind)


def test_a_one_shot_and_a_recurring_every_share_one_schedule_value() -> None:
    """A one-shot relative timer is `every` with `max_fires=1`, not a fourth

    schedule value -- the public projection distinguishes the two cases by
    `max_fires` alone.
    """

    events = _list(
        TimerEverySource(seconds=3.0, max_fires=1),
        TimerEverySource(seconds=86400.0, max_fires=3),
    )

    assert {event.source.schedule for event in events} == {TimerScheduleKind.EVERY}
    assert {event.source.max_fires for event in events} == {1, 3}


def test_a_non_timer_source_carries_no_schedule() -> None:
    events = _list(WebhookEventSource(endpoint_id="webhook:hook-1"))

    assert len(events) == 1
    assert not hasattr(events[0].source, "schedule")
    assert events[0].next_fire_at is None


def test_a_webhook_source_states_the_url_its_calls_arrive_on() -> None:
    """A reader wants the URL to call; only the instance can derive it."""
    events = _list(
        WebhookEventSource(endpoint_id="hook-1"),
        public_base_url="https://perdura.local:8443",
    )

    assert len(events) == 1
    source = events[0].source
    assert isinstance(source, WebhookEventSourceView)
    assert source.endpoint_id == "hook-1"
    assert source.ingress_url == "https://perdura.local:8443/ingress/v1/webhooks/hook-1"


def test_a_file_source_states_its_paths_and_change_kinds(tmp_path: Path) -> None:
    events = _list(
        FileEventSource(
            paths=("src/", "docs/"), changes=(FileChangeKind.MODIFIED,), recursive=False
        ),
        file_source=prepared_host_watch_source(tmp_path),
    )

    assert len(events) == 1
    source = events[0].source
    assert isinstance(source, FileEventSource)
    assert source.paths == ("src/", "docs/")
    assert source.changes == (FileChangeKind.MODIFIED,)
    assert source.recursive is False


class _MutableAccess(_Access):
    def __init__(self, state: ContextState) -> None:
        super().__init__(state, ())
        self.commands: list[Command] = []

    async def submit(
        self, call: MutationCallContext, context_id: ContextId, command: Command
    ) -> AppendReceipt:
        assert call.call == _call_context()
        assert context_id == _CONTEXT_ID
        assert isinstance(command.data, CancelEventSubscription)
        facts = decide_cancel_event_subscription(
            command.data, self._state.events, self._state.schedules
        )
        events = self._state.events
        for message in facts:
            events = reduce_event_message(events, message)
        self._state = self._state.model_copy(update={"events": events})
        self.commands.append(command)
        return AppendReceipt(
            first_position=LogPosition(1),
            last_position=LogPosition(len(facts)),
            message_ids=tuple(message.meta.id for message in facts),
        )


def test_context_event_cancel_commits_once_and_reports_canonical_status() -> None:
    async def run() -> None:
        runtime = _MutableAccess(_state(WebhookEventSource(endpoint_id="hook")))
        service = EventUseCases(runtime, public_base_url="")
        call = MutationCallContext(
            call=_call_context(), idempotency_key=IdempotencyKey("cancel")
        )
        first = (
            await service.cancel_event(
                call, _CONTEXT_ID, SubscriptionId("subscription-0")
            )
        ).unwrap()
        repeated = (
            await service.cancel_event(
                call, _CONTEXT_ID, SubscriptionId("subscription-0")
            )
        ).unwrap()
        assert first == repeated
        assert first.context_id == _CONTEXT_ID
        assert runtime._state.events.require(SubscriptionId("subscription-0")).cancelled
        assert [command.name for command in runtime.commands] == [
            CANCEL_EVENT_SUBSCRIPTION
        ]
        missing = await service.cancel_event(
            call, _CONTEXT_ID, SubscriptionId("missing")
        )
        assert isinstance(missing.failure(), NotFoundBoundaryError)

    anyio.run(run)


def test_context_event_access_denial_is_not_an_empty_read() -> None:
    class DeniedAccess(_Access):
        async def snapshot(
            self, call: BoundaryCallContext, context_id: ContextId
        ) -> ContextState:
            raise ContextAccessDenied("Read is not authorized")

    async def run() -> None:
        service = EventUseCases(DeniedAccess(_state(), ()), public_base_url="")
        result = await service.list_events(_call_context(), _CONTEXT_ID)
        assert isinstance(result.failure(), ForbiddenBoundaryError)

    anyio.run(run)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "identity,stored_origin,expected",
    [
        (
            "explicit-runtime",
            EventSubscriptionOrigin.RUNTIME,
            EventSubscriptionOrigin.RUNTIME,
        ),
        (
            "event:instructions:explicit",
            EventSubscriptionOrigin.AGENT,
            EventSubscriptionOrigin.AGENT,
        ),
    ],
)
async def test_event_read_projects_the_canonical_origin_through_both_http_contracts(
    identity: str,
    stored_origin: EventSubscriptionOrigin,
    expected: EventSubscriptionOrigin,
) -> None:
    original = _state(TimerAtSource(fire_at=100))
    record = original.events.subscriptions[0]
    stored = record.subscription.model_dump(mode="python", exclude={"origin"})
    stored["subscription_id"] = identity
    stored["origin"] = stored_origin
    subscription = EventSubscription.model_validate(stored)
    state = original.model_copy(
        update={
            "events": EventState(
                subscriptions=(
                    record.model_copy(update={"subscription": subscription}),
                )
            )
        }
    )
    entries = (
        (
            LogPosition(1),
            SchemaVersion(1),
            Message(
                meta=MessageMeta(
                    id=record.registered_message_id,
                    name=EVENT_SUBSCRIPTION_REGISTERED,
                    at=OccurredAt(1),
                    source=RuntimeMessageSource(
                        kind=MessageSourceKind.RUNTIME,
                        content_authority=MessageAuthority.RUNTIME,
                        component_id=RuntimeComponentId("origin-test"),
                    ),
                ),
                data=EventSubscriptionRegistered(subscription=subscription),
            ),
        ),
    )
    result = await EventUseCases(
        _Access(state, entries), public_base_url=""
    ).list_events(_call_context(), _CONTEXT_ID)
    row = result.unwrap()[0]
    assert row.model_dump()["origin"] is expected
    dashboard = DashboardContextEvent.model_validate(row.model_dump(mode="python"))
    assert dashboard.model_dump()["origin"] is expected


@pytest.mark.anyio
async def test_event_read_keeps_an_explicit_name_apart_from_source_and_action() -> None:
    original = _state(TimerEverySource(seconds=86400, max_fires=3))
    record = original.events.subscriptions[0]
    subscription = record.subscription.model_copy(update={"name": "Morning export"})
    assert isinstance(subscription.action, MsgActionSpec)
    assert subscription.action.text == "fired"
    assert isinstance(subscription.source, TimerEverySource)
    assert subscription.source.seconds == 86400
    state = original.model_copy(
        update={
            "events": EventState(
                subscriptions=(
                    record.model_copy(update={"subscription": subscription}),
                )
            )
        }
    )
    entries = (
        (
            LogPosition(1),
            SchemaVersion(1),
            Message(
                meta=MessageMeta(
                    id=record.registered_message_id,
                    name=EVENT_SUBSCRIPTION_REGISTERED,
                    at=OccurredAt(1),
                    source=RuntimeMessageSource(
                        kind=MessageSourceKind.RUNTIME,
                        content_authority=MessageAuthority.RUNTIME,
                        component_id=RuntimeComponentId("name-test"),
                    ),
                ),
                data=EventSubscriptionRegistered(subscription=subscription),
            ),
        ),
    )
    row = (
        await EventUseCases(_Access(state, entries), public_base_url="").list_events(
            _call_context(), _CONTEXT_ID
        )
    ).unwrap()[0]
    dashboard = DashboardContextEvent.model_validate(row.model_dump(mode="python"))

    assert row.name == "Morning export"
    assert dashboard.name == "Morning export"
    assert isinstance(row.action, MsgActionSpec)
    assert isinstance(dashboard.action, MsgActionSpec)
    assert row.action.text == "fired"
    assert dashboard.action.text == "fired"
    assert isinstance(row.source, TimerEverySource)
    assert isinstance(dashboard.source, TimerEverySource)
    assert row.source.seconds == 86400
    assert dashboard.source.seconds == 86400
    unnamed = subscription.model_dump(mode="json")
    del unnamed["name"]
    decoded = EventSubscription.model_validate(unnamed)
    assert decoded.name is None
    assert decoded.source == subscription.source
    assert decoded.action == subscription.action
