"""A msg-action event.fired notice names its subscription and states its firing.

The Agent holds that subscription as a handle whose ``subscription_id`` field
is the id it must name in a wait condition
(WAIT-VIEW-007). The
projected payload is what the condition reads as ``message.gist``, so it must
carry that same id next to the text. Beside them it carries the facts of the
firing, the projection a task action's argument is built from.
"""

from __future__ import annotations

from datetime import datetime

import pytest
from helpers.json_narrowing import as_dict, as_list
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_transform import AgentViewContext
from perdura.abi.plugin.events import (
    EventSourceValue,
    EventSubscription,
    EventSubscriptionOrigin,
    FileChangeKind,
    FileEventValue,
    FireOrdinal,
    MsgActionSpec,
    SubscriptionId,
    TimerEventValue,
    TimerEverySource,
    WebhookEventValue,
    event_firing_facts,
    event_task_argument,
)
from perdura.abi.plugin.webhook import WebhookHeader
from perdura.kernel.context.events.messages import EVENT_FIRED
from perdura.kernel.context.events.models import EventFired
from perdura.kernel.context.events.visibility import EventFiredNoticePresentation
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    RuntimeComponentId,
    ScheduleId,
)
from perdura.primitive.text import MAILBOX_ITEM_TEXT_CHAR_LIMIT

_TIMER_FIRING = TimerEventValue(
    schedule_id=ScheduleId("event:subscription-1:1"),
    fired_at=OccurredAt(15.0),
    fire_ordinal=FireOrdinal(1),
)
_FILE_FIRING = FileEventValue(
    path="inbox/hit.txt",
    change=FileChangeKind.CREATED,
    occurred_at=OccurredAt(15.0),
)
_SENDER_BODY = {"pull_request": {"number": 7}}


def _webhook_firing(content_type: str = "application/json") -> WebhookEventValue:
    return WebhookEventValue(
        endpoint_id="deploy-hook",
        event_name="pull_request",
        headers=(
            WebhookHeader(name="content-type", value=content_type),
            WebhookHeader(name="x-github-delivery", value="delivery-1"),
        ),
        payload=_SENDER_BODY,
        occurred_at=OccurredAt(15.0),
    )


def _fired_message(
    subscription: EventSubscription, source: EventSourceValue = _TIMER_FIRING
) -> Message:
    return Message(
        meta=MessageMeta(
            id=MessageId("fired"),
            name=EVENT_FIRED,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("actor:context:event"),
            ),
            at=OccurredAt(15.0),
        ),
        data=EventFired(
            subscription_id=subscription.subscription_id,
            source=source,
            action=subscription.action,
        ),
    )


def _subscription(subscription_id: str, text: str) -> EventSubscription:
    return EventSubscription(
        filesystem_source=None,
        origin=EventSubscriptionOrigin.AGENT,
        subscription_id=SubscriptionId(subscription_id),
        owner_context_id=ContextId("task-owner"),
        source=TimerEverySource(seconds=5.0, max_fires=2),
        action=MsgActionSpec(text=text),
    )


def test_a_msg_fire_projects_its_subscription_id_and_text() -> None:
    subscription = _subscription("subscription-7", "wake up")

    projected = EventFiredNoticePresentation()(
        _fired_message(subscription), AgentViewContext()
    )

    assert projected.data["subscription_id"] == "subscription-7"
    assert projected.data["text"] == "wake up"
    event = as_dict(projected.data["event"], description="timer event")
    assert event["kind"] == "timer"
    assert event["fire_ordinal"] == 1
    fired_at = event["fired_at"]
    assert isinstance(fired_at, str)
    assert datetime.fromisoformat(fired_at).timestamp() == 15


def test_two_subscriptions_with_the_same_text_project_different_ids() -> None:
    first = EventFiredNoticePresentation()(
        _fired_message(_subscription("subscription-1", "tick")), AgentViewContext()
    )
    second = EventFiredNoticePresentation()(
        _fired_message(_subscription("subscription-2", "tick")), AgentViewContext()
    )

    assert first.data["text"] == second.data["text"]
    assert first.data["subscription_id"] != second.data["subscription_id"]


@pytest.mark.parametrize(
    "firing", [_TIMER_FIRING, _FILE_FIRING, _webhook_firing()], ids=lambda f: f.kind
)
def test_the_owner_reads_what_a_task_action_reads_less_what_the_sender_wrote(
    firing: EventSourceValue,
) -> None:
    projected = EventFiredNoticePresentation()(
        _fired_message(_subscription("subscription-1", "tick"), firing),
        AgentViewContext(),
    )

    event = as_dict(projected.data["event"], description="event firing")
    assert event["kind"] == firing.kind.value
    timestamp = event.get("fired_at", event.get("occurred_at"))
    assert isinstance(timestamp, str)
    assert datetime.fromisoformat(timestamp).second == 15


def test_a_file_firing_states_its_path_and_change() -> None:
    assert event_firing_facts(_FILE_FIRING) == {
        "kind": "file",
        "path": "inbox/hit.txt",
        "change": "created",
        "occurred_at": 15.0,
    }


def test_a_webhook_firing_includes_the_sender_body() -> None:
    facts = event_firing_facts(_webhook_firing())

    assert facts == {
        "kind": "webhook",
        "endpoint_id": "deploy-hook",
        "event_name": "pull_request",
        "payload": _SENDER_BODY,
        "headers": [
            {"name": "content-type", "value": "application/json"},
            {"name": "x-github-delivery", "value": "delivery-1"},
        ],
        "occurred_at": 15.0,
    }
    assert event_task_argument(_webhook_firing())["payload"] == _SENDER_BODY


def test_a_value_longer_than_the_mailbox_bound_is_projected_whole() -> None:
    long_value = "x" * (MAILBOX_ITEM_TEXT_CHAR_LIMIT + 1)

    projected = EventFiredNoticePresentation()(
        _fired_message(
            _subscription("subscription-1", "tick"), _webhook_firing(long_value)
        ),
        AgentViewContext(),
    )

    event = as_dict(projected.data["event"], description="event.fired event")
    assert {"name": "content-type", "value": long_value} in as_list(
        event["headers"], description="event headers"
    )
