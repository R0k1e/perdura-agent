"""Webhook endpoint, delivery, and target outcome definitions."""

from __future__ import annotations

from perdura.abi.notice.message import Message, require_closed_frozen_model_instance
from perdura.abi.notice.message_definition import MessageDefinition, MessageScope
from perdura.abi.notice.message_name import MessageName
from perdura.kernel.instance.definition_state import (
    instance_state,
    refuse_instance_object_fact_reducer,
)
from perdura.kernel.instance.webhooks import (
    ATTACH_WEBHOOK_EVENT_TARGET,
    DETACH_WEBHOOK_EVENT_TARGET,
    MARK_WEBHOOK_DELIVERY_ROUTED,
    RECEIVE_WEBHOOK_DELIVERY,
    RECORD_WEBHOOK_TARGET_OUTCOME,
    REGISTER_WEBHOOK_ENDPOINT,
    REMOVE_WEBHOOK_ENDPOINT,
    WEBHOOK_DELIVERY_RECEIVED,
    WEBHOOK_DELIVERY_ROUTED,
    WEBHOOK_ENDPOINT_REGISTERED,
    WEBHOOK_ENDPOINT_REMOVED,
    WEBHOOK_EVENT_TARGET_ATTACHED,
    WEBHOOK_EVENT_TARGET_DETACHED,
    WEBHOOK_TARGET_OUTCOME_RECORDED,
    AttachWebhookEventTarget,
    DetachWebhookEventTarget,
    MarkWebhookDeliveryRouted,
    ReceiveWebhookDelivery,
    RecordWebhookTargetOutcome,
    RegisterWebhookEndpoint,
    RemoveWebhookEndpoint,
    WebhookDeliveryReceived,
    WebhookDeliveryRouted,
    WebhookEndpointRegistered,
    WebhookEndpointRemoved,
    WebhookEventTargetAttached,
    WebhookEventTargetDetached,
    WebhookTargetOutcomeRecorded,
    decide_attach_webhook_event_target,
    decide_detach_webhook_event_target,
    decide_mark_webhook_delivery_routed,
    decide_receive_webhook_delivery,
    decide_record_webhook_target_outcome,
    decide_register_webhook_endpoint,
    decide_remove_webhook_endpoint,
)
from perdura.kernel.messaging.command import (
    ActorScope,
    CommandAuthorizer,
    CommandDecision,
    CommandDefinition,
    default_fingerprint_projector,
)
from perdura.primitive.identities import CommandName, SchemaVersion
from pydantic import BaseModel


def _webhook_command[ModelT: BaseModel](
    data: BaseModel,
    model_type: type[ModelT],
) -> ModelT:
    return require_closed_frozen_model_instance(
        data,
        model_type=model_type,
        location=f"instance definitions {model_type.__name__}",
    )


def _authorize_register(data: BaseModel, state: BaseModel) -> bool:
    command = _webhook_command(data, RegisterWebhookEndpoint)
    return (
        instance_state(
            state, location="webhook registration authorizer state"
        ).webhooks.endpoint(command.config.endpoint_id)
        is None
    )


def _authorize_remove(data: BaseModel, state: BaseModel) -> bool:
    command = _webhook_command(data, RemoveWebhookEndpoint)
    return (
        instance_state(
            state, location="webhook removal authorizer state"
        ).webhooks.endpoint(command.endpoint_id)
        is not None
    )


def _authorize_receive(data: BaseModel, state: BaseModel) -> bool:
    command = _webhook_command(data, ReceiveWebhookDelivery)
    webhooks = instance_state(
        state, location="webhook delivery authorizer state"
    ).webhooks
    if webhooks.endpoint(command.endpoint_id) is None:
        return False
    return command.delivery_id is None or not webhooks.has_delivery(
        command.endpoint_id, command.delivery_id, command.im_source
    )


def _authorize_route(data: BaseModel, state: BaseModel) -> bool:
    command = _webhook_command(data, MarkWebhookDeliveryRouted)
    webhooks = instance_state(
        state, location="webhook routing authorizer state"
    ).webhooks
    return any(
        record.received_message_id == command.received_message_id
        and record.routed_message_id is None
        for record in webhooks.deliveries
    )


def _authorize_outcome(data: BaseModel, state: BaseModel) -> bool:
    command = _webhook_command(data, RecordWebhookTargetOutcome)
    webhooks = instance_state(
        state, location="webhook target outcome authorizer state"
    ).webhooks
    record = next(
        (
            item
            for item in webhooks.deliveries
            if item.received_message_id == command.received_message_id
        ),
        None,
    )
    return record is not None and not any(
        item.target_id == command.outcome.target_id for item in record.target_outcomes
    )


def _authorize_attach(data: BaseModel, state: BaseModel) -> bool:
    command = _webhook_command(data, AttachWebhookEventTarget)
    endpoint = instance_state(
        state, location="webhook attach authorizer state"
    ).webhooks.endpoint(command.endpoint_id)
    return endpoint is not None and command.target not in endpoint.config.targets


def _authorize_detach(data: BaseModel, state: BaseModel) -> bool:
    command = _webhook_command(data, DetachWebhookEventTarget)
    endpoint = instance_state(
        state, location="webhook detach authorizer state"
    ).webhooks.endpoint(command.endpoint_id)
    return endpoint is not None and command.target in endpoint.config.targets


def _decide_register(
    data: BaseModel, state: BaseModel, resolved: BaseModel | None = None
) -> tuple[Message, ...]:
    return (
        decide_register_webhook_endpoint(
            _webhook_command(data, RegisterWebhookEndpoint),
            instance_state(
                state, location="webhook registration decision state"
            ).webhooks,
        ),
    )


