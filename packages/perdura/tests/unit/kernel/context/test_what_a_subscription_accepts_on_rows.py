"""Which arrivals fire a subscription, and what its last times leave behind."""

from pathlib import Path

import pytest
from helpers.context_store import ContextStore, open_context_store
from helpers.conversation_rows import CONVERSATION_ROWS
from helpers.event_rows import EVENT_COMMANDS, register
from helpers.file_watch_authority import prepared_host_watch_source
from helpers.row_commands import refuse
from perdura.abi.execution.done_when import CelCondition
from perdura.abi.notice.message import Message, MessageAuthority
from perdura.abi.notice.message_transform import resolve_message_source_authority
from perdura.abi.plugin.events import (
    CANCEL_EVENT_SUBSCRIPTION,
    FIRE_EVENT_TIMER,
    RECORD_EXTERNAL_EVENT_FIRE,
    RESUME_EVENT_SUBSCRIPTION,
    CancelEventSubscription,
    EventSubscriptionStatus,
    FileChangeKind,
    FileEventSource,
    FileEventValue,
    FireEventTimer,
    FireOrdinal,
    RecordExternalEventFire,
    ResumeEventSubscription,
    SubscriptionHoldReason,
    SubscriptionId,
    TimerCronSource,
    TimerEverySource,
    WebhookEventSource,
    WebhookEventValue,
)
from perdura.abi.plugin.webhook import WebhookHeader
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.events.commands import derive_event_schedule_id
from perdura.kernel.context.events.firing_rows import hold_subscription
from perdura.kernel.context.events.models import (
    EventFired,
    EventSourceConditionFailed,
    EventSubscriptionRecord,
)
from perdura.kernel.context.models import ContextLifecycle
from perdura.kernel.context.rows import INPUT, SCHEDULE, SUBSCRIPTION
from perdura.kernel.context.scheduling.definitions import CANCEL_SCHEDULE
from perdura.kernel.context.scheduling.models import (
    CancelSchedule,
    ScheduleCancelReason,
    SchedulePhase,
)
from perdura.kernel.messaging.command_refusal import CommandDecisionRefused
from perdura.primitive.identities import MessageId, OccurredAt

_WATCH = SubscriptionId("watch")
_PRICE_IS_LOW = CelCondition(
    expression=(
        'webhook.event_name == "price" && webhook.allowed_headers["x-source"] == '
        '"exchange" && webhook.payload.usd <= 60000'
    )
)


async def _store(tmp_path: Path) -> ContextStore:
    return await open_context_store(tmp_path / "domain.db", *CONVERSATION_ROWS)


async def _record(store: ContextStore) -> EventSubscriptionRecord:
    held = await store.read(lambda rows: rows.get(SUBSCRIPTION, str(_WATCH)))
    assert held is not None
    return held


async def _waiting(store: ContextStore) -> list[float]:
    return [
        float(row.due_at)
        for row in await store.read(lambda rows: rows.where(SCHEDULE, "live", "1"))
    ]


async def _stated(store: ContextStore, name: str) -> Message:
    found = await store.log.get(MessageId(name))
    assert found is not None
    return found[2]


def _price(name: str, usd: int | None) -> RecordExternalEventFire:
    return RecordExternalEventFire(
        subscription_id=_WATCH,
        source=WebhookEventValue(
            endpoint_id="prices",
            event_name="price",
            headers=(WebhookHeader(name="x-source", value="exchange"),),
            payload={} if usd is None else {"usd": usd},
            occurred_at=OccurredAt(20.0),
        ),
        instance_delivery_message_id=MessageId("a-fact-of-the-instance"),
        event_message_id=MessageId(name),
        occurred_at=OccurredAt(20.0),
    )


async def _arrives(store: ContextStore, fire: RecordExternalEventFire) -> None:
    await store.run(
        EVENT_COMMANDS,
        RECORD_EXTERNAL_EVENT_FIRE,
        fire,
        command_id=str(fire.event_message_id),
    )


