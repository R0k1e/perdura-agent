from __future__ import annotations

import pytest
from helpers.instance_rows import after_commands, instance_rows, run_command
from helpers.instance_state import (
    build_empty_instance_state,
)
from perdura.abi.notice.message import Message
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.security import SecretBindingMetadata
from perdura.kernel.context.scheduling.models import SubscriptionId
from perdura.kernel.instance.webhook_delivery_state import (
    WebhookTargetId,
    WebhookTargetOutcome,
    WebhookTargetOutcomeStatus,
)
from perdura.kernel.instance.webhooks import (
    InstanceWebhookState,
    MarkWebhookDeliveryRouted,
    ReceiveWebhookDelivery,
    RecordWebhookTargetOutcome,
    RegisterWebhookEndpoint,
    RemoveWebhookEndpoint,
    WebhookAuthKind,
    WebhookDeliveryId,
    WebhookEndpointConfig,
    WebhookEndpointId,
    WebhookEventTarget,
    WebhookHeader,
    WebhookSecretRef,
)
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    SecretBindingId,
)
from pydantic import BaseModel, ValidationError


def _run(
    state: InstanceWebhookState, data: BaseModel
) -> tuple[InstanceWebhookState, tuple[Message, ...]]:
    rows, facts = run_command(instance_rows(webhooks=state), data)
    return rows.webhooks, facts


def _after(state: InstanceWebhookState, data: BaseModel) -> InstanceWebhookState:
    return _run(state, data)[0]


def _config() -> WebhookEndpointConfig:
    return WebhookEndpointConfig(
        endpoint_id=WebhookEndpointId("github-main"),
        provider="github",
        auth_kind=WebhookAuthKind.GITHUB_SIGNATURE,
        credential_ref=WebhookSecretRef("secret-ref-1"),
        credential_binding=SecretBindingMetadata(
            name="secret-ref-1",
            owner=IMProfileOwner.instance(),
            binding_identity=SecretBindingId("fixture-webhook-instance-binding"),
        ),
        targets=(
            WebhookEventTarget(
                context_id=ContextId("context-1"),
                subscription_id=SubscriptionId("subscription-1"),
            ),
        ),
        deliver_only=True,
    )


def _registered() -> InstanceWebhookState:
    command = RegisterWebhookEndpoint(
        config=_config(),
        message_id=MessageId("webhook-registered-1"),
        occurred_at=OccurredAt(1.0),
    )
    return _after(InstanceWebhookState(), command)


def test_endpoint_config_retains_only_opaque_secret_ref_and_typed_target() -> None:
    config = _config()

    assert config.credential_ref == WebhookSecretRef("secret-ref-1")
    assert config.targets[0].context_id == ContextId("context-1")
    dumped = config.model_dump(mode="json")
    assert "secret-ref-1" in config.model_dump_json()
    assert config.credential_binding == SecretBindingMetadata(
        name="secret-ref-1",
        owner=IMProfileOwner.instance(),
        binding_identity=SecretBindingId("fixture-webhook-instance-binding"),
    )
    with pytest.raises(ValidationError):
        WebhookEndpointConfig.model_validate(
            {
                **dumped,
                "secret": "plaintext-forbidden",  # pragma: allowlist secret
            }
        )
    with pytest.raises(ValidationError):
        WebhookEndpointConfig(
            endpoint_id=WebhookEndpointId("missing-ref"),
            provider="github",
            auth_kind=WebhookAuthKind.GITHUB_SIGNATURE,
        )


def test_endpoint_registration_delivery_dedup_and_removal_replay() -> None:
    registered = _registered()
    assert registered.endpoint(WebhookEndpointId("github-main")) is not None

    delivery = ReceiveWebhookDelivery(
        endpoint_id=WebhookEndpointId("github-main"),
        delivery_id=WebhookDeliveryId("delivery-1"),
        event_name="push",
        payload={"ref": "refs/heads/main"},
        headers=(WebhookHeader(name="x-github-delivery", value="delivery-1"),),
        message_id=MessageId("webhook-delivery-1"),
        occurred_at=OccurredAt(2.0),
    )
    delivered, (message,) = _run(registered, delivery)

    assert delivered.has_delivery(
        WebhookEndpointId("github-main"), WebhookDeliveryId("delivery-1")
    )
    with pytest.raises(ValueError, match="already committed"):
        _after(delivered, delivery)

    removal = RemoveWebhookEndpoint(
        endpoint_id=WebhookEndpointId("github-main"),
        message_id=MessageId("webhook-removed-1"),
        occurred_at=OccurredAt(3.0),
    )
    removed = _after(delivered, removal)
    assert removed.endpoint(WebhookEndpointId("github-main")) is None
    assert removed.deliveries == ()


def test_delivery_without_provider_id_is_recorded_but_not_deduplicated() -> None:
    registered = _registered()
    delivery = ReceiveWebhookDelivery(
        endpoint_id=WebhookEndpointId("github-main"),
        delivery_id=None,
        event_name="push",
        payload={"sequence": 1},
        headers=(),
        message_id=MessageId("webhook-delivery-without-id"),
        occurred_at=OccurredAt(2.0),
    )

    reduced, (first,) = _run(registered, delivery)

    assert len(reduced.deliveries) == 1
    assert reduced.deliveries[0].delivery.delivery_id is None
    assert reduced.deliveries[0].received_message_id == delivery.message_id


