"""Subscriptions of a stored Context, registered by the Command itself."""

from perdura.abi.plugin.events import (
    REGISTER_EVENT_SUBSCRIPTION,
    EventSubscription,
    EventSubscriptionOrigin,
    RegisterEventSubscription,
    RuntimeEventSourceSpec,
    SubscriptionId,
)
from perdura.kernel.context.events.firing_rows import FIRING_COMMANDS
from perdura.kernel.context.events.models import EventSubscriptionRecord
from perdura.kernel.context.events.occurrences import EventOccurrence
from perdura.kernel.context.events.registration import held_action
from perdura.kernel.context.events.subscription_rows import SUBSCRIPTION_COMMANDS
from perdura.kernel.context.rows import EVENT_OCCURRENCE, SUBSCRIPTION
from perdura.kernel.messaging.rows import RowReader
from perdura.primitive.identities import MessageId, OccurredAt

from helpers.context_store import CONTEXT, ContextStore

EVENT_COMMANDS = {**FIRING_COMMANDS, **SUBSCRIPTION_COMMANDS}


def waiting_timers(rows: RowReader) -> tuple[EventSubscriptionRecord, ...]:
    """The subscriptions whose timer waits for a time."""

    return tuple(
        record for record in rows.all(SUBSCRIPTION) if record.waits_until is not None
    )


async def register(
    store: ContextStore,
    name: str,
    source: RuntimeEventSourceSpec,
    /,
    *,
    at: float = 10.0,
    **fields: object,
) -> SubscriptionId:
    """An Agent subscribes to `source`; a timer then waits for its first time."""

    subscription = EventSubscription.model_validate(
        {
            "subscription_id": SubscriptionId(name),
            "owner_context_id": CONTEXT,
            "source": source,
            "filesystem_source": None,
            "origin": EventSubscriptionOrigin.AGENT,
            **fields,
        }
    )
    await store.run(
        EVENT_COMMANDS,
        REGISTER_EVENT_SUBSCRIPTION,
        RegisterEventSubscription(
            subscription=subscription,
            event_message_id=MessageId(f"{name}:registered"),
            occurred_at=OccurredAt(at),
        ),
        command_id=f"register-{name}",
    )
    return subscription.subscription_id


def waiting_callbacks(rows: RowReader) -> tuple[EventOccurrence, ...]:
    """The firings whose code has not been submitted, of paused ones too."""

    return rows.where(EVENT_OCCURRENCE, "waits", "1")


def whole_subscription(
    rows: RowReader, subscription_id: SubscriptionId
) -> EventSubscription:
    """A stored subscription as a caller gives it, with its function."""

    record = rows.get(SUBSCRIPTION, str(subscription_id))
    assert record is not None
    held = record.subscription
    return EventSubscription.model_validate(
        {**dict(held), "action": held_action(rows, held.action)}
    )