async def test_only_a_webhook_that_meets_the_condition_fires(tmp_path: Path) -> None:
    store = await _store(tmp_path)
    source = WebhookEventSource(endpoint_id="prices", condition=_PRICE_IS_LOW)
    await register(store, "watch", source)

    await refuse(
        store,
        EVENT_COMMANDS,
        RECORD_EXTERNAL_EVENT_FIRE,
        _price("too-high", 61_000),
        error=CommandDecisionRefused,
        match="changes nothing",
    )

    assert await store.log.get(MessageId("too-high")) is None
    assert (await _record(store)).fire_count == 0
    assert await store.read(lambda rows: rows.all(INPUT)) == ()

    await _arrives(store, _price("low", 59_900))

    fired = await _stated(store, "low")
    fact = EventFired.model_validate(fired.data)
    assert isinstance(fact.source, WebhookEventValue)
    assert fact.source.payload == {"usd": 59_900}
    assert fact.action is None
    assert (await _record(store)).fire_count == 1
    (told,) = await store.read(lambda rows: rows.all(INPUT))
    assert told.message_id == "low"
    # Outside content is not the Runtime's word, and its delivery is a fact of
    # another log.
    assert (
        resolve_message_source_authority(fired.meta.source, ())
        is MessageAuthority.EXTERNAL
    )
    assert fired.meta.caused_by is None
    await store.log.close()


async def test_a_condition_that_cannot_be_checked_is_told_and_does_not_fire(
    tmp_path: Path,
) -> None:
    store = await _store(tmp_path)
    source = WebhookEventSource(endpoint_id="prices", condition=_PRICE_IS_LOW)
    await register(store, "watch", source)

    await _arrives(store, _price("no-price", None))

    stated = await _stated(store, "no-price")
    failure = EventSourceConditionFailed.model_validate(stated.data)
    assert failure.subscription_id == _WATCH
    assert failure.detail
    assert stated.meta.caused_by is None
    assert (
        resolve_message_source_authority(stated.meta.source, ())
        is MessageAuthority.RUNTIME
    )
    assert (await _record(store)).fire_count == 0
    await store.log.close()


@pytest.mark.parametrize(
    ("path", "change", "fires"),
    [
        ("workspace/a.txt", FileChangeKind.MODIFIED, True),
        ("workspace/a.json", FileChangeKind.MODIFIED, False),
        ("workspace/a.txt", FileChangeKind.DELETED, False),
    ],
)
async def test_a_file_fires_by_its_path_and_its_change(
    tmp_path: Path, path: str, change: FileChangeKind, fires: bool
) -> None:
    store = await _store(tmp_path)
    await register(
        store,
        "watch",
        FileEventSource(paths=("workspace/*.txt",), changes=(FileChangeKind.MODIFIED,)),
        filesystem_source=prepared_host_watch_source(tmp_path),
    )
    changed = RecordExternalEventFire(
        subscription_id=_WATCH,
        source=FileEventValue(path=path, change=change, occurred_at=OccurredAt(20.0)),
        instance_delivery_message_id=None,
        event_message_id=MessageId("changed"),
        occurred_at=OccurredAt(20.0),
    )
    if fires:
        await _arrives(store, changed)
        stated = await _stated(store, "changed")
        assert (
            resolve_message_source_authority(stated.meta.source, ())
            is MessageAuthority.RUNTIME
        )
    else:
        await refuse(
            store,
            EVENT_COMMANDS,
            RECORD_EXTERNAL_EVENT_FIRE,
            changed,
            error=CommandDecisionRefused,
            match="does not match the subscription",
        )
    assert (await _record(store)).fire_count == int(fires)
    assert await _waiting(store) == []
    await store.log.close()


async def test_a_file_subscription_of_a_closed_context_is_closed_at_once(
    tmp_path: Path,
) -> None:
    store = await _store(tmp_path)
    await store.step(
        lambda tx: tx.put(
            tx.context.model_copy(update={"lifecycle": ContextLifecycle.CLOSED})
        )
    )
    await register(
        store,
        "watch",
        FileEventSource(paths=("*.txt",)),
        filesystem_source=prepared_host_watch_source(tmp_path),
    )
    assert (await _record(store)).status is EventSubscriptionStatus.CANCELLED
    await store.log.close()


