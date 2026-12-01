"""Webhook delivery state and canonical Message construction."""

from enum import StrEnum, unique
from typing import NewType

from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_name import MessageName
from perdura.abi.plugin.webhook import (
    WEBHOOK_DELIVERY_RECEIVED,
    WebhookDeliveryReceived,
    WebhookEndpointId,
)
from perdura.primitive.identities import MessageId, OccurredAt, RuntimeComponentId
from pydantic import BaseModel, ConfigDict, Field

WebhookTargetId = NewType("WebhookTargetId", str)


@unique
class WebhookTargetOutcomeStatus(StrEnum):
    SUCCEEDED = "succeeded"
    FAILED = "failed"


class WebhookTargetOutcome(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    target_id: WebhookTargetId
    status: WebhookTargetOutcomeStatus
    attempt: int = Field(ge=1)
    error_type: str = ""
    error_message: str = ""


class WebhookDeliveryRecord(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    delivery: WebhookDeliveryReceived
    received_message_id: MessageId
    received_at: OccurredAt
    routed_message_id: MessageId | None = None
    effect_count: int = 0
    target_outcomes: tuple[WebhookTargetOutcome, ...] = ()

    def committed_message(self) -> Message:
        return webhook_message(
            WEBHOOK_DELIVERY_RECEIVED,
            self.received_message_id,
            self.received_at,
            self.delivery,
            content_authority=MessageAuthority.EXTERNAL,
        )


def bounded_endpoint_deliveries(
    deliveries: tuple[WebhookDeliveryRecord, ...],
    endpoint_id: WebhookEndpointId,
    limit: int,
) -> tuple[WebhookDeliveryRecord, ...]:
    matching = tuple(
        record for record in deliveries if record.delivery.endpoint_id == endpoint_id
    )
    overflow = len(matching) - limit
    if overflow <= 0:
        return deliveries
    drop_ids = frozenset(
        record.received_message_id
        for record in sorted(
            matching,
            key=lambda record: (
                float(record.received_at),
                str(record.received_message_id),
            ),
        )[:overflow]
    )
    return tuple(
        record for record in deliveries if record.received_message_id not in drop_ids
    )


def webhook_message(
    name: MessageName,
    message_id: MessageId,
    occurred_at: OccurredAt,
    payload: BaseModel,
    *,
    content_authority: MessageAuthority,
) -> Message:
    return Message(
        meta=MessageMeta(
            id=message_id,
            name=name,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                component_id=RuntimeComponentId("actor:backend"),
                content_authority=content_authority,
            ),
            at=occurred_at,
            caused_by=None,
        ),
        data=payload,
    )


__all__ = [
    "WebhookDeliveryRecord",
    "WebhookTargetId",
    "WebhookTargetOutcome",
    "WebhookTargetOutcomeStatus",
    "bounded_endpoint_deliveries",
    "webhook_message",
]