def test_target_outcome_and_delivery_completion_are_replayed() -> None:
    registered = _registered()
    pending, (received,) = _run(
        registered,
        ReceiveWebhookDelivery(
            endpoint_id=WebhookEndpointId("github-main"),
            delivery_id=None,
            event_name="push",
            payload={"sequence": 1},
            headers=(),
            message_id=MessageId("received-1"),
            occurred_at=OccurredAt(2.0),
        ),
    )

    assert pending.deliveries[0].routed_message_id is None
    outcome = WebhookTargetOutcome(
        target_id=WebhookTargetId("context-1:subscription-1"),
        status=WebhookTargetOutcomeStatus.FAILED,
        attempt=1,
        error_type="RuntimeError",
        error_message="Downstream webhook target submission failed.",
    )
    with_outcome, (outcome_message,) = _run(
        pending,
        RecordWebhookTargetOutcome(
            received_message_id=received.meta.id,
            outcome=outcome,
            message_id=MessageId("target-outcome-1"),
            occurred_at=OccurredAt(2.5),
        ),
    )

    routed_command = MarkWebhookDeliveryRouted(
        received_message_id=received.meta.id,
        effect_count=2,
        message_id=MessageId("routed-1"),
        occurred_at=OccurredAt(3.0),
    )
    routed, (routed_message,) = _run(with_outcome, routed_command)

    assert routed.deliveries[0].routed_message_id == MessageId("routed-1")
    assert routed.deliveries[0].effect_count == 2
    assert routed.deliveries[0].target_outcomes == (outcome,)
    assert routed.deliveries[0].delivery.payload is None


def test_registering_an_endpoint_changes_no_other_object() -> None:
    initial = build_empty_instance_state()
    after = after_commands(
        initial,
        RegisterWebhookEndpoint(
            config=_config(),
            message_id=MessageId("definition-webhook-registered"),
            occurred_at=OccurredAt(5.0),
        ),
    )

    assert after.webhooks.endpoint(WebhookEndpointId("github-main")) is not None
    assert after.contexts == initial.contexts
    assert after.settings == initial.settings


def _owned_config(
    *,
    name: str = "orders",
    endpoint_id: str = "owned-1",
    context_id: str = "context-1",
) -> WebhookEndpointConfig:
    return WebhookEndpointConfig(
        endpoint_id=WebhookEndpointId(endpoint_id),
        provider="hmac",
        auth_kind=WebhookAuthKind.HMAC_SHA256,
        credential_ref=WebhookSecretRef("secret-ref-1"),
        credential_binding=SecretBindingMetadata(
            name="secret-ref-1",
            owner=IMProfileOwner.context(ContextId(context_id)),
            binding_identity=SecretBindingId("fixture-webhook-context-binding"),
        ),
        deliver_only=True,
        owner_context_id=ContextId(context_id),
        name=name,
    )


def test_owned_endpoint_name_is_unique_per_context() -> None:
    first = RegisterWebhookEndpoint(
        config=_owned_config(),
        message_id=MessageId("owned-registered-1"),
        occurred_at=OccurredAt(1.0),
    )
    state = _after(InstanceWebhookState(), first)
    second = RegisterWebhookEndpoint(
        config=_owned_config(endpoint_id="owned-2"),
        message_id=MessageId("owned-registered-2"),
        occurred_at=OccurredAt(2.0),
    )
    with pytest.raises(ValueError, match="name is taken"):
        _after(state, second)

    other_context = RegisterWebhookEndpoint(
        config=_owned_config(endpoint_id="owned-other", context_id="context-2"),
        message_id=MessageId("owned-registered-other"),
        occurred_at=OccurredAt(3.0),
    )
    _after(state, other_context)


def test_owned_endpoint_count_is_limited_per_context() -> None:
    state = InstanceWebhookState()
    for index in range(2):
        command = RegisterWebhookEndpoint(
            config=_owned_config(name=f"orders-{index}", endpoint_id=f"owned-{index}"),
            message_id=MessageId(f"owned-limit-{index}"),
            occurred_at=OccurredAt(float(index + 1)),
            owner_endpoint_limit=2,
        )
        state = _after(state, command)
    overflow = RegisterWebhookEndpoint(
        config=_owned_config(name="orders-2", endpoint_id="owned-2"),
        message_id=MessageId("owned-limit-2"),
        occurred_at=OccurredAt(3.0),
        owner_endpoint_limit=2,
    )
    with pytest.raises(ValueError, match="owner endpoint limit"):
        _after(state, overflow)


def test_routed_deliveries_drop_payload_and_are_bounded() -> None:
    registered = _after(
        InstanceWebhookState(),
        RegisterWebhookEndpoint(
            config=_config(),
            message_id=MessageId("bound-registered"),
            occurred_at=OccurredAt(1.0),
        ),
    )
    state = registered
    for index in range(3):
        pending, (received,) = _run(
            state,
            ReceiveWebhookDelivery(
                endpoint_id=WebhookEndpointId("github-main"),
                delivery_id=WebhookDeliveryId(f"delivery-{index}"),
                event_name="push",
                payload={"n": index},
                headers=(),
                message_id=MessageId(f"received-{index}"),
                occurred_at=OccurredAt(float(index + 2)),
            ),
        )

        state, (routed,) = _run(
            pending,
            MarkWebhookDeliveryRouted(
                received_message_id=received.meta.id,
                effect_count=0,
                message_id=MessageId(f"routed-{index}"),
                occurred_at=OccurredAt(float(index + 2.5)),
                delivery_record_limit=2,
            ),
        )

    assert len(state.deliveries) == 2
    assert all(record.delivery.payload is None for record in state.deliveries)
    retained_ids = {record.delivery.delivery_id for record in state.deliveries}
    assert retained_ids == {
        WebhookDeliveryId("delivery-1"),
        WebhookDeliveryId("delivery-2"),
    }
