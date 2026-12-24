"""Subscriptions of a stored Context, registered by the Command itself."""

from perdura.abi.plugin.events import (
    REGISTER_EVENT_SUBSCRIPTION,
    EventSubscription,
    EventSubscriptionOrigin,
    RegisterEventSubscription,
    RuntimeEventSourceSpec,
    SubscriptionId,
    TimerEventSource,
)
from perdura.kernel.context.events.firing_rows import FIRING_COMMANDS
from perdura.kernel.context.events.subscription_rows import SUBSCRIPTION_COMMANDS
from perdura.primitive.identities import MessageId, OccurredAt

from helpers.context_store import CONTEXT, ContextStore

EVENT_COMMANDS = {**FIRING_COMMANDS, **SUBSCRIPTION_COMMANDS}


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
            schedule_message_id=MessageId(f"{name}:timer")
            if isinstance(source, TimerEventSource)
            else None,
            occurred_at=OccurredAt(at),
        ),
        command_id=f"register-{name}",
    )
    return subscription.subscription_id
