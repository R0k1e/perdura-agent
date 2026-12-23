"""Deliver one event.fired fact to its subscription's owner.

Only a firing of a subscription without an action is delivered: a firing
with an action runs that action as a CodeRun, whose settlement is its own
input, so delivering the firing too would tell the owner twice.
"""

from __future__ import annotations

from perdura.abi.notice.message import (
    Message,
    require_closed_frozen_model_instance,
)
from perdura.abi.notice.message_visibility import (
    ContextBroadcastAudience,
    MessageVisibility,
    MessageVisibilityCondition,
    MessageVisibilityContext,
    OwnerContextAudience,
    WakeAlways,
)
from perdura.abi.plugin.events import (
    EventSourceValue,
    SubscriptionId,
)
from perdura.kernel.context.events.models import EventFired
from perdura.kernel.context.message_visibility_state import context_visibility_state


def _wake_fire(
    message: Message, *, location: str
) -> tuple[SubscriptionId, EventSourceValue, bool] | None:
    """The subscription and firing an event.fired without an action carries.

    Returns None for a firing that runs an action.
    """

    payload = require_closed_frozen_model_instance(
        message.data,
        model_type=EventFired,
        location=location,
    )
    if payload.action is not None:
        return None
    return (
        payload.subscription_id,
        payload.source,
        payload.last_firing,
    )


def _addresses_owner_task(
    message: Message,
    context: MessageVisibilityContext,
) -> bool:
    fired = _wake_fire(message, location="job.event_fired.admit")
    if fired is None:
        return False
    subscription_id = fired[0]
    state = context_visibility_state(context, location="job.event_fired.admit")
    owner_context_id = state.events.require(
        subscription_id
    ).subscription.owner_context_id
    return owner_context_id == context.context_id


EVENT_FIRED_VISIBILITY = MessageVisibility(
    audience=ContextBroadcastAudience(),
    admit=MessageVisibilityCondition(
        predicate=_addresses_owner_task,
        rule=(
            "Admits the Context that owns the fired subscription, only when "
            "the subscription has no action. A firing with an action runs it "
            "as a CodeRun, whose settlement is its own notice."
        ),
    ),
    wake=WakeAlways(),
)


# A missed-firings fact reaches its subscription's owner whatever the action,
# because no firing ran to report anything, and wakes it the way a firing does.
EVENT_TIMER_MISSED_VISIBILITY = MessageVisibility(
    audience=OwnerContextAudience(field="owner_context_id"),
    wake=WakeAlways(),
)


__all__ = [
    "EVENT_FIRED_VISIBILITY",
    "EVENT_TIMER_MISSED_VISIBILITY",
]