async def test_a_cancel_prepared_before_the_last_firing_still_cancels(
    tmp_path: Path,
) -> None:
    """The caller saw a time to cancel; the last firing used it up first."""

    store = await _store(tmp_path)
    await register(store, "watch", TimerEverySource(seconds=5.0, max_fires=1))
    schedule_id = derive_event_schedule_id(_WATCH, FireOrdinal(1))
    await store.run(
        EVENT_COMMANDS,
        FIRE_EVENT_TIMER,
        FireEventTimer(
            schedule_id=schedule_id,
            fired_at=OccurredAt(15.0),
            schedule_message_id=MessageId("schedule-fired"),
            event_message_id=MessageId("fired"),
            next_schedule_message_id=None,
        ),
        command_id="fire",
    )
    fact = EventFired.model_validate((await _stated(store, "fired")).data)
    assert fact.last_firing
    assert (await _record(store)).status is EventSubscriptionStatus.EXHAUSTED
    # A time that fired is no longer there to cancel.
    await refuse(
        store,
        EVENT_COMMANDS,
        CANCEL_SCHEDULE,
        CancelSchedule(
            schedule_id=schedule_id,
            reason=ScheduleCancelReason.REQUESTED,
            message_id=MessageId("too-late"),
            occurred_at=OccurredAt(15.5),
        ),
        error=ContextCommandRefused,
        match="Only a pending schedule",
    )

    await store.run(
        EVENT_COMMANDS,
        CANCEL_EVENT_SUBSCRIPTION,
        CancelEventSubscription(
            subscription_id=_WATCH,
            event_message_id=MessageId("cancelled"),
            schedule_message_id=MessageId("schedule-cancelled"),
            occurred_at=OccurredAt(16.0),
        ),
        command_id="cancel",
    )

    assert (await _record(store)).status is EventSubscriptionStatus.CANCELLED
    assert await store.log.get(MessageId("schedule-cancelled")) is None
    held = await store.read(lambda rows: rows.get(SCHEDULE, str(schedule_id)))
    assert held is not None
    assert held.phase is SchedulePhase.FIRED
    await store.log.close()


async def test_a_resumed_timer_without_a_firing_left_is_over(tmp_path: Path) -> None:
    store = await _store(tmp_path)
    await register(store, "watch", TimerEverySource(seconds=5.0, max_fires=3))

    def spent(tx) -> None:
        hold_subscription(
            tx, _WATCH, reason=SubscriptionHoldReason.CONSECUTIVE_FAILURES
        )
        record = tx.get(SUBSCRIPTION, str(_WATCH))
        tx.put(record.model_copy(update={"fire_count": 3}))

    await store.step(spent)

    def resume(schedule: str | None) -> ResumeEventSubscription:
        return ResumeEventSubscription(
            subscription_id=_WATCH,
            event_message_id=MessageId("resumed"),
            schedule_message_id=None if schedule is None else MessageId(schedule),
            occurred_at=OccurredAt(33.0),
        )

    await refuse(
        store,
        EVENT_COMMANDS,
        RESUME_EVENT_SUBSCRIPTION,
        resume("rearmed"),
        error=CommandDecisionRefused,
        match="must match its next time",
    )
    await store.run(
        EVENT_COMMANDS, RESUME_EVENT_SUBSCRIPTION, resume(None), command_id="resume"
    )
    assert (await _record(store)).status is EventSubscriptionStatus.EXHAUSTED
    assert await _waiting(store) == []
    await store.log.close()


async def test_a_cron_timer_waits_for_the_next_time_of_its_pattern(
    tmp_path: Path,
) -> None:
    store = await _store(tmp_path)
    await register(store, "watch", TimerCronSource(cron_expr="0 9 * * *"))
    nine, day = 9 * 3600.0, 24 * 3600.0
    assert await _waiting(store) == [nine]

    await store.run(
        EVENT_COMMANDS,
        FIRE_EVENT_TIMER,
        FireEventTimer(
            schedule_id=derive_event_schedule_id(_WATCH, FireOrdinal(1)),
            fired_at=OccurredAt(nine + 40.0),
            schedule_message_id=MessageId("schedule-fired"),
            event_message_id=MessageId("fired"),
            next_schedule_message_id=MessageId("next"),
        ),
        command_id="fire",
    )

    assert await _waiting(store) == [nine + day]
    fact = EventFired.model_validate((await _stated(store, "fired")).data)
    assert (fact.timer_due_at, fact.last_firing) == (nine + day, False)
    await store.log.close()
