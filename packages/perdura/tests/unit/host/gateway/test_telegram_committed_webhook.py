from __future__ import annotations

import pytest
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_name import parse_message_name
from perdura.kernel.instance.webhooks import (
    WebhookDeliveryReceived,
    WebhookEndpointConfig,
    WebhookEndpointId,
)
from perdura.plugins.builtin.telegram.committed_webhook import (
    TelegramCommittedWebhookIngressPlanner,
)
from perdura.primitive.identities import MessageId, OccurredAt, RuntimeComponentId


@pytest.mark.parametrize("connection_name", ("main", "primary/team:bot"))
def test_committed_telegram_delivery_plans_replayable_im_ingress(
    connection_name: str,
) -> None:
    endpoint = WebhookEndpointConfig(
        endpoint_id=WebhookEndpointId("im-telegram-main"),
        provider="telegram",
    )
    committed = Message(
        meta=MessageMeta(
            id=MessageId("delivery-message-1"),
            name=parse_message_name("webhook.delivery_received"),
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("actor:backend"),
            ),
            at=OccurredAt(1.0),
        ),
        data=WebhookDeliveryReceived(
            endpoint_id=endpoint.endpoint_id,
            delivery_id=None,
            event_name="telegram.webhook",
            payload={
                "update_id": 1,
                "message": {
                    "message_id": 5,
                    "from": {"id": 9, "first_name": "Bob"},
                    "chat": {"id": 100},
                    "text": "hello",
                },
            },
            headers=(),
        ),
    )

    intents = TelegramCommittedWebhookIngressPlanner().plan(
        endpoint, committed, connection_name=connection_name
    )

    assert len(intents) == 1
    intent = intents[0]
    assert intent.connection_name == connection_name
    assert intent.event.chat_id == "100"
    assert intent.event.text == "hello"


def test_committed_telegram_delivery_ignores_unsupported_update() -> None:
    endpoint = WebhookEndpointConfig(
        endpoint_id=WebhookEndpointId("im-telegram-main"),
        provider="telegram",
    )
    committed = Message(
        meta=MessageMeta(
            id=MessageId("delivery-message-2"),
            name=parse_message_name("webhook.delivery_received"),
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("actor:backend"),
            ),
            at=OccurredAt(2.0),
        ),
        data=WebhookDeliveryReceived(
            endpoint_id=endpoint.endpoint_id,
            delivery_id=None,
            event_name="telegram.webhook",
            payload={"update_id": 2, "edited_message": {}},
            headers=(),
        ),
    )

    assert (
        TelegramCommittedWebhookIngressPlanner().plan(
            endpoint, committed, connection_name="main"
        )
        == ()
    )


def test_committed_telegram_planner_ignores_other_providers() -> None:
    endpoint = WebhookEndpointConfig(
        endpoint_id=WebhookEndpointId("github-main"),
        provider="github",
    )
    committed = Message(
        meta=MessageMeta(
            id=MessageId("delivery-message-3"),
            name=parse_message_name("webhook.delivery_received"),
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("actor:backend"),
            ),
            at=OccurredAt(3.0),
        ),
        data=WebhookDeliveryReceived(
            endpoint_id=endpoint.endpoint_id,
            delivery_id=None,
            event_name="github.webhook",
            payload={"event": "push"},
            headers=(),
        ),
    )

    assert (
        TelegramCommittedWebhookIngressPlanner().plan(
            endpoint, committed, connection_name="main"
        )
        == ()
    )
