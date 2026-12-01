"""Instance command setup persists native endpoint ownership before a Host opens."""

from pathlib import Path

import pytest
from helpers.instance_administration import open_instance_administration
from helpers.webhook_endpoints import (
    register_deliver_only_webhook_endpoint,
    register_owned_webhook_endpoint,
)
from perdura.abi.plugin.webhook import WebhookEndpointId
from perdura.primitive.identities import ContextId

pytestmark = [
    pytest.mark.contract_family("runtime.events"),
    pytest.mark.no_dashboard_release_input,
]


@pytest.mark.anyio
async def test_instance_endpoint_registration_survives_the_real_lifecycle_restart(
    tmp_path: Path,
) -> None:
    await register_deliver_only_webhook_endpoint(
        tmp_path, "registered-instance-endpoint"
    )
    async with open_instance_administration(tmp_path) as runtime:
        registered = runtime.state.webhooks.endpoint(
            WebhookEndpointId("registered-instance-endpoint")
        )
        assert registered is not None
        assert registered.config.deliver_only
        assert registered.config.owner_context_id is None


@pytest.mark.anyio
async def test_context_endpoint_registration_preserves_exact_owner_on_restart(
    tmp_path: Path,
) -> None:
    owner = ContextId("explicit-endpoint-owner")
    await register_owned_webhook_endpoint(
        tmp_path, "registered-context-endpoint", owner_context_id=owner, name="orders"
    )
    async with open_instance_administration(tmp_path) as runtime:
        registered = runtime.state.webhooks.endpoint(
            WebhookEndpointId("registered-context-endpoint")
        )
        assert registered is not None
        assert registered.config.owner_context_id == owner
        assert registered.config.name == "orders"
