"""Deliver one event.fired fact to its subscription's owner Task.

events.action.msg's own tool documentation has always promised this route;
no visibility declaration ever implemented it (EFT-001).
action.task and
action.code are excluded: each already produces its own downstream notice (a
created child Task, or an executed code dispatch), so admitting event.fired
to their owner Tasks too would duplicate that notice rather than complete a
missing one.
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
    WakeWhen,
)
from perdura.abi.plugin.events import (
    EventSourceValue,
    MsgActionSpec,
    SubscriptionId,
    event_firing_facts,
)
from perdura.abi.temporal import render_iso_timestamp
from perdura.kernel.context.events.models import EventFired, EventTimerMissed
from perdura.kernel.context.handle_ready_wake import input_wakes_owner
from perdura.kernel.context.message_visibility_state import context_visibility_state
from pydantic import BaseModel, ConfigDict, Field, JsonValue


def _msg_action_fire(
    message: Message, *, location: str
) -> tuple[SubscriptionId, MsgActionSpec, EventSourceValue, bool] | None:
    """The subscription, action and firing a msg-action event.fired carries, or None.

    Returns None for any other action kind, narrowing the return type instead
    of leaving a caller to re-check ``isinstance`` with an ``assert``.
    """

    payload = require_closed_frozen_model_instance(
        message.data,
        model_type=EventFired,
        location=location,
    )
    if not isinstance(payload.action, MsgActionSpec):
        return None
    return (
        payload.subscription_id,
        payload.action,
        payload.source,
        payload.last_firing,
    )


def _addresses_owner_task(
    message: Message,
    context: MessageVisibilityContext,
) -> bool:
    fired = _msg_action_fire(message, location="job.event_fired.admit")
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
            "Admits the Task that owns the fired subscription, only when the "
            "fired action is msg. action.task and action.code already produce "
            "their own downstream notice (a created child Task, or an "
            "executed code dispatch) and never admit here."
        ),
    ),
    wake=WakeWhen(
        condition=MessageVisibilityCondition(
            predicate=input_wakes_owner,
            rule="A subscribed firing covered by an active wait wakes when every awaited input is ready.",
        )
    ),
)


class EventFiredNoticeProjection(BaseModel):
    """The Agent-visible shape of one msg-action event.fired.

    The fired subscription's id, the value its handle carries as
    ``subscription_id``; the action's text; and the facts of the firing as
    ``event_firing_facts`` states them. No action-kind discriminator reaches
    this projection -- the admit predicate above already narrowed delivery to
    the msg case. A wait condition names the subscription through this id
    (``message.gist.subscription_id``). ``subscription_ended`` is present, and
    true, only on the firing after which the subscription never fires again.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    subscription_id: SubscriptionId
    subscription: str | None = None
    text: str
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
        fired = _msg_action_fire(message, location="job.event_fired.projection")
        if fired is None:
            raise ValueError(
                "EventFiredNoticePresentation: expected a msg-action event.fired "
                "-- EVENT_FIRED_VISIBILITY's admit predicate should have refused "
                "any other action kind before this projector ever runs"
            )
        subscription_id, action, source, last_firing = fired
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
            text=action.text,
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
    wake=WakeWhen(
        condition=MessageVisibilityCondition(
            predicate=input_wakes_owner,
            rule="Missed timer firings covered by an active wait wake when every awaited input is ready.",
        )
    ),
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
