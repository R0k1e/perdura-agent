"""Reviewed persisted shapes of the Context operation partitions and Messages."""

from __future__ import annotations

from perdura.abi.notice.message_name import MessageName
from perdura.infra.persistence.structure_digests.structure import PersistedStructure
from perdura.kernel.messaging.actor_state_partitions import ActorStatePartition

STRUCTURES: dict[ActorStatePartition | MessageName, PersistedStructure] = {
    ActorStatePartition.CONTEXT_OPERATION: PersistedStructure(
        digest="b2ff2718d119b92680ac9982408e860bab7b017f3abb54198002429eb41d5a8a"  # pragma: allowlist secret
    ),
    MessageName("handle.ready"): PersistedStructure(
        digest="530a0f118c53f04a1ecaeb7a08967fc610bc74d6156e4eb30f9aa5c3e0161b6c"
    ),
    MessageName("observation.show"): PersistedStructure(
        digest="4ac7f1f2f2aab49b95d05f852b44d1810e47df57709da9bab5fd5b535db002b9"
    ),
    MessageName("syscall.authorization_noted"): PersistedStructure(
        digest="36eb4de3e7b1c631c2a60f66f693603386a405dced732b63776fccf4e2c729ee"
    ),
    MessageName("syscall.cancelled"): PersistedStructure(
        digest="647928bbcecffce702ebc63fced6b89cfddcc8fcee6f011c61d820288f14d9f2"
    ),
    MessageName("syscall.execution_started"): PersistedStructure(
        digest="6facc200b017c5b63cc5c8c62fefc026f38869f1bd4129deac15dfd18759ba53"
    ),
    MessageName("syscall.failed"): PersistedStructure(
        digest="647928bbcecffce702ebc63fced6b89cfddcc8fcee6f011c61d820288f14d9f2"
    ),
    MessageName("syscall.outcome_unknown"): PersistedStructure(
        digest="647928bbcecffce702ebc63fced6b89cfddcc8fcee6f011c61d820288f14d9f2"
    ),
    MessageName("syscall.postponed"): PersistedStructure(
        digest="99e43a295ab740c84190e5a54003e93bb03ff53bf9a8f8fdd002a41341a90098"
    ),
    MessageName("syscall.queued"): PersistedStructure(
        digest="9f7e503062556534f2b8b542ed3cee41d530aeb6b78ac89cfbc72ec8f9ffe00f"
    ),
    MessageName("syscall.requested"): PersistedStructure(
        digest="cf4dae11e597a1bf78779b70d2f5ee017dc155c613ae5768a35640ed78ddb09d"
    ),
    MessageName("syscall.succeeded"): PersistedStructure(
        digest="20aad0e1a9814b03c9b50cdc941d81e2bf175da9a46d03780d1721036a202d6b"
    ),
    MessageName("syscall.timed_out"): PersistedStructure(
        digest="647928bbcecffce702ebc63fced6b89cfddcc8fcee6f011c61d820288f14d9f2"
    ),
}
