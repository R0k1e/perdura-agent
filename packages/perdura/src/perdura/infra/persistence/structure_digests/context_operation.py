"""Reviewed persisted shapes of the Context operation partitions and Messages."""

from __future__ import annotations

from perdura.abi.notice.message_name import MessageName
from perdura.infra.persistence.structure_digests.structure import PersistedStructure
from perdura.kernel.messaging.actor_state_partitions import ActorStatePartition

STRUCTURES: dict[ActorStatePartition | MessageName, PersistedStructure] = {
    ActorStatePartition.CONTEXT_CURRENT_OPERATION: PersistedStructure(
        digest="d0677154038d4f5ac825c5f7e8e9fc3a644a0a7c6f97bc38e2e38cb381bb1049"  # pragma: allowlist secret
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
        digest="7eada1169be95f33a28dca6390fa5fcbd47f9f74461f89bb9b5d6dc74643627a"
    ),
    MessageName("syscall.failed"): PersistedStructure(
        digest="647928bbcecffce702ebc63fced6b89cfddcc8fcee6f011c61d820288f14d9f2"
    ),
    MessageName("syscall.outcome_unknown"): PersistedStructure(
        digest="647928bbcecffce702ebc63fced6b89cfddcc8fcee6f011c61d820288f14d9f2"
    ),
    MessageName("syscall.requested"): PersistedStructure(
        digest="7e0fbe924be6955aa3f300a42a3a974a52ddce92e6ba5cccff42d11ea09d7cf2"
    ),
    MessageName("syscall.succeeded"): PersistedStructure(
        digest="20aad0e1a9814b03c9b50cdc941d81e2bf175da9a46d03780d1721036a202d6b"
    ),
    MessageName("syscall.timed_out"): PersistedStructure(
        digest="647928bbcecffce702ebc63fced6b89cfddcc8fcee6f011c61d820288f14d9f2"
    ),
}
