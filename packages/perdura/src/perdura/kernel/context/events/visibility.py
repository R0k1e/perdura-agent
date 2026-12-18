"""Deliver one event.fired fact to its subscription's owner.

Only a firing of a subscription without an action is delivered: a firing
with an action runs that action as a CodeRun, whose settlement is its own
input, so delivering the firing too would tell the owner twice.
"""

from __future__ import annotations

from typing import Annotated

from perdura.abi.notice.agent_context import TimezonePolicy
from perdura.abi.notice.message import (
    ExternalProtocolData,
    Message,
    require_closed_frozen_model_instance,
)
from perdura.abi.notice.message_transform import (
    AgentViewContext,
    AgentVisibleMessageProjection,
    normalize_agent_visible_data,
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
    event_firing_facts,
)
from perdura.abi.temporal import render_iso_timestamp
from perdura.kernel.context.events.models import EventFired, EventTimerMissed
from perdura.kernel.context.message_visibility_state import context_visibility_state
from pydantic import BaseModel, ConfigDict, Field, JsonValue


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


class EventFiredNoticeProjection(BaseModel):
    """The Agent-visible shape of one event.fired without an action.

    The fired subscription's id, the value its handle carries as
    ``subscription_id``, and the facts of the firing as
    ``event_firing_facts`` states them. ``subscription_ended`` is present, and
    true, only on the firing after which the subscription never fires again.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    subscription_id: SubscriptionId
    subscription: str | None = None
    event: Annotated[
        JsonValue,
        ExternalProtocolData(protocol="event.firing.facts"),
    ]
    subscription_ended: bool = Field(default=False, exclude_if=lambda value: not value)


class EventFiredNoticePresentation:
    def __call__(
        self,
        message: Message,
        context: AgentViewContext,
    ) -> AgentVisibleMessageProjection:
        fired = _wake_fire(message, location="job.event_fired.projection")
        if fired is None:
            raise ValueError(
                "EventFiredNoticePresentation: expected an event.fired without "
                "an action -- EVENT_FIRED_VISIBILITY's admit predicate refuses "
                "any other firing before this projector runs"
            )
        subscription_id, source, last_firing = fired
        facts = event_firing_facts(source)
        timezone = context.timezone_policy
        for key in ("fired_at", "occurred_at"):
            value = facts.get(key)
            if isinstance(value, int | float):
                facts[key] = render_iso_timestamp(
                    float(value),
                    timezone_name=timezone.user_timezone
                    if isinstance(timezone, TimezonePolicy)
                    else None,
                )
        facts.pop("schedule_id", None)
        projection = EventFiredNoticeProjection(
            subscription_id=subscription_id,
            subscription=next(
                (
                    name.public_path
                    for name in context.handle_names
                    if name.identity_value("subscription_id") == str(subscription_id)
                ),
                None,
            ),
            event=facts,
            subscription_ended=last_firing,
        )
        return AgentVisibleMessageProjection(
            data=normalize_agent_visible_data(projection)
        )


# A missed-firings fact reaches its subscription's owner whatever the action,
# because no firing ran to report anything, and wakes it the way a firing does.
EVENT_TIMER_MISSED_VISIBILITY = MessageVisibility(
    audience=OwnerContextAudience(field="owner_context_id"),
    wake=WakeAlways(),
)


class EventTimerMissedProjection(BaseModel):
    """The Agent-visible shape of one event.timer_missed.

    The subscription, how many of its firings passed unfired while the Host
    was stopped or the computer slept, the first and last of those instants,
    and the next regular time it fires at. ``subscription_ended`` is present,
    and true, only when nothing fires after the missed ones.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    subscription_id: SubscriptionId
    subscription: str | None = None
    missed_firings: int
    first_missed_at: str
    last_missed_at: str
    next_fire_at: str | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    subscription_ended: bool = Field(default=False, exclude_if=lambda value: not value)


class EventTimerMissedPresentation:
    def __call__(
        self,
        message: Message,
        context: AgentViewContext,
    ) -> AgentVisibleMessageProjection:
        missed = require_closed_frozen_model_instance(
            message.data,
            model_type=EventTimerMissed,
            location="job.event_timer_missed.projection",
        )
        timezone = context.timezone_policy
        timezone_name = (
            timezone.user_timezone if isinstance(timezone, TimezonePolicy) else None
        )

        def instant(value: float) -> str:
            return render_iso_timestamp(value, timezone_name=timezone_name)

        projection = EventTimerMissedProjection(
            subscription_id=missed.subscription_id,
            subscription=next(
                (
                    name.public_path
                    for name in context.handle_names
                    if name.identity_value("subscription_id")
                    == str(missed.subscription_id)
                ),
                None,
            ),
            missed_firings=missed.missed_count,
            first_missed_at=instant(float(missed.first_missed_at)),
            last_missed_at=instant(float(missed.last_missed_at)),
            next_fire_at=(
                None
                if missed.next_due_at is None
                else instant(float(missed.next_due_at))
            ),
            subscription_ended=missed.next_due_at is None,
        )
        return AgentVisibleMessageProjection(
            data=normalize_agent_visible_data(projection)
        )


__all__ = [
    "EVENT_FIRED_VISIBILITY",
    "EVENT_TIMER_MISSED_VISIBILITY",
    "EventFiredNoticePresentation",
    "EventFiredNoticeProjection",
    "EventTimerMissedPresentation",
    "EventTimerMissedProjection",
]
