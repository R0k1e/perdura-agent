"""Instance-owned webhook endpoint and delivery authority."""

from __future__ import annotations

from perdura.abi.notice.message import (
    Message,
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
    bounded_endpoint_deliveries,
    webhook_message,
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


def decide_register_webhook_endpoint(
    command: RegisterWebhookEndpoint,
    state: InstanceWebhookState,
) -> Message:
    owner_context_id = command.config.owner_context_id
    refuse_register_webhook_endpoint(
        command.config,
        taken_endpoint_ids=frozenset(
            record.config.endpoint_id for record in state.endpoints
        ),
        owned=tuple(
            record.config
            for record in state.endpoints
            if record.config.owner_context_id == owner_context_id
        ),
        owner_endpoint_limit=command.owner_endpoint_limit,
    )
    return webhook_message(
        WEBHOOK_ENDPOINT_REGISTERED,
        command.message_id,
        command.occurred_at,
        WebhookEndpointRegistered(config=command.config),
        content_authority=MessageAuthority.RUNTIME,
    )


def decide_remove_webhook_endpoint(
    command: RemoveWebhookEndpoint,
    state: InstanceWebhookState,
) -> Message:
    if state.endpoint(command.endpoint_id) is None:
        raise ValueError(
            "webhook removal requires an existing endpoint; "
            f"endpoint_id={command.endpoint_id!r}"
        )
    return webhook_message(
        WEBHOOK_ENDPOINT_REMOVED,
        command.message_id,
        command.occurred_at,
        WebhookEndpointRemoved(endpoint_id=command.endpoint_id),
        content_authority=MessageAuthority.RUNTIME,
    )


def decide_receive_webhook_delivery(
    command: ReceiveWebhookDelivery,
    state: InstanceWebhookState,
) -> Message:
    if state.endpoint(command.endpoint_id) is None:
        raise ValueError(
            "webhook delivery requires an existing endpoint; "
            f"endpoint_id={command.endpoint_id!r}"
        )
    endpoint = state.endpoint(command.endpoint_id)
    if endpoint is None:
        raise ValueError("Webhook delivery endpoint disappeared")
    if endpoint.config.profile_id is not None:
        source = command.im_source
        if (
            source is None
            or endpoint.config.im_account is None
            or source.profile.profile_id != endpoint.config.profile_id
            or source.profile.platform != endpoint.config.provider
            or source.account != endpoint.config.im_account
            or source.credential_binding != endpoint.config.credential_binding
        ):
            raise ValueError(
                "IM webhook delivery has no verified receive-time account snapshot"
            )
    elif command.im_source is not None:
        raise ValueError("Generic webhook cannot claim an IM source")
    if command.delivery_id is not None and state.has_delivery(
        command.endpoint_id, command.delivery_id, command.im_source
    ):
        raise ValueError(
            "webhook delivery id is already committed; "
            f"endpoint_id={command.endpoint_id!r} delivery_id={command.delivery_id!r}"
        )
    return webhook_message(
        WEBHOOK_DELIVERY_RECEIVED,
        command.message_id,
        command.occurred_at,
        WebhookDeliveryReceived(
            endpoint_id=command.endpoint_id,
            delivery_id=command.delivery_id,
            event_name=command.event_name,
            payload=command.payload,
            headers=command.headers,
            im_source=command.im_source,
        ),
        content_authority=MessageAuthority.EXTERNAL,
    )


def decide_mark_webhook_delivery_routed(
    command: MarkWebhookDeliveryRouted,
    state: InstanceWebhookState,
) -> Message:
    record = next(
        (
            item
            for item in state.deliveries
            if item.received_message_id == command.received_message_id
        ),
        None,
    )
    if record is None:
        raise ValueError(
            "webhook routing requires an existing delivery; "
            f"received_message_id={command.received_message_id!r}"
        )
    if record.routed_message_id is not None:
        raise ValueError(
            "webhook delivery is already routed; "
            f"received_message_id={command.received_message_id!r}"
        )
    return webhook_message(
        WEBHOOK_DELIVERY_ROUTED,
        command.message_id,
        command.occurred_at,
        WebhookDeliveryRouted(
            received_message_id=command.received_message_id,
            effect_count=command.effect_count,
            delivery_record_limit=command.delivery_record_limit,
        ),
        content_authority=MessageAuthority.RUNTIME,
    )


def decide_record_webhook_target_outcome(
    command: RecordWebhookTargetOutcome,
    state: InstanceWebhookState,
) -> Message:
    record = next(
        (
            item
            for item in state.deliveries
            if item.received_message_id == command.received_message_id
        ),
        None,
    )
    if record is None:
        raise ValueError(
            "webhook target outcome requires an existing delivery; "
            f"received_message_id={command.received_message_id!r}"
        )
    if any(
        item.target_id == command.outcome.target_id for item in record.target_outcomes
    ):
        raise ValueError(
            "webhook target outcome is already terminal; "
            f"received_message_id={command.received_message_id!r} "
            f"target_id={command.outcome.target_id!r}"
        )
    return webhook_message(
        WEBHOOK_TARGET_OUTCOME_RECORDED,
        command.message_id,
        command.occurred_at,
        WebhookTargetOutcomeRecorded(
            received_message_id=command.received_message_id,
            outcome=command.outcome,
        ),
        content_authority=MessageAuthority.RUNTIME,
    )


def decide_attach_webhook_event_target(
    command: AttachWebhookEventTarget,
    state: InstanceWebhookState,
) -> Message:
    endpoint = state.endpoint(command.endpoint_id)
    if endpoint is None:
        raise ValueError(
            "webhook target attach requires an existing endpoint; "
            f"endpoint_id={command.endpoint_id!r}"
        )
    if command.target in endpoint.config.targets:
        raise ValueError(
            "webhook target attach is already committed; "
            f"endpoint_id={command.endpoint_id!r} target={command.target!r}"
        )
    return webhook_message(
        WEBHOOK_EVENT_TARGET_ATTACHED,
        command.message_id,
        command.occurred_at,
        WebhookEventTargetAttached(
            endpoint_id=command.endpoint_id,
            target=command.target,
        ),
        content_authority=MessageAuthority.RUNTIME,
    )


def decide_detach_webhook_event_target(
    command: DetachWebhookEventTarget,
    state: InstanceWebhookState,
) -> Message:
    endpoint = state.endpoint(command.endpoint_id)
    if endpoint is None:
        raise ValueError(
            "webhook target detach requires an existing endpoint; "
            f"endpoint_id={command.endpoint_id!r}"
        )
    if command.target not in endpoint.config.targets:
        raise ValueError(
            "webhook target detach is not committed; "
            f"endpoint_id={command.endpoint_id!r} target={command.target!r}"
        )
    return webhook_message(
        WEBHOOK_EVENT_TARGET_DETACHED,
        command.message_id,
        command.occurred_at,
        WebhookEventTargetDetached(
            endpoint_id=command.endpoint_id,
            target=command.target,
        ),
        content_authority=MessageAuthority.RUNTIME,
    )


def reduce_webhook_message(
    state: InstanceWebhookState,
    message: Message,
) -> InstanceWebhookState:
    if message.meta.name == WEBHOOK_ENDPOINT_REGISTERED:
        payload = WebhookEndpointRegistered.model_validate(message.data)
        return InstanceWebhookState(
            endpoints=tuple(
                sorted(
                    (
                        *state.endpoints,
                        WebhookEndpointRecord(
                            config=payload.config,
                            registered_message_id=message.meta.id,
                        ),
                    ),
                    key=lambda record: str(record.config.endpoint_id),
                )
            ),
            deliveries=state.deliveries,
        )
    if message.meta.name == WEBHOOK_ENDPOINT_REMOVED:
        payload = WebhookEndpointRemoved.model_validate(message.data)
        return InstanceWebhookState(
            endpoints=tuple(
                record
                for record in state.endpoints
                if record.config.endpoint_id != payload.endpoint_id
            ),
            deliveries=tuple(
                record
                for record in state.deliveries
                if record.delivery.endpoint_id != payload.endpoint_id
            ),
        )
    if message.meta.name == WEBHOOK_EVENT_TARGET_ATTACHED:
        payload = WebhookEventTargetAttached.model_validate(message.data)
        return _update_endpoint_targets(
            state, payload.endpoint_id, payload.target, add=True
        )
    if message.meta.name == WEBHOOK_EVENT_TARGET_DETACHED:
        payload = WebhookEventTargetDetached.model_validate(message.data)
        return _update_endpoint_targets(
            state, payload.endpoint_id, payload.target, add=False
        )
    if message.meta.name == WEBHOOK_DELIVERY_RECEIVED:
        payload = WebhookDeliveryReceived.model_validate(message.data)
        return InstanceWebhookState(
            endpoints=state.endpoints,
            deliveries=tuple(
                sorted(
                    (
                        *state.deliveries,
                        WebhookDeliveryRecord(
                            delivery=payload,
                            received_message_id=message.meta.id,
                            received_at=message.meta.at,
                        ),
                    ),
                    key=lambda record: (
                        str(record.delivery.endpoint_id),
                        (
                            ""
                            if record.delivery.delivery_id is None
                            else str(record.delivery.delivery_id)
                        ),
                        str(record.received_message_id),
                    ),
                )
            ),
        )
    if message.meta.name == WEBHOOK_DELIVERY_ROUTED:
        payload = WebhookDeliveryRouted.model_validate(message.data)
        routed_endpoint_id = next(
            (
                record.delivery.endpoint_id
                for record in state.deliveries
                if record.received_message_id == payload.received_message_id
            ),
            None,
        )
        updated = tuple(
            record.model_copy(
                update={
                    "routed_message_id": message.meta.id,
                    "effect_count": payload.effect_count,
                    "delivery": record.delivery.model_copy(update={"payload": None}),
                }
            )
            if record.received_message_id == payload.received_message_id
            else record
            for record in state.deliveries
        )
        if routed_endpoint_id is not None:
            updated = bounded_endpoint_deliveries(
                updated,
                routed_endpoint_id,
                payload.delivery_record_limit,
            )
        return InstanceWebhookState(
            endpoints=state.endpoints,
            deliveries=updated,
        )
    if message.meta.name == WEBHOOK_TARGET_OUTCOME_RECORDED:
        payload = WebhookTargetOutcomeRecorded.model_validate(message.data)
        return InstanceWebhookState(
            endpoints=state.endpoints,
            deliveries=tuple(
                record.model_copy(
                    update={
                        "target_outcomes": tuple(
                            sorted(
                                (*record.target_outcomes, payload.outcome),
                                key=lambda outcome: str(outcome.target_id),
                            )
                        )
                    }
                )
                if record.received_message_id == payload.received_message_id
                else record
                for record in state.deliveries
            ),
        )
    raise ValueError(
        "reduce_webhook_message: unexpected Message; "
        f"message_id={message.meta.id!r} name={message.meta.name!r}"
    )


def _update_endpoint_targets(
    state: InstanceWebhookState,
    endpoint_id: WebhookEndpointId,
    target: WebhookEventTarget,
    *,
    add: bool,
) -> InstanceWebhookState:
    return InstanceWebhookState(
        endpoints=tuple(
            record.model_copy(
                update={
                    "config": record.config.model_copy(
                        update={
                            "targets": (
                                tuple((*record.config.targets, target))
                                if add
                                else tuple(
                                    item
                                    for item in record.config.targets
                                    if item != target
                                )
                            )
                        }
                    )
                }
            )
            if record.config.endpoint_id == endpoint_id
            else record
            for record in state.endpoints
        ),
        deliveries=state.deliveries,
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
    "WebhookDeliveryRouted",
    "WebhookEndpointConfig",
    "WebhookEndpointId",
    "WebhookEndpointRegistered",
    "WebhookEndpointRemoved",
    "WebhookEventTarget",
    "WebhookEventTargetAttached",
    "WebhookEventTargetDetached",
    "WebhookHeader",
    "WebhookSecretRef",
    "WebhookTargetOutcomeRecorded",
    "decide_attach_webhook_event_target",
    "decide_detach_webhook_event_target",
    "decide_mark_webhook_delivery_routed",
    "decide_receive_webhook_delivery",
    "decide_record_webhook_target_outcome",
    "decide_register_webhook_endpoint",
    "decide_remove_webhook_endpoint",
    "reduce_webhook_message",
]
