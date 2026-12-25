"""Subscriptions: what a firing carries, what it follows and how one decodes.

Firing, arming, closing and filtering are proved on rows in
`unit/kernel/context/test_a_subscription_fires_on_rows.py` and
`unit/kernel/context/test_what_a_subscription_accepts_on_rows.py`.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.context_definitions import context_message_registry
from helpers.context_store import ContextStore, open_context_store
from helpers.conversation_rows import CONVERSATION_ROWS
from helpers.event_rows import EVENT_COMMANDS, register, whole_subscription
from hypothesis import given
from hypothesis import strategies as st
from perdura.abi.notice.message import Message
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.plugin.events import (
    CANCEL_EVENT_SUBSCRIPTION,
    FIRE_EVENT_TIMER,
    UPDATE_EVENT_SUBSCRIPTION,
    CancelEventSubscription,
    EventFunctionAction,
    EventSubscription,
    EventSubscriptionOrigin,
    EventSubscriptionStatus,
    FireEventTimer,
    FireOrdinal,
    SubscriptionHoldReason,
    SubscriptionId,
    TimerEverySource,
    UpdateEventSubscription,
)
from perdura.kernel.context.events.models import (
    EventSubscriptionRecord,
    EventSubscriptionUpdated,
    HeldSubscription,
    derive_event_schedule_id,
    event_action_id,
)
from perdura.kernel.context.rows import EVENT_OCCURRENCE, SUBSCRIPTION
from perdura.primitive.identities import ContextId, MessageId, OccurredAt

_OWNER_CONTEXT_ID = ContextId("owner-context")
_ACTION = EventFunctionAction(
    name="react", code="async def react(event):\n    return event\n"
)
_WATCH = SubscriptionId("watch")


def _subscription(
    action: EventFunctionAction | None = None,
    subscription_id: str = "subscription-1",
    owner_context_id: ContextId = _OWNER_CONTEXT_ID,
) -> EventSubscription:
    return EventSubscription(
        filesystem_source=None,
        origin=EventSubscriptionOrigin.AGENT,
        subscription_id=subscription_id,
        owner_context_id=owner_context_id,
        source=TimerEverySource(seconds=5.0, max_fires=2),
        action=action,
    )


async def _timer(tmp_path: Path) -> ContextStore:
    store = await open_context_store(tmp_path / "domain.db", *CONVERSATION_ROWS)
    await register(
        store, "watch", TimerEverySource(seconds=5.0, max_fires=2), action=_ACTION
    )
    return store


async def _record(store: ContextStore) -> EventSubscriptionRecord:
    held = await store.read(lambda rows: rows.get(SUBSCRIPTION, str(_WATCH)))
    assert held is not None
    return held


async def _stated(store: ContextStore, name: str) -> Message:
    found = await store.log.get(MessageId(name))
    assert found is not None
    return found[2]


async def _fire(store: ContextStore) -> None:
    await store.run(
        EVENT_COMMANDS,
        FIRE_EVENT_TIMER,
        FireEventTimer(
            schedule_id=derive_event_schedule_id(_WATCH, FireOrdinal(1)),
            fired_at=OccurredAt(16.0),
            event_message_id=MessageId("fired"),
        ),
        command_id="fire",
    )


def _cancel() -> CancelEventSubscription:
    return CancelEventSubscription(
        subscription_id=_WATCH,
        event_message_id=MessageId("cancelled"),
        occurred_at=OccurredAt(17.0),
    )


async def test_a_firing_carries_the_action_it_was_registered_with(
    tmp_path: Path,
) -> None:
    store = await _timer(tmp_path)

    await _fire(store)

    occurred = await store.read(lambda rows: rows.get(EVENT_OCCURRENCE, "fired"))
    assert occurred is not None and occurred.action == event_action_id(_ACTION)
    await store.log.close()


async def test_a_cancelled_timer_states_its_end_and_keeps_what_it_fired(
    tmp_path: Path,
) -> None:
    store = await _timer(tmp_path)
    await _fire(store)

    committed = await store.run(
        EVENT_COMMANDS, CANCEL_EVENT_SUBSCRIPTION, _cancel(), command_id="cancel"
    )

    assert committed.transaction is not None
    assert tuple(str(fact.meta.name) for fact in committed.transaction.facts) == (
        "event.subscription_cancelled",
    )
    record = await _record(store)
    assert record.fire_count == 1
    assert record.status is EventSubscriptionStatus.CANCELLED
    await store.log.close()


async def test_an_updated_timer_states_the_time_it_waits_for_now(
    tmp_path: Path,
) -> None:
    store = await _timer(tmp_path)
    held = (await _record(store)).subscription.subscription_id
    whole = await store.read(lambda rows: whole_subscription(rows, held))
    updated = whole.model_copy(update={"source": TimerEverySource(seconds=60.0)})

    await store.run(
        EVENT_COMMANDS,
        UPDATE_EVENT_SUBSCRIPTION,
        UpdateEventSubscription(
            subscription=updated,
            event_message_id=MessageId("updated"),
            occurred_at=OccurredAt(12.0),
        ),
        command_id="update",
    )

    fact = EventSubscriptionUpdated.model_validate(
        (await _stated(store, "updated")).data
    )
    record = await _record(store)
    assert record.subscription == HeldSubscription.of(updated)
    assert record.waits_until == fact.next_due_at == OccurredAt(72.0)
    await store.log.close()


def test_event_messages_are_internal() -> None:
    registry = context_message_registry()
    names = tuple(
        f"event.{kind}"
        for kind in (
            "subscription_registered",
            "subscription_updated",
            "subscription_cancelled",
            "subscription_resumed",
            "fired",
            "source_condition_failed",
            "timer_missed",
            "source_item_refused",
            "source_unavailable",
            "source_restored",
        )
    )

    for name in names:
        definition = registry.resolve_current(parse_message_name(name))
        assert str(definition.name) == name
        assert not hasattr(definition, "transform")


def test_every_subscription_status_is_reachable_from_one_record() -> None:
    subscription = _subscription()
    reported = {
        EventSubscriptionRecord(
            subscription=HeldSubscription.of(subscription),
            registered_message_id=MessageId("registered"),
            registered_at=OccurredAt(1.0),
            cancelled=cancelled,
            fire_count=fire_count,
        ).status
        for cancelled, fire_count in ((False, 0), (False, 2), (True, 0))
    }
    reported.add(
        EventSubscriptionRecord(
            subscription=HeldSubscription.of(_subscription(_ACTION)),
            registered_message_id=MessageId("registered-held"),
            registered_at=OccurredAt(1.0),
            hold=SubscriptionHoldReason.CONSECUTIVE_FAILURES,
        ).status
    )

    assert reported == frozenset(EventSubscriptionStatus)


@given(
    subscription=st.text(alphabet="abc012-_", min_size=1, max_size=20),
    ordinal=st.integers(min_value=1, max_value=1000),
)
def test_event_schedule_identity_is_deterministic(
    subscription: str, ordinal: int
) -> None:
    first = derive_event_schedule_id(SubscriptionId(subscription), FireOrdinal(ordinal))
    second = derive_event_schedule_id(
        SubscriptionId(subscription), FireOrdinal(ordinal)
    )

    assert first == second


def _stored_without_origin(subscription_id: str) -> dict[str, object]:
    stored = _subscription(subscription_id=subscription_id).model_dump(mode="json")
    del stored["origin"]
    return stored


def test_a_subscription_requires_its_recorded_origin() -> None:
    run_id = "run-1"
    runtime_ids = (
        f"event:instructions:context_shared:{run_id}",
        f"event:instructions:run_workdir:{run_id}:attempt-2",
    )

    for subscription_id in runtime_ids:
        with pytest.raises(ValueError, match="origin"):
            EventSubscription.model_validate(_stored_without_origin(subscription_id))
    with pytest.raises(ValueError, match="origin"):
        EventSubscription.model_validate(_stored_without_origin("event:0a1b2c"))


def test_a_subscription_without_a_name_decodes() -> None:
    stored = _subscription().model_dump(mode="json")
    assert stored["name"] is None
    decoded_null = EventSubscription.model_validate(stored)
    del stored["name"]
    decoded = EventSubscription.model_validate(stored)

    assert decoded_null.name is None
    assert decoded.name is None
    assert decoded.action is None
    assert decoded.source == _subscription().source


def test_a_stated_name_is_kept_apart_from_the_action() -> None:
    named = _subscription().model_copy(update={"name": "  Morning  "})

    decoded = EventSubscription.model_validate(named.model_dump(mode="json"))

    assert decoded.name == "Morning"
    assert decoded.action == named.action
    assert decoded.source == named.source


@pytest.mark.parametrize("name", ["", "   ", "two\nlines", "x" * 81])
def test_a_subscription_name_must_be_one_short_line(name: str) -> None:
    stored = _subscription().model_dump(mode="json")
    stored["name"] = name

    with pytest.raises(ValueError):
        EventSubscription.model_validate(stored)


def test_a_stated_origin_is_kept_whatever_the_id_is() -> None:
    stated = _subscription().model_copy(
        update={"origin": EventSubscriptionOrigin.RUNTIME}
    )

    decoded = EventSubscription.model_validate(stated.model_dump(mode="json"))

    assert decoded.origin is EventSubscriptionOrigin.RUNTIME
    assert decoded == stated