def _decide_remove(
    data: BaseModel, state: BaseModel, resolved: BaseModel | None = None
) -> tuple[Message, ...]:
    return (
        decide_remove_webhook_endpoint(
            _webhook_command(data, RemoveWebhookEndpoint),
            instance_state(state, location="webhook removal decision state").webhooks,
        ),
    )


def _decide_receive(
    data: BaseModel, state: BaseModel, resolved: BaseModel | None = None
) -> tuple[Message, ...]:
    return (
        decide_receive_webhook_delivery(
            _webhook_command(data, ReceiveWebhookDelivery),
            instance_state(state, location="webhook delivery decision state").webhooks,
        ),
    )


def _decide_route(
    data: BaseModel, state: BaseModel, resolved: BaseModel | None = None
) -> tuple[Message, ...]:
    return (
        decide_mark_webhook_delivery_routed(
            _webhook_command(data, MarkWebhookDeliveryRouted),
            instance_state(state, location="webhook routing decision state").webhooks,
        ),
    )


def _decide_outcome(
    data: BaseModel, state: BaseModel, resolved: BaseModel | None = None
) -> tuple[Message, ...]:
    return (
        decide_record_webhook_target_outcome(
            _webhook_command(data, RecordWebhookTargetOutcome),
            instance_state(
                state, location="webhook target outcome decision state"
            ).webhooks,
        ),
    )


def _decide_attach(
    data: BaseModel, state: BaseModel, resolved: BaseModel | None = None
) -> tuple[Message, ...]:
    return (
        decide_attach_webhook_event_target(
            _webhook_command(data, AttachWebhookEventTarget),
            instance_state(state, location="webhook attach decision state").webhooks,
        ),
    )


def _decide_detach(
    data: BaseModel, state: BaseModel, resolved: BaseModel | None = None
) -> tuple[Message, ...]:
    return (
        decide_detach_webhook_event_target(
            _webhook_command(data, DetachWebhookEventTarget),
            instance_state(state, location="webhook detach decision state").webhooks,
        ),
    )


def _command(
    *,
    name: CommandName,
    input_model: type[BaseModel],
    authorizer: CommandAuthorizer,
    decision: CommandDecision,
    emitted: MessageName,
) -> CommandDefinition:
    return CommandDefinition(
        name=name,
        actor_scope=ActorScope.INSTANCE,
        input_model=input_model,
        fingerprint_projector=default_fingerprint_projector(input_model),
        authorizer=authorizer,
        decision=decision,
        emitted_message_names=(emitted,),
    )


def webhook_command_definitions() -> tuple[CommandDefinition, ...]:
    return (
        _command(
            name=REGISTER_WEBHOOK_ENDPOINT,
            input_model=RegisterWebhookEndpoint,
            authorizer=_authorize_register,
            decision=_decide_register,
            emitted=WEBHOOK_ENDPOINT_REGISTERED,
        ),
        _command(
            name=REMOVE_WEBHOOK_ENDPOINT,
            input_model=RemoveWebhookEndpoint,
            authorizer=_authorize_remove,
            decision=_decide_remove,
            emitted=WEBHOOK_ENDPOINT_REMOVED,
        ),
        _command(
            name=RECEIVE_WEBHOOK_DELIVERY,
            input_model=ReceiveWebhookDelivery,
            authorizer=_authorize_receive,
            decision=_decide_receive,
            emitted=WEBHOOK_DELIVERY_RECEIVED,
        ),
        _command(
            name=MARK_WEBHOOK_DELIVERY_ROUTED,
            input_model=MarkWebhookDeliveryRouted,
            authorizer=_authorize_route,
            decision=_decide_route,
            emitted=WEBHOOK_DELIVERY_ROUTED,
        ),
        _command(
            name=RECORD_WEBHOOK_TARGET_OUTCOME,
            input_model=RecordWebhookTargetOutcome,
            authorizer=_authorize_outcome,
            decision=_decide_outcome,
            emitted=WEBHOOK_TARGET_OUTCOME_RECORDED,
        ),
        _command(
            name=ATTACH_WEBHOOK_EVENT_TARGET,
            input_model=AttachWebhookEventTarget,
            authorizer=_authorize_attach,
            decision=_decide_attach,
            emitted=WEBHOOK_EVENT_TARGET_ATTACHED,
        ),
        _command(
            name=DETACH_WEBHOOK_EVENT_TARGET,
            input_model=DetachWebhookEventTarget,
            authorizer=_authorize_detach,
            decision=_decide_detach,
            emitted=WEBHOOK_EVENT_TARGET_DETACHED,
        ),
    )


def webhook_message_definitions() -> tuple[MessageDefinition, ...]:
    definitions = (
        (WEBHOOK_ENDPOINT_REGISTERED, WebhookEndpointRegistered),
        (WEBHOOK_ENDPOINT_REMOVED, WebhookEndpointRemoved),
        (WEBHOOK_DELIVERY_RECEIVED, WebhookDeliveryReceived),
        (WEBHOOK_DELIVERY_ROUTED, WebhookDeliveryRouted),
        (WEBHOOK_TARGET_OUTCOME_RECORDED, WebhookTargetOutcomeRecorded),
        (WEBHOOK_EVENT_TARGET_ATTACHED, WebhookEventTargetAttached),
        (WEBHOOK_EVENT_TARGET_DETACHED, WebhookEventTargetDetached),
    )
    return tuple(
        MessageDefinition(
            name=name,
            scope=MessageScope.INSTANCE,
            payload=payload,
            schema_version=SchemaVersion(1),
            reducer=refuse_instance_object_fact_reducer,
        )
        for name, payload in definitions
    )


__all__ = ["webhook_command_definitions", "webhook_message_definitions"]
