"""Reviewed persisted shapes of the Context inbox partitions and Messages."""

from __future__ import annotations

from perdura.abi.notice.message_name import MessageName
from perdura.infra.persistence.structure_digests.structure import PersistedStructure
from perdura.kernel.messaging.actor_state_partitions import ActorStatePartition

STRUCTURES: dict[ActorStatePartition | MessageName, PersistedStructure] = {
    ActorStatePartition.CONTEXT_INBOX: PersistedStructure(
        digest="c36cc672884a3b8cae3acc0a3bcd0b2eb520a352cc1708e2773814787b48a327"  # pragma: allowlist secret
    ),
    MessageName("context.input_routed"): PersistedStructure(
        digest="67b4952175658e5b1f8195a0da268957585260d4ebd5870c367622b8e5f0f9de"  # pragma: allowlist secret
    ),
    MessageName("context.conversation_input_assigned"): PersistedStructure(
        digest="c57fd942187b31cd1d3136abfd5a9c58bc5bb1fcddb68e16d79f0fea0d08b14e"
    ),
    MessageName("context.message_received"): PersistedStructure(
        digest="f86c9e82bf2d1130d4b880446e0744770df622e1adcb2b25f95f5da6dea36a93"
    ),
}
