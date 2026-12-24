"""Reviewed persisted shapes of the Context resource partitions and Messages."""

from __future__ import annotations

from perdura.abi.notice.message_name import MessageName
from perdura.infra.persistence.structure_digests.structure import PersistedStructure
from perdura.kernel.messaging.actor_state_partitions import ActorStatePartition

STRUCTURES: dict[ActorStatePartition | MessageName, PersistedStructure] = {
    ActorStatePartition.CONTEXT_RESOURCE: PersistedStructure(
        digest="fa4efb464baafb1d58ab38e4ed3a141fd943db4295f0f06c8a7e7edd26d75a62"  # pragma: allowlist secret
    ),
    MessageName("context.reference_attached"): PersistedStructure(
        digest="8f9955b97c75c23c3915a0c11a1db99a82001ccc4f4c102b211393cdcc566c7b"
    ),
    MessageName("context.reference_unlinked"): PersistedStructure(
        digest="45a8f04a70588ebb9e3a029afa0982c2272e14b1bcb2c48f01d7ff74233b33e2"
    ),
    MessageName("context.resource_exported"): PersistedStructure(
        digest="ddafe525e8c87962fbf2bbb1f8c97ebb9cb51d4a6839d3b0f2a8b30e878fa291"
    ),
    MessageName("context.resource_registered"): PersistedStructure(
        digest="ef4c5edd079586ad3d43e1dccf51f016b77c611975aab6f304f607cc95b7dcce"
    ),
    MessageName("context.resource_removed"): PersistedStructure(
        digest="40d8f01b4512cf976f66f517c7b7b3091a0486d6ca0b1b64c5c3b70d1dd1af9a"
    ),
}
