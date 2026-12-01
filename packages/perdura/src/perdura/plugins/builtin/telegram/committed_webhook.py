"""Pure planner for replayable committed Telegram webhook delivery."""

from __future__ import annotations

from perdura.abi.notice.message import Message, revalidate_closed_frozen_model
from perdura.abi.plugin.gateway import CommittedIMIngressIntent
from perdura.abi.plugin.webhook import (
    WEBHOOK_DELIVERY_RECEIVED,
    WebhookDeliveryReceived,
    WebhookEndpointPort,
)
from perdura.plugins.builtin.telegram.adapter import (
    parse_telegram_callback_query,
    parse_telegram_update,
)

_PROVIDER = "telegram"


class TelegramCommittedWebhookIngressPlanner:
    """Parse only committed Telegram data; perform no I/O or target lookup."""

    def plan(
        self,
        endpoint: WebhookEndpointPort,
        committed: Message,
        *,
        connection_name: str,
        agent_identity: str = "",
    ) -> tuple[CommittedIMIngressIntent, ...]:
        if endpoint.provider != _PROVIDER:
            return ()
        if not connection_name.strip():
            raise ValueError(
                "Telegram webhook requires its captured profile connection name"
            )
        if committed.meta.name != WEBHOOK_DELIVERY_RECEIVED:
            raise ValueError(
                "TelegramCommittedWebhookIngressPlanner.plan: expected committed "
                f"webhook.delivery_received; name={committed.meta.name!r}"
            )
        payload = revalidate_closed_frozen_model(
            committed.data,
            model_type=WebhookDeliveryReceived,
            location="TelegramCommittedWebhookIngressPlanner.plan",
        )
        if payload.endpoint_id != endpoint.endpoint_id:
            raise ValueError(
                "TelegramCommittedWebhookIngressPlanner.plan: endpoint mismatch; "
                f"configured={endpoint.endpoint_id!r} "
                f"committed={payload.endpoint_id!r}"
            )
        if not isinstance(payload.payload, dict):
            raise ValueError(
                "TelegramCommittedWebhookIngressPlanner.plan: committed payload "
                "must be an object"
            )
        update = {str(key): value for key, value in payload.payload.items()}
        callback = update.get("callback_query")
        event = (
            parse_telegram_callback_query(
                {str(key): value for key, value in callback.items()}
            )
            if isinstance(callback, dict)
            else parse_telegram_update(update, agent_identity=agent_identity)
        )
        if event is None:
            return ()
        return (
            CommittedIMIngressIntent(
                connection_name=connection_name,
                event=event,
            ),
        )


__all__ = [
    "TelegramCommittedWebhookIngressPlanner",
]
