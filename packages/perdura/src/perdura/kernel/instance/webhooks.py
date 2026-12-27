"""Instance-owned webhook endpoint and delivery authority."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from perdura.kernel.instance.rows import InstanceTransaction

from perdura.abi.notice.message import (
    MessageAuthority,
)
from perdura.abi.notice.message_name import MessageName, parse_message_name
from perdura.abi.plugin.webhook import (
    WEBHOOK_DELIVERY_RECEIVED,
    WebhookDeliveryId,
    WebhookDeliveryReceived,
    WebhookEndpointId,
    WebhookHeader,
    WebhookIMSource,
    WebhookSecretRef,
)
from perdura.primitive.identities import (
    CommandName,
    MessageId,
    OccurredAt,
)
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    model_validator,
)

from .webhook_delivery_commands import (
    MarkWebhookDeliveryRouted,
    ReceiveWebhookDelivery,
    RecordWebhookTargetOutcome,
    WebhookAuthKind,
    WebhookDeliveryRouted,
    WebhookEndpointConfig,
    WebhookEndpointRegistered,
    WebhookEndpointRemoved,
    WebhookEventTarget,
    WebhookTargetOutcomeRecorded,
    refuse_register_webhook_endpoint,
)
from .webhook_delivery_state import (
    WebhookDeliveryRecord,
)

REGISTER_WEBHOOK_ENDPOINT = CommandName("webhook.register_endpoint")
REMOVE_WEBHOOK_ENDPOINT = CommandName("webhook.remove_endpoint")
RECEIVE_WEBHOOK_DELIVERY = CommandName("webhook.receive_delivery")
MARK_WEBHOOK_DELIVERY_ROUTED = CommandName("webhook.mark_delivery_routed")
RECORD_WEBHOOK_TARGET_OUTCOME = CommandName("webhook.record_target_outcome")
ATTACH_WEBHOOK_EVENT_TARGET = CommandName("webhook.attach_event_target")
DETACH_WEBHOOK_EVENT_TARGET = CommandName("webhook.detach_event_target")

WEBHOOK_ENDPOINT_REGISTERED: MessageName = parse_message_name(
    "webhook.endpoint_registered"
)
WEBHOOK_ENDPOINT_REMOVED: MessageName = parse_message_name("webhook.endpoint_removed")
WEBHOOK_DELIVERY_ROUTED: MessageName = parse_message_name("webhook.delivery_routed")
WEBHOOK_TARGET_OUTCOME_RECORDED: MessageName = parse_message_name(
    "webhook.target_outcome_recorded"
)
WEBHOOK_EVENT_TARGET_ATTACHED: MessageName = parse_message_name(
    "webhook.event_target_attached"
)
WEBHOOK_EVENT_TARGET_DETACHED: MessageName = parse_message_name(
    "webhook.event_target_detached"
)


class AttachWebhookEventTarget(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    endpoint_id: WebhookEndpointId
    target: WebhookEventTarget
    message_id: MessageId
    occurred_at: OccurredAt


class DetachWebhookEventTarget(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    endpoint_id: WebhookEndpointId
    target: WebhookEventTarget
    message_id: MessageId
    occurred_at: OccurredAt


class WebhookEndpointRecord(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    config: WebhookEndpointConfig
    registered_message_id: MessageId
    targets_changed_by: MessageId | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class InstanceWebhookState(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    endpoints: tuple[WebhookEndpointRecord, ...] = ()
    deliveries: tuple[WebhookDeliveryRecord, ...] = ()

    @model_validator(mode="after")
    def _validate_delivery_index(self) -> InstanceWebhookState:
        message_ids = tuple(item.received_message_id for item in self.deliveries)
        if len(message_ids) != len(frozenset(message_ids)):
            raise ValueError(
                "InstanceWebhookState.deliveries requires unique received_message_id"
            )
        provider_ids = tuple(
            (
                item.delivery.endpoint_id,
                item.delivery.delivery_id,
                item.delivery.im_source.account.model_dump_json()
                if item.delivery.im_source is not None
                else "",
            )
            for item in self.deliveries
            if item.delivery.delivery_id is not None
        )
        if len(provider_ids) != len(frozenset(provider_ids)):
            raise ValueError(
                "InstanceWebhookState.deliveries requires unique non-null "
                "endpoint delivery identities"
            )
        return self

    def endpoint(self, endpoint_id: WebhookEndpointId) -> WebhookEndpointRecord | None:
        return next(
            (
                record
                for record in self.endpoints
                if record.config.endpoint_id == endpoint_id
            ),
            None,
        )

    def delivery(self, received_message_id: MessageId) -> WebhookDeliveryRecord | None:
        return next(
            (
                record
                for record in self.deliveries
                if record.received_message_id == received_message_id
            ),
            None,
        )

    def has_delivery(
        self,
        endpoint_id: WebhookEndpointId,
        delivery_id: WebhookDeliveryId,
        im_source: WebhookIMSource | None = None,
    ) -> bool:
        return any(
            record.delivery.endpoint_id == endpoint_id
            and record.delivery.delivery_id == delivery_id
            and (
                (
                    record.delivery.im_source.account
                    if record.delivery.im_source is not None
                    else None
                )
                == (im_source.account if im_source is not None else None)
            )
            for record in self.deliveries
        )


class RegisterWebhookEndpoint(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    config: WebhookEndpointConfig
    message_id: MessageId
    occurred_at: OccurredAt
    owner_endpoint_limit: int = Field(default=8, ge=1)


class RemoveWebhookEndpoint(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    endpoint_id: WebhookEndpointId
    message_id: MessageId
    occurred_at: OccurredAt


class WebhookEventTargetAttached(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    endpoint_id: WebhookEndpointId
    target: WebhookEventTarget


class WebhookEventTargetDetached(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    endpoint_id: WebhookEndpointId
    target: WebhookEventTarget


def _require_endpoint(
    tx: InstanceTransaction, endpoint_id: WebhookEndpointId
) -> WebhookEndpointRecord:
    endpoint = tx.rows.webhooks.endpoint(endpoint_id)
    if endpoint is None:
        raise ValueError(
            f"webhook endpoint is not registered; endpoint_id={endpoint_id!r}"
        )
    return endpoint


def _require_delivery(
    tx: InstanceTransaction, received_message_id: MessageId
) -> WebhookDeliveryRecord:
    delivery = tx.rows.webhooks.delivery(received_message_id)
    if delivery is None:
        raise ValueError(
            "webhook delivery does not exist; "
            f"received_message_id={received_message_id!r}"
        )
    return delivery


def register_webhook_endpoint(
    tx: InstanceTransaction, data: RegisterWebhookEndpoint
) -> None:
    endpoints = tx.rows.webhooks.endpoints
    refuse_register_webhook_endpoint(
        data.config,
        taken_endpoint_ids=frozenset(record.config.endpoint_id for record in endpoints),
        owned=tuple(
            record.config
            for record in endpoints
            if record.config.owner_context_id == data.config.owner_context_id
        ),
        owner_endpoint_limit=data.owner_endpoint_limit,
    )
    tx.put(
        WebhookEndpointRecord(config=data.config, registered_message_id=data.message_id)
    )
    tx.fact(WEBHOOK_ENDPOINT_REGISTERED, WebhookEndpointRegistered(config=data.config))


def remove_webhook_endpoint(
    tx: InstanceTransaction, data: RemoveWebhookEndpoint
) -> None:
    tx.delete(
        _require_endpoint(tx, data.endpoint_id),
        *(
            record
            for record in tx.rows.webhooks.deliveries
            if record.delivery.endpoint_id == data.endpoint_id
        ),
    )
    tx.fact(
        WEBHOOK_ENDPOINT_REMOVED, WebhookEndpointRemoved(endpoint_id=data.endpoint_id)
    )


def receive_webhook_delivery(
    tx: InstanceTransaction, data: ReceiveWebhookDelivery
) -> None:
    config = _require_endpoint(tx, data.endpoint_id).config
    if config.profile_id is not None:
        source = data.im_source
        if (
            source is None
            or config.im_account is None
            or source.profile.profile_id != config.profile_id
            or source.profile.platform != config.provider
            or source.account != config.im_account
            or source.credential_binding != config.credential_binding
        ):
            raise ValueError(
                "IM webhook delivery has no verified receive-time account snapshot"
            )
    elif data.im_source is not None:
        raise ValueError("Generic webhook cannot claim an IM source")
    if data.delivery_id is not None and tx.rows.webhooks.has_delivery(
        data.endpoint_id, data.delivery_id, data.im_source
    ):
        raise ValueError(
            "webhook delivery id is already committed; "
            f"endpoint_id={data.endpoint_id!r} delivery_id={data.delivery_id!r}"
        )
    received = WebhookDeliveryReceived(
        endpoint_id=data.endpoint_id,
        delivery_id=data.delivery_id,
        event_name=data.event_name,
        payload=data.payload,
        headers=data.headers,
        im_source=data.im_source,
    )
    tx.put(
        WebhookDeliveryRecord(
            delivery=received,
            received_message_id=data.message_id,
            received_at=data.occurred_at,
        )
    )
    tx.fact(WEBHOOK_DELIVERY_RECEIVED, received, authority=MessageAuthority.EXTERNAL)


def mark_webhook_delivery_routed(
    tx: InstanceTransaction, data: MarkWebhookDeliveryRouted
) -> None:
    """Record the routing, drop the routed payload and the oldest deliveries."""

    record = _require_delivery(tx, data.received_message_id)
    if record.routed_message_id is not None:
        raise ValueError(
            "webhook delivery is already routed; "
            f"received_message_id={data.received_message_id!r}"
        )
    tx.put(
        record.model_copy(
            update={
                "routed_message_id": data.message_id,
                "effect_count": data.effect_count,
                "delivery": record.delivery.model_copy(update={"payload": None}),
            }
        )
    )
    kept = sorted(
        (
            item
            for item in tx.rows.webhooks.deliveries
            if item.delivery.endpoint_id == record.delivery.endpoint_id
        ),
        key=lambda item: (float(item.received_at), str(item.received_message_id)),
    )
    tx.delete(*kept[: max(0, len(kept) - data.delivery_record_limit)])
    tx.fact(
        WEBHOOK_DELIVERY_ROUTED,
        WebhookDeliveryRouted(
            received_message_id=data.received_message_id,
            effect_count=data.effect_count,
            delivery_record_limit=data.delivery_record_limit,
        ),
    )


def record_webhook_target_outcome(
    tx: InstanceTransaction, data: RecordWebhookTargetOutcome
) -> None:
    record = _require_delivery(tx, data.received_message_id)
    if any(item.target_id == data.outcome.target_id for item in record.target_outcomes):
        raise ValueError(
            "webhook target outcome is already terminal; "
            f"received_message_id={data.received_message_id!r} "
            f"target_id={data.outcome.target_id!r}"
        )
    outcomes = sorted(
        (*record.target_outcomes, data.outcome), key=lambda item: str(item.target_id)
    )
    tx.put(record.model_copy(update={"target_outcomes": tuple(outcomes)}))
    tx.fact(
        WEBHOOK_TARGET_OUTCOME_RECORDED,
        WebhookTargetOutcomeRecorded(
            received_message_id=data.received_message_id, outcome=data.outcome
        ),
    )


def attach_webhook_event_target(
    tx: InstanceTransaction, data: AttachWebhookEventTarget
) -> None:
    endpoint = _require_endpoint(tx, data.endpoint_id)
    if data.target in endpoint.config.targets:
        raise ValueError(
            "webhook target attach is already committed; "
            f"endpoint_id={data.endpoint_id!r} target={data.target!r}"
        )
    targets = (*endpoint.config.targets, data.target)
    tx.put(_with_targets(endpoint, targets, data.message_id))
    tx.fact(
        WEBHOOK_EVENT_TARGET_ATTACHED,
        WebhookEventTargetAttached(endpoint_id=data.endpoint_id, target=data.target),
    )


def detach_webhook_event_target(
    tx: InstanceTransaction, data: DetachWebhookEventTarget
) -> None:
    endpoint = _require_endpoint(tx, data.endpoint_id)
    targets = tuple(item for item in endpoint.config.targets if item != data.target)
    if targets == endpoint.config.targets:
        raise ValueError(
            "webhook target detach is not committed; "
            f"endpoint_id={data.endpoint_id!r} target={data.target!r}"
        )
    tx.put(_with_targets(endpoint, targets, data.message_id))
    tx.fact(
        WEBHOOK_EVENT_TARGET_DETACHED,
        WebhookEventTargetDetached(endpoint_id=data.endpoint_id, target=data.target),
    )


def _with_targets(
    endpoint: WebhookEndpointRecord,
    targets: tuple[WebhookEventTarget, ...],
    message_id: MessageId,
) -> WebhookEndpointRecord:
    config = endpoint.config.model_copy(update={"targets": targets})
    return endpoint.model_copy(
        update={"config": config, "targets_changed_by": message_id}
    )


__all__ = [
    "ATTACH_WEBHOOK_EVENT_TARGET",
    "DETACH_WEBHOOK_EVENT_TARGET",
    "MARK_WEBHOOK_DELIVERY_ROUTED",
    "RECEIVE_WEBHOOK_DELIVERY",
    "RECORD_WEBHOOK_TARGET_OUTCOME",
    "REGISTER_WEBHOOK_ENDPOINT",
    "REMOVE_WEBHOOK_ENDPOINT",
    "WEBHOOK_DELIVERY_RECEIVED",
    "WEBHOOK_DELIVERY_ROUTED",
    "WEBHOOK_ENDPOINT_REGISTERED",
    "WEBHOOK_ENDPOINT_REMOVED",
    "WEBHOOK_EVENT_TARGET_ATTACHED",
    "WEBHOOK_EVENT_TARGET_DETACHED",
    "WEBHOOK_TARGET_OUTCOME_RECORDED",
    "AttachWebhookEventTarget",
    "DetachWebhookEventTarget",
    "InstanceWebhookState",
    "MarkWebhookDeliveryRouted",
    "ReceiveWebhookDelivery",
    "RecordWebhookTargetOutcome",
    "RegisterWebhookEndpoint",
    "RemoveWebhookEndpoint",
    "WebhookAuthKind",
    "WebhookDeliveryId",
    "WebhookDeliveryReceived",
    "WebhookEndpointConfig",
    "WebhookEndpointId",
    "WebhookEndpointRegistered",
    "WebhookEventTarget",
    "WebhookEventTargetAttached",
    "WebhookEventTargetDetached",
    "WebhookHeader",
    "WebhookSecretRef",
    "attach_webhook_event_target",
    "detach_webhook_event_target",
    "mark_webhook_delivery_routed",
    "receive_webhook_delivery",
    "record_webhook_target_outcome",
    "register_webhook_endpoint",
    "remove_webhook_endpoint",
]
