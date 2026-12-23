"""Reviewed persisted shapes of the Context inbox partitions and Messages."""

from __future__ import annotations

from perdura.abi.notice.message_name import MessageName
from perdura.infra.persistence.structure_digests.structure import PersistedStructure
from perdura.kernel.messaging.actor_state_partitions import ActorStatePartition

STRUCTURES: dict[ActorStatePartition | MessageName, PersistedStructure] = {
    ActorStatePartition.CONTEXT_CONVERSATION_INPUT: PersistedStructure(
        digest="0e2f54b2b4e3eddc1c906363e0bf1db3e3bdc3e4105cc88fae3ee45996bd5a01"
    ),
    ActorStatePartition.CONTEXT_RUN_INBOX_DELIVERY: PersistedStructure(
        digest="33540c3c93fcf7400adfa0009e4f37c549fe25f9fa873a6a755a87e403f73274"
    ),
    ActorStatePartition.CONTEXT_RUN_INBOX_FRAME: PersistedStructure(
        digest="b2fdeea8eae4f8963edc060afdb0ef92c9252c25923e1d5dd9d045e1d9ca39a2"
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
