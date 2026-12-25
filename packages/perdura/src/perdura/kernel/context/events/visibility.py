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
    MessageVisibility,
    MessageVisibilityCondition,
    MessageVisibilityContext,
    WakeAlways,
)
from perdura.kernel.context.events.models import EventFired


def _runs_no_action(message: Message, context: MessageVisibilityContext) -> bool:
    del context
    fired = require_closed_frozen_model_instance(
        message.data, model_type=EventFired, location="context.event_fired.admit"
    )
    return fired.action is None


EVENT_FIRED_VISIBILITY = MessageVisibility(
    inbox=True,
    admit=MessageVisibilityCondition(
        predicate=_runs_no_action,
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
    inbox=False,
    wake=WakeAlways(),
)


__all__ = [
    "EVENT_FIRED_VISIBILITY",
    "EVENT_TIMER_MISSED_VISIBILITY",
]
