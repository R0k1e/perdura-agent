"""Register a webhook endpoint in an instance store before its Host opens.

An Agent registers a Context-owned endpoint with `events.webhook.register`. This
helper still commits an unowned Instance endpoint through the same command an
operator plane would submit, for tests of subscribe-to-an-existing-id that do
not go through the Agent call.
"""

from __future__ import annotations

from pathlib import Path

from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.security import SecretBindingMetadata
from perdura.abi.plugin.webhook import WebhookEndpointId, WebhookSecretRef
from perdura.kernel.instance.webhooks import (
    REGISTER_WEBHOOK_ENDPOINT,
    RegisterWebhookEndpoint,
    WebhookAuthKind,
    WebhookEndpointConfig,
)
from perdura.kernel.messaging.command import Command
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    MessageId,
    OccurredAt,
    SecretBindingId,
)

from helpers.instance_administration import open_instance_administration


async def register_deliver_only_webhook_endpoint(
    store_root: Path, endpoint_id: str
) -> None:
    """Commit one endpoint that only fires the subscriptions attached to it."""

    async with open_instance_administration(store_root) as runtime:
        await runtime.submit_instance(
            Command(
                command_id=CommandId(f"test:register-webhook-endpoint:{endpoint_id}"),
                name=REGISTER_WEBHOOK_ENDPOINT,
                data=RegisterWebhookEndpoint(
                    config=WebhookEndpointConfig(
                        endpoint_id=WebhookEndpointId(endpoint_id),
                        provider="test",
                        deliver_only=True,
                    ),
                    message_id=MessageId(
                        f"test:register-webhook-endpoint:{endpoint_id}:0"
                    ),
                    occurred_at=OccurredAt(1.0),
                ),
            )
        )


async def register_owned_webhook_endpoint(
    store_root: Path,
    endpoint_id: str,
    *,
    owner_context_id: ContextId,
    name: str,
) -> None:
    """Commit one Context-owned endpoint another Context must not subscribe to."""

    async with open_instance_administration(store_root) as runtime:
        await runtime.submit_instance(
            Command(
                command_id=CommandId(
                    f"test:register-owned-webhook-endpoint:{endpoint_id}"
                ),
                name=REGISTER_WEBHOOK_ENDPOINT,
                data=RegisterWebhookEndpoint(
                    config=WebhookEndpointConfig(
                        endpoint_id=WebhookEndpointId(endpoint_id),
                        provider="hmac",
                        auth_kind=WebhookAuthKind.HMAC_SHA256,
                        credential_ref=WebhookSecretRef("test-owned-webhook-secret"),
                        credential_binding=SecretBindingMetadata(
                            name="test-owned-webhook-secret",
                            owner=IMProfileOwner.context(owner_context_id),
                            binding_identity=SecretBindingId(
                                "fixture-foreign-owned-webhook-binding"
                            ),
                        ),
                        deliver_only=True,
                        owner_context_id=owner_context_id,
                        name=name,
                    ),
                    message_id=MessageId(
                        f"test:register-owned-webhook-endpoint:{endpoint_id}:0"
                    ),
                    occurred_at=OccurredAt(1.0),
                ),
            )
        )


__all__ = [
    "register_deliver_only_webhook_endpoint",
    "register_owned_webhook_endpoint",
]
