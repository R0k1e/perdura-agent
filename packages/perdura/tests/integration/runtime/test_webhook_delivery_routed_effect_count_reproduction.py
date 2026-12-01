"""A derived command id covers its content: webhook effect count.

`InstanceLifecycle.mark_webhook_delivery_routed`
(`infra/runtime/instance_lifecycle.py:748`) derives `MARK_WEBHOOK_DELIVERY_
ROUTED`'s `command_id` from `received_message_id` alone (via
`derive_downstream_command_id`), and the command's fingerprint also covers
`effect_count`. Before the fix, `effect_count` was taken verbatim from the
caller (`CommittedWebhookDeliveryEffect.apply`, which computes it from live,
mutable endpoint configuration each call), so two submissions for the same
`received_message_id` with two different `effect_count` values reproduced
`CommandIdReuseDetected` -- verbatim:

    CommandIdReuseDetected("MessageLog.commit_batch: CommandId fingerprint
    mismatch; command_id='<derived>' command_name='webhook.mark_delivery_
    routed' ...")

The fix derives `effect_count` from the committed delivery's own recorded
target outcomes (`self.state.webhooks.deliveries[...].target_outcomes`)
instead of trusting the caller's value, so a retry re-derives the same
number regardless of what the caller happens to pass. This test now guards
that positive contract directly on the real public method: two submissions
for the same delivery with two different caller-supplied `effect_count`
values are both accepted idempotently (same receipt), because the caller's
value is no longer part of what gets committed.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.instance_administration import open_instance_administration
from perdura.kernel.instance.webhooks import (
    RECEIVE_WEBHOOK_DELIVERY,
    REGISTER_WEBHOOK_ENDPOINT,
    ReceiveWebhookDelivery,
    RegisterWebhookEndpoint,
    WebhookEndpointConfig,
)
from perdura.kernel.messaging.command import Command
from perdura.primitive.identities import CommandId, MessageId, OccurredAt


@pytest.mark.anyio
async def test_marking_a_delivery_routed_twice_with_different_caller_effect_counts_is_idempotent(
    tmp_path: Path,
) -> None:
    instance_root = tmp_path / "instance"
    async with open_instance_administration(instance_root) as runtime:
        endpoint_id = "webhook-effect-count-repro-endpoint"

        await runtime.submit_instance(
            Command(
                command_id=CommandId("webhook-effect-count-repro-register"),
                name=REGISTER_WEBHOOK_ENDPOINT,
                data=RegisterWebhookEndpoint(
                    config=WebhookEndpointConfig(
                        endpoint_id=endpoint_id,
                        provider="github",
                        deliver_only=True,
                    ),
                    message_id=MessageId("webhook-effect-count-repro-registered"),
                    occurred_at=OccurredAt(1.0),
                ),
            )
        )
        received_message_id = MessageId("webhook-effect-count-repro-received")
        await runtime.submit_instance(
            Command(
                command_id=CommandId("webhook-effect-count-repro-receive"),
                name=RECEIVE_WEBHOOK_DELIVERY,
                data=ReceiveWebhookDelivery(
                    endpoint_id=endpoint_id,
                    delivery_id=None,
                    event_name="push",
                    payload={"ok": True},
                    headers=(),
                    message_id=received_message_id,
                    occurred_at=OccurredAt(2.0),
                ),
            )
        )

        # Two different callers (or one caller retried after its config
        # changed) each computing a different, live-config-derived
        # `effect_count` for the *same* already-received delivery must not
        # fault the Instance actor: the derived command_id only ever names
        # one committed fact, so both submissions settle on the one outcome
        # the first commit actually recorded (0: no target outcomes exist
        # for this delivery in either call).
        await runtime.mark_webhook_delivery_routed(
            received_message_id=received_message_id,
            effect_count=1,
            occurred_at=OccurredAt(3.0),
        )
        await runtime.mark_webhook_delivery_routed(
            received_message_id=received_message_id,
            effect_count=2,
            occurred_at=OccurredAt(4.0),
        )

        record = next(
            item
            for item in runtime.state.webhooks.deliveries
            if item.received_message_id == received_message_id
        )
        assert record.routed_message_id is not None
        assert record.effect_count == 0


pytestmark = [
    pytest.mark.contract_family("runtime.events"),
    pytest.mark.no_dashboard_release_input,
]
